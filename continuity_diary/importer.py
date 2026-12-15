from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import shutil
import time
import tempfile
import zlib
from contextlib import closing, ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from zipfile import BadZipFile, ZipFile

Progress = Callable[[str], None]

SCHEMA = r"""
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS import_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL NOT NULL,
    finished_at REAL,
    source_path TEXT NOT NULL,
    files_seen INTEGER NOT NULL DEFAULT 0,
    conversations_seen INTEGER NOT NULL DEFAULT 0,
    messages_seen INTEGER NOT NULL DEFAULT 0,
    active_messages_seen INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT
);

CREATE TABLE IF NOT EXISTS source_files (
    path TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    imported_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    title TEXT,
    create_time REAL,
    update_time REAL,
    current_node TEXT,
    default_model_slug TEXT,
    source_file TEXT NOT NULL,
    is_archived INTEGER,
    is_starred INTEGER,
    memory_scope TEXT,
    raw_sha256 TEXT NOT NULL,
    raw_json_zlib BLOB NOT NULL,
    imported_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    parent_id TEXT,
    role TEXT,
    author_name TEXT,
    create_time REAL,
    content_type TEXT,
    text_content TEXT,
    content_json TEXT,
    metadata_json TEXT,
    active_path INTEGER NOT NULL DEFAULT 0,
    depth INTEGER,
    source_order INTEGER NOT NULL,
    FOREIGN KEY(conversation_id) REFERENCES conversations(conversation_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS conversation_versions (
    conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
    raw_sha256 TEXT NOT NULL,
    raw_json_zlib BLOB NOT NULL,
    source_file TEXT NOT NULL,
    update_time REAL,
    imported_at REAL NOT NULL,
    PRIMARY KEY(conversation_id, raw_sha256)
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id);
CREATE INDEX IF NOT EXISTS idx_messages_parent ON messages(parent_id);
CREATE INDEX IF NOT EXISTS idx_messages_create_time ON messages(create_time);
CREATE INDEX IF NOT EXISTS idx_messages_active ON messages(conversation_id, active_path, depth);

CREATE VIRTUAL TABLE IF NOT EXISTS message_fts USING fts5(
    text_content,
    title,
    role,
    conversation_id UNINDEXED,
    message_id UNINDEXED,
    tokenize='unicode61'
);
"""


@dataclass
class ImportSummary:
    files: int = 0
    conversations: int = 0
    messages: int = 0
    active_messages: int = 0
    off_branch_messages: int = 0
    unchanged: int = 0
    historical: int = 0


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_stream(f) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
        h.update(chunk)
    return h.hexdigest()


def _json_text(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _extract_text(value: Any) -> list[str]:
    """Best-effort text extraction without throwing away the original JSON."""
    out: list[str] = []
    if value is None:
        return out
    if isinstance(value, str):
        if value:
            out.append(value)
        return out
    if isinstance(value, (int, float, bool)):
        return out
    if isinstance(value, list):
        for item in value:
            out.extend(_extract_text(item))
        return out
    if isinstance(value, dict):
        # Prefer fields commonly used for actual visible text.
        preferred = ("text", "content", "caption", "title", "name")
        used = False
        for key in preferred:
            if key in value:
                pieces = _extract_text(value[key])
                if pieces:
                    out.extend(pieces)
                    used = True
        if not used:
            for key, item in value.items():
                if key not in {"asset_pointer", "id", "url", "mime_type", "metadata"}:
                    out.extend(_extract_text(item))
        return out
    return out


def content_to_text(content: dict[str, Any] | None) -> str:
    if not content:
        return ""
    parts = content.get("parts")
    if parts is not None:
        return "\n".join(x for x in _extract_text(parts) if x).strip()
    return "\n".join(x for x in _extract_text(content) if x).strip()


def active_chain(mapping: dict[str, Any], current_node: str | None) -> tuple[set[str], dict[str, int]]:
    """Return node ids on the selected visible branch and their root-to-leaf depth."""
    reversed_ids: list[str] = []
    seen: set[str] = set()
    node_id = current_node
    while node_id and node_id in mapping and node_id not in seen:
        seen.add(node_id)
        reversed_ids.append(node_id)
        node_id = mapping[node_id].get("parent")
    ordered = list(reversed(reversed_ids))
    return set(ordered), {node_id: depth for depth, node_id in enumerate(ordered)}


def _all_depths(mapping: dict[str, Any]) -> dict[str, int | None]:
    cache: dict[str, int | None] = {}

    def depth(node_id: str, visiting: set[str]) -> int | None:
        if node_id in cache:
            return cache[node_id]
        if node_id in visiting:
            cache[node_id] = None
            return None
        node = mapping.get(node_id)
        if not node:
            cache[node_id] = None
            return None
        parent = node.get("parent")
        if not parent or parent not in mapping:
            cache[node_id] = 0
            return 0
        d = depth(parent, visiting | {node_id})
        cache[node_id] = None if d is None else d + 1
        return cache[node_id]

    for nid in mapping:
        depth(nid, set())
    return cache


def conversation_rows(conversation: dict[str, Any], source_file: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    conv_id = conversation.get("conversation_id") or conversation.get("id")
    if not conv_id:
        raise ValueError("Conversation has no conversation_id/id")

    raw_text = _json_text(conversation)
    raw_bytes = raw_text.encode("utf-8")
    mapping = conversation.get("mapping") or {}
    active, active_depths = active_chain(mapping, conversation.get("current_node"))
    all_depths = _all_depths(mapping)

    conv_row = {
        "conversation_id": conv_id,
        "title": conversation.get("title"),
        "create_time": conversation.get("create_time"),
        "update_time": conversation.get("update_time"),
        "current_node": conversation.get("current_node"),
        "default_model_slug": conversation.get("default_model_slug"),
        "source_file": source_file,
        "is_archived": _bool_int(conversation.get("is_archived")),
        "is_starred": _bool_int(conversation.get("is_starred")),
        "memory_scope": conversation.get("memory_scope"),
        "raw_sha256": _sha256_bytes(raw_bytes),
        "raw_json_zlib": zlib.compress(raw_bytes, level=9),
        "imported_at": time.time(),
    }

    msg_rows: list[dict[str, Any]] = []
    for order, (node_id, node) in enumerate(mapping.items()):
        message = node.get("message")
        if not message:
            continue
        message_id = message.get("id") or node_id
        author = message.get("author") or {}
        content = message.get("content") or {}
        meta = message.get("metadata") or {}
        msg_rows.append({
            "message_id": message_id,
            "conversation_id": conv_id,
            "parent_id": node.get("parent") or meta.get("parent_id"),
            "role": author.get("role"),
            "author_name": author.get("name"),
            "create_time": message.get("create_time"),
            "content_type": content.get("content_type"),
            "text_content": content_to_text(content),
            "content_json": _json_text(content),
            "metadata_json": _json_text(meta),
            "active_path": 1 if node_id in active else 0,
            "depth": active_depths.get(node_id, all_depths.get(node_id)),
            "source_order": order,
        })
    return conv_row, msg_rows


def _bool_int(value: Any) -> int | None:
    if value is None:
        return None
    return 1 if bool(value) else 0


def discover_files(source: Path) -> list[Path]:
    if source.is_file() and source.suffix.lower() == ".json":
        return [source]
    files = sorted(source.glob("conversations-*.json"))
    legacy = source / "conversations.json"
    if legacy.is_file():
        files.insert(0, legacy)
    return files


def import_export(source: Path, db_path: Path, progress: Progress | None = None) -> ImportSummary:
    source = source.resolve()
    db_path = db_path.resolve()
    if source == db_path:
        raise ValueError("Choose a separate SQLite archive file.")
    if db_path.exists():
        from .retrieval import validate_archive
        validate_archive(db_path)
    with ExitStack() as stack:
        archive = None
        if source.is_file() and source.suffix.lower() == ".zip":
            try:
                archive = stack.enter_context(ZipFile(source))
            except BadZipFile as exc:
                raise ValueError("This ZIP could not be opened. Check that the ChatGPT download finished.") from exc
            files = sorted((item for item in archive.infolist() if not item.is_dir() and (
                Path(item.filename).name == "conversations.json" or
                Path(item.filename).match("conversations-*.json")
            )), key=lambda item: item.filename)
            if len({item.filename for item in files}) != len(files):
                raise ValueError("The ZIP contains duplicate conversation member names.")
        else:
            files = discover_files(source)
        if not files:
            raise ValueError("No conversations.json or conversations-*.json found. Choose a ChatGPT export ZIP or its contents.")
        return _import_parts(source, db_path, files, archive, progress)


def create_archive(source: Path, target: Path, progress: Progress | None = None) -> ImportSummary:
    """Publish a new archive only after the complete export has been processed."""
    target = target.resolve()
    if target.exists():
        raise FileExistsError("That archive already exists. Open it, or choose a new name.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".continuity-import-", dir=target.parent) as folder:
        staging = Path(folder) / "archive.sqlite3"
        result = import_export(source, staging, progress)
        if not result.conversations:
            raise ValueError("No conversations were found in this export.")
        if os.name == "nt":
            os.rename(staging, target)
        else:
            os.link(staging, target)
    return result


def _import_parts(source, db_path, files, archive, progress):
    progress = progress or (lambda _: None)
    ancestor = next(parent for parent in db_path.parents if parent.is_dir())
    if shutil.disk_usage(ancestor).free < 3_000_000_000:
        raise OSError("The import would cross the 3 GB free-space reserve.")
    conn = connect(db_path)
    summary = ImportSummary()
    run_id = conn.execute(
        "INSERT INTO import_runs(started_at, source_path) VALUES (?, ?)",
        (time.time(), str(source)),
    ).lastrowid
    conn.commit()

    try:
        for index, part in enumerate(files, start=1):
            if archive:
                name = part.filename
                identity = f"{source}!/{name}"
                size = part.file_size
                modified = source.stat().st_mtime_ns
                open_part = lambda: archive.open(part)
            else:
                name, identity = part.name, str(part)
                stat = part.stat()
                size, modified = stat.st_size, stat.st_mtime_ns
                open_part = lambda: part.open("rb")
            progress(f"Importing conversation file {index} of {len(files)}…")
            if size > 256 * 1024 * 1024:
                raise ValueError("A conversation JSON file exceeds the 256 MiB per-file limit.")
            if shutil.disk_usage(ancestor).free < 3_000_000_000 + 5 * size:
                raise OSError("There is not enough space to import this chunk while keeping 3 GB free.")
            try:
                with open_part() as binary:
                    file_hash = _sha256_stream(binary)
                with open_part() as binary, io.TextIOWrapper(binary, encoding="utf-8-sig") as text:
                    payload = json.load(text)
            except (BadZipFile, RuntimeError, UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Conversation file {index} of {len(files)} could not be read. Check the export.") from exc
            if isinstance(payload, dict):
                # Some export variants may wrap conversations in an object.
                payload = payload.get("conversations", [payload])
            if not isinstance(payload, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("mapping"), dict) for item in payload
            ):
                raise ValueError(f"Conversation file {index} of {len(files)} is not a supported ChatGPT export.")

            with conn:
                conn.execute(
                    """INSERT INTO source_files(path,size_bytes,mtime_ns,sha256,imported_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(path) DO UPDATE SET
                         size_bytes=excluded.size_bytes,
                         mtime_ns=excluded.mtime_ns,
                         sha256=excluded.sha256,
                         imported_at=excluded.imported_at""",
                    (identity, size, modified, file_hash, time.time()),
                )

                for conversation in payload:
                    conv_row, messages = conversation_rows(conversation, name)
                    cid = conv_row["conversation_id"]
                    prior = conn.execute(
                        "SELECT raw_sha256,update_time FROM conversations WHERE conversation_id=?", (cid,)
                    ).fetchone()
                    if prior and prior[0] == conv_row["raw_sha256"]:
                        summary.unchanged += 1
                        continue
                    incoming_time = conv_row["update_time"]
                    if prior and (incoming_time is None or (prior[1] is not None and incoming_time <= prior[1])):
                        conn.execute("""INSERT OR IGNORE INTO conversation_versions
                            VALUES(:conversation_id,:raw_sha256,:raw_json_zlib,:source_file,:update_time,:imported_at)""",
                                     conv_row)
                        summary.historical += 1
                        continue
                    if prior:
                        conn.execute("""INSERT OR IGNORE INTO conversation_versions
                            SELECT conversation_id,raw_sha256,raw_json_zlib,source_file,update_time,imported_at
                            FROM conversations WHERE conversation_id=?""", (cid,))

                    # Only replace the search projection for a newly selected version.
                    old_ids = [r[0] for r in conn.execute(
                        "SELECT message_id FROM messages WHERE conversation_id=?", (cid,)
                    )]
                    if old_ids:
                        conn.executemany("DELETE FROM message_fts WHERE message_id=?", ((x,) for x in old_ids))
                    conn.execute("DELETE FROM messages WHERE conversation_id=?", (cid,))

                    conn.execute(
                        """INSERT INTO conversations(
                            conversation_id,title,create_time,update_time,current_node,default_model_slug,
                            source_file,is_archived,is_starred,memory_scope,raw_sha256,raw_json_zlib,imported_at
                        ) VALUES(
                            :conversation_id,:title,:create_time,:update_time,:current_node,:default_model_slug,
                            :source_file,:is_archived,:is_starred,:memory_scope,:raw_sha256,:raw_json_zlib,:imported_at
                        ) ON CONFLICT(conversation_id) DO UPDATE SET
                            title=excluded.title,
                            create_time=excluded.create_time,
                            update_time=excluded.update_time,
                            current_node=excluded.current_node,
                            default_model_slug=excluded.default_model_slug,
                            source_file=excluded.source_file,
                            is_archived=excluded.is_archived,
                            is_starred=excluded.is_starred,
                            memory_scope=excluded.memory_scope,
                            raw_sha256=excluded.raw_sha256,
                            raw_json_zlib=excluded.raw_json_zlib,
                            imported_at=excluded.imported_at""",
                        conv_row,
                    )
                    if prior:
                        conn.execute("DELETE FROM conversation_versions WHERE conversation_id=? AND raw_sha256=?",
                                     (cid, conv_row["raw_sha256"]))

                    for row in messages:
                        conn.execute(
                            """INSERT OR REPLACE INTO messages(
                                message_id,conversation_id,parent_id,role,author_name,create_time,content_type,
                                text_content,content_json,metadata_json,active_path,depth,source_order
                            ) VALUES(
                                :message_id,:conversation_id,:parent_id,:role,:author_name,:create_time,:content_type,
                                :text_content,:content_json,:metadata_json,:active_path,:depth,:source_order
                            )""",
                            row,
                        )
                        if row["text_content"]:
                            conn.execute(
                                "INSERT INTO message_fts(text_content,title,role,conversation_id,message_id) VALUES(?,?,?,?,?)",
                                (row["text_content"], conv_row["title"], row["role"], cid, row["message_id"]),
                            )

                    summary.conversations += 1
                    summary.messages += len(messages)
                    active_count = sum(m["active_path"] for m in messages)
                    summary.active_messages += active_count
                    summary.off_branch_messages += len(messages) - active_count

            summary.files += 1
            progress(f"Processed {len(payload):,} conversations in file {index} of {len(files)}.")

        with conn:
            conn.execute(
                """UPDATE import_runs SET finished_at=?, files_seen=?, conversations_seen=?,
                   messages_seen=?, active_messages_seen=?, status='complete' WHERE id=?""",
                (time.time(), summary.files, summary.conversations, summary.messages, summary.active_messages, run_id),
            )
        progress("Import complete.")
        return summary
    except Exception as exc:
        with conn:
            conn.execute(
                "UPDATE import_runs SET finished_at=?, status='failed', error=? WHERE id=?",
                (time.time(), repr(exc), run_id),
            )
        raise
    finally:
        conn.close()


def raw_conversation(db_path: Path, conversation_id: str, sha256: str | None = None) -> bytes:
    """Read the canonical JSON of the current or a preserved historical export object."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        row = conn.execute("SELECT raw_sha256,raw_json_zlib FROM conversations WHERE conversation_id=?",
                           (conversation_id,)).fetchone()
        if sha256 and (row is None or row[0] != sha256):
            versions = conn.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_versions'").fetchone()
            row = conn.execute("""SELECT raw_sha256,raw_json_zlib FROM conversation_versions
                WHERE conversation_id=? AND raw_sha256=?""", (conversation_id, sha256)).fetchone() if versions else None
    if row is None:
        raise ValueError("That conversation version is unavailable.")
    raw = zlib.decompress(row[1])
    if _sha256_bytes(raw) != row[0]:
        raise ValueError("Conversation version failed its SHA-256 check.")
    return raw


def search(db_path: Path, query: str, limit: int = 20, active_only: bool = True) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        active_clause = "AND m.active_path=1" if active_only else ""
        rows = conn.execute(
            f"""SELECT f.conversation_id, c.title, f.message_id, f.role, m.create_time,
                       snippet(message_fts,0,'[',']',' … ',24) AS snippet
                FROM message_fts f
                JOIN conversations c ON c.conversation_id=f.conversation_id
                JOIN messages m ON m.conversation_id=f.conversation_id AND m.message_id=f.message_id
                WHERE message_fts MATCH ? {active_clause}
                ORDER BY bm25(message_fts)
                LIMIT ?""",
            (query, limit),
        ).fetchall()
        return [
            {
                "conversation_id": r[0], "title": r[1], "message_id": r[2],
                "role": r[3], "create_time": r[4], "snippet": r[5],
            }
            for r in rows
        ]
    finally:
        conn.close()


def get_active_transcript(db_path: Path, conversation_id: str) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """SELECT message_id,parent_id,role,author_name,create_time,content_type,text_content,depth
               FROM messages WHERE conversation_id=? AND active_path=1
               ORDER BY depth, source_order""",
            (conversation_id,),
        ).fetchall()
        return [
            {
                "message_id": r[0], "parent_id": r[1], "role": r[2], "author_name": r[3],
                "create_time": r[4], "content_type": r[5], "text": r[6], "depth": r[7]
            }
            for r in rows
        ]
    finally:
        conn.close()
