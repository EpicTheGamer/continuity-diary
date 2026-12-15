"""Verified Windows-protected snapshots and explicit offline conversation exchange."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from .assistant import _safe_messages
from .assistant_store import APP_ID, check_space
from .continuity_memory import apply_events

MAGIC = b"CONTINUITY-DIARY-DPAPI-1\n"
MAX_BACKUP = 128_000_000
MAX_IMPORT = 20_000_000


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi(raw, protect):
    if os.name != "nt":
        raise OSError("Encrypted backup and restore require Windows.")
    from ctypes import wintypes

    buffer = ctypes.create_string_buffer(raw)
    original = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    if protect:
        function = ctypes.windll.crypt32.CryptProtectData
        function.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.POINTER(Blob),
                             ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        parameter = "Continuity Diary backup"
    else:
        function = ctypes.windll.crypt32.CryptUnprotectData
        function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob),
                             ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        parameter = None
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(original), parameter, None, None, None, 1, ctypes.byref(result)):
        raise OSError("Windows could not protect or unlock this backup for the current account.")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel = ctypes.windll.kernel32.LocalFree
        kernel.argtypes = [ctypes.c_void_p]
        kernel.restype = ctypes.c_void_p
        kernel(result.data)
        ctypes.memset(buffer, 0, len(buffer))


def _write_new(target, raw):
    check_space(target.parent, len(raw) + 1_000_000)
    with target.open("xb") as stream:
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            target.unlink(missing_ok=True)
            raise


def export_diagnostics(store, thread, target, startup=None):
    """Explicit export of the last answer's full local evidence and measurements."""
    answer = store.latest_answer(thread)
    if not answer:
        raise ValueError("There is no completed answer to export in this conversation.")
    report = {
        "format": "continuity-diary-response-diagnostic-v1",
        "thread": thread, "question": answer["question"], "response": answer["text"],
        "reply_id": answer["id"], "question_id": answer["reply_to"],
        "evidence": json.loads(answer["evidence"]),
        "details": store.response_details(answer["id"]),
        "startup": startup or {},
    }
    _write_new(Path(target), json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8"))


def _check_db(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
            raise ValueError("This backup is not a Continuity Diary assistant store.")
        if conn.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError("This backup uses a different store schema.")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchone():
            raise ValueError("Backup failed SQLite integrity or reference verification.")


def create_backup(store, target: Path):
    target = target.resolve()
    size = store.path.stat().st_size
    wal = store.path.with_name(store.path.name + "-wal")
    size += wal.stat().st_size if wal.exists() else 0
    if size > MAX_BACKUP:
        raise ValueError("The assistant store is above the protected backup size limit.")
    check_space(store.path.parent, size + 1_000_000)
    check_space(target.parent, size + 1_000_000)
    if target.exists():
        raise FileExistsError("Choose a new backup file.")
    with tempfile.TemporaryDirectory(prefix="backup-", dir=store.path.parent) as directory:
        copy = Path(directory) / "snapshot.sqlite3"
        with store.connect() as source, closing(sqlite3.connect(copy)) as dest:
            source.backup(dest)
            dest.execute("PRAGMA journal_mode=DELETE")
        _check_db(copy)
        raw = copy.read_bytes()
        if len(raw) > MAX_BACKUP:
            raise ValueError("The assistant store is above the protected backup size limit.")
        digest = hashlib.sha256(raw).digest()
        cipher = _dpapi(digest + raw, protect=True)
        if _dpapi(cipher, protect=False) != digest + raw:
            raise OSError("The backup could not be verified for this Windows account.")
        _write_new(target, MAGIC + cipher)
        return digest.hex()


def restore_backup(backup: Path, target: Path):
    if target.exists():
        raise FileExistsError("Choose a new destination database.")
    with backup.open("rb") as stream:
        payload = stream.read(MAX_BACKUP + 1_000_000)
        if stream.read(1) or not payload.startswith(MAGIC):
            raise ValueError("Unrecognized or oversized Continuity Diary backup.")
    decoded = _dpapi(payload[len(MAGIC):], protect=False)
    digest, raw = decoded[:32], decoded[32:]
    if len(raw) > MAX_BACKUP or hashlib.sha256(raw).digest() != digest:
        raise ValueError("Backup hash does not match.")
    check_space(target.parent, len(raw) * 2 + 1_000_000)
    with tempfile.TemporaryDirectory(prefix="restore-", dir=target.parent) as directory:
        candidate = Path(directory) / "snapshot.sqlite3"
        _write_new(candidate, raw)
        _check_db(candidate)
        if os.name == "nt":
            # Windows rename fails when the destination already exists.
            candidate.rename(target)
        else:
            _write_new(target, raw)
    return digest.hex()


def export_thread(store, thread, target: Path):
    turns = store.transcript(thread)
    if not turns:
        raise ValueError("Select a conversation with messages.")
    info = next(item for item in store.thread_list() if item["id"] == thread)
    content = {"format": "continuity-diary-thread-v1", "thread": info,
               "turns": [{key: item[key] for key in
                          ("id", "role", "text", "created", "reply_to", "evidence")} for item in turns]}
    envelope = json.dumps(content, ensure_ascii=False, indent=2).encode("utf-8")
    if target.suffix.lower() == ".cdthread":
        digest = hashlib.sha256(envelope).digest()
        envelope = MAGIC + _dpapi(digest + envelope, protect=True)
    _write_new(target, envelope)


def import_threads(store, path: Path):
    with path.open("rb") as stream:
        original = stream.read(MAX_IMPORT + 1)
    if len(original) > MAX_IMPORT:
        raise ValueError("Use a conversation transfer file under 20 MB.")
    if original.startswith(MAGIC):
        raw = _dpapi(original[len(MAGIC):], protect=False)
        if hashlib.sha256(raw[32:]).digest() != raw[:32]:
            raise ValueError("Transfer hash does not match.")
        original = raw[32:]
    check_space(store.path.parent, len(original) * 3 + 1_000_000)
    sha = hashlib.sha256(original).hexdigest()
    document = json.loads(original)
    with store.connect(write=True) as conn:
        if conn.execute("SELECT 1 FROM imports WHERE sha256=?", (sha,)).fetchone():
            return 0
        conn.execute("INSERT INTO imports VALUES(?,?,?,?)", (sha, path.name, original, time.time()))
        if isinstance(document, dict) and document.get("format") == "continuity-diary-thread-v1":
            return _merge_own(store, conn, document)
        records = document if isinstance(document, list) else [document]
        if len(records) > 1000:
            raise ValueError("Import at most 1,000 conversations in one archive.")
        count = 0
        for conversation in records:
            if not isinstance(conversation, dict):
                raise ValueError("Expected conversation objects.")
            messages = [m for m in _safe_messages(conversation) if m["role"] in {"user", "assistant"}]
            if not messages:
                continue
            stable = hashlib.sha256(json.dumps(conversation, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            thread = f"import-{stable}"
            now = time.time()
            row = conn.execute("INSERT OR IGNORE INTO threads VALUES(?,?,?)",
                               (thread, str(conversation.get("title", "Imported conversation"))[:90], now))
            if not row.rowcount:
                continue
            for i, message in enumerate(messages):
                store.add_turn(conn, thread, f"{thread}-{i}", message["role"], message["content"], now)
            count += 1
        return count


def _merge_own(store, conn, document):
    thread = document["thread"]
    identifier = thread["id"]
    if not isinstance(identifier, str) or not 1 <= len(identifier) <= 150:
        raise ValueError("Invalid conversation identity.")
    info = (identifier, thread["title"], float(thread["created"]))
    conn.execute("INSERT OR IGNORE INTO threads VALUES(?,?,?)", info)
    result = 0
    for turn in document["turns"]:
        uid, text, role = turn["id"], turn["text"], turn["role"]
        if not isinstance(uid, str) or not isinstance(text, str) or role not in {"user", "assistant"}:
            raise ValueError("Invalid message in transfer.")
        current = conn.execute("SELECT thread,role,text,reply_to FROM turns WHERE id=?", (uid,)).fetchone()
        if current:
            if tuple(current) != (identifier, role, text, turn.get("reply_to")):
                raise ValueError("Transfer conflicts with an existing message. Nothing was merged.")
            continue
        reply_id = turn.get("reply_to")
        if reply_id is not None:
            parent = conn.execute("SELECT role,thread FROM turns WHERE id=?", (reply_id,)).fetchone()
            if role != "assistant" or parent is None or tuple(parent) != ("user", identifier):
                raise ValueError("Invalid reply reference in transfer.")
        # Foreign evidence is kept in the original bundle. Source grants remain device-local.
        store.add_turn(conn, identifier, uid, role, text, float(turn["created"]), reply_id)
        if role == "user":
            apply_events(conn, uid, text)
        result += 1
    return int(result > 0)
