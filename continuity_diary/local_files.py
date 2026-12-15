"""Permission-scoped file indexing. File contents are always passive evidence."""
from __future__ import annotations

import csv
import ctypes
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path, PurePath
from xml.etree import ElementTree
from zipfile import ZipFile

from .assistant_store import match_query
from .brain_dump import vendor_path

SUFFIXES = {".txt", ".md", ".rst", ".csv", ".tsv", ".json", ".log", ".pdf", ".xlsx", ".docx"}
MAX_BYTES = 8_000_000
MAX_ROWS = 2200
MAX_TEXT = 250_000
MAX_FOLDER_FILES = 200
MAX_FOLDER_ENTRIES = 4000
BINARY_DOCUMENTS = {".pdf", ".docx", ".xlsx"}


def safe_stat(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
        raise ValueError("Links and reparse points are outside the authorized file scope.")
    return info


def guard(path):
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")) or any(
        ":" in part for part in path.parts[1:]
    ):
        raise ValueError("Select a local file or folder.")
    if os.name == "nt" and ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(path.anchor)) not in {2, 3, 6}:
        raise ValueError("Select a local disk. Network shares are outside assistant file access.")
    for part in (*reversed(path.parents), path):
        safe_stat(part)
    return path


def signature(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Only regular, singly linked files can be read.")
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def check_handle(file, path):
    if os.name != "nt":
        actual = Path(f"/proc/self/fd/{file.fileno()}")
        if actual.exists() and actual.resolve() != path:
            raise ValueError("The source path changed while it was being opened.")
        return
    import msvcrt
    from ctypes import wintypes

    final = ctypes.windll.kernel32.GetFinalPathNameByHandleW
    final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    final.restype = wintypes.DWORD
    buffer = ctypes.create_unicode_buffer(32768)
    size = final(msvcrt.get_osfhandle(file.fileno()), buffer, len(buffer), 0)
    actual = buffer.value.removeprefix("\\\\?\\")
    if not 0 < size < len(buffer) or actual.startswith("UNC\\") or Path(actual) != path:
        raise ValueError("The source handle resolved outside the authorized path.")


def read_authorized(path, expected):
    info = safe_stat(guard(path))
    observation = signature(info)
    if observation != expected:
        raise ValueError("The source changed while it was being scanned.")
    with path.open("rb") as stream:
        check_handle(stream, path)
        opened = os.fstat(stream.fileno())
        # Windows path and CRT handle stats can report different volume/inode encodings.
        # The OS-resolved handle path is checked before reading, and path identity is checked again after.
        if opened.st_size != info.st_size or abs(opened.st_mtime_ns - info.st_mtime_ns) > 1_000_000:
            raise ValueError("The source changed while it was being opened.")
        raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or signature(safe_stat(path)) != expected:
            raise ValueError("The file is over the size limit or changed during reading.")
    return raw


def grouped(lines, label):
    """Keep source ranges even when several short rows share a search chunk."""
    start = end = None
    buffer = []
    size = 0
    for number, value in lines:
        if size and size + len(value) > 950:
            yield f"{label} {start}" + (f"–{end}" if end != start else ""), "\n".join(buffer)
            start, buffer, size = None, [], 0
        if not value.strip():
            continue
        if start is None:
            start = number
        end = number
        buffer.append(value)
        size += len(value) + 1
    if buffer:
        yield f"{label} {start}" + (f"–{end}" if end != start else ""), "\n".join(buffer)


def windowed(location, text):
    text = text.strip()
    for offset in range(0, len(text), 850):
        end = min(len(text), offset + 1000)
        part = f"{location}, characters {offset+1}–{end}" if len(text) > 1000 else location
        yield part, text[offset:end]
        if end == len(text):
            break


def zip_budget(raw):
    with ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 2000 or sum(member.file_size for member in entries) > 40_000_000:
            raise ValueError("The document exceeds the expanded size limit.")


def extract(suffix, raw):
    if suffix == ".pdf":
        vendor_path()
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw))
        count = len(reader.pages)
        if count > 240:
            raise ValueError("The PDF exceeds the 240-page assistant index limit.")
        for i, page in enumerate(reader.pages, 1):
            yield from windowed(f"Page {i}", page.extract_text())
        return
    if suffix in {".xlsx", ".docx"}:
        zip_budget(raw)
    if suffix == ".xlsx":
        vendor_path()
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(raw), data_only=True, read_only=True, keep_links=False)
        try:
            for sheet in workbook:
                if (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > 150:
                    raise ValueError("The workbook exceeds the assistant row or column limit.")
                lines = ((i, " | ".join("" if v is None else str(v) for v in row).strip(" |"))
                         for i, row in enumerate(sheet.iter_rows(max_col=sheet.max_column or 150,
                                                                max_row=sheet.max_row or MAX_ROWS, values_only=True), 1))
                for location, text in grouped(lines, f"{sheet.title}!row"):
                    yield from windowed(location, text)
        finally:
            workbook.close()
        return
    if suffix == ".docx":
        with ZipFile(io.BytesIO(raw)) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
        namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        lines = ((i, "".join(t.text or "" for t in paragraph.iter(namespace + "t")))
                 for i, paragraph in enumerate(root.iter(namespace + "p"), 1))
        for location, text in grouped(lines, "Paragraph"):
            yield from windowed(location, text)
        return
    codec = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    text = raw.decode(codec)
    if "\0" in text:
        raise ValueError("The file contains binary data.")
    if suffix in {".csv", ".tsv"}:
        delim = "," if suffix == ".csv" else "\t"
        rows = ((" | ".join(row) for row in csv.reader(io.StringIO(text, newline=""), delimiter=delim, strict=True)))
        lines = enumerate(rows, 1)
        label = "Row"
    else:
        lines, label = enumerate(text.splitlines(), 1), "Line"
    for location, value in grouped(lines, label):
        yield from windowed(location, value)


def collect_chunks(suffix, raw):
    chunks, length = [], 0
    for location, text in extract(suffix, raw):
        length += len(text)
        if length > MAX_TEXT or len(chunks) >= 1600:
            raise ValueError("The document exceeds the assistant index size limit.")
        if text:
            chunks.append((location, text))
    return chunks


def parse_chunks(suffix, raw):
    if suffix not in BINARY_DOCUMENTS:
        return collect_chunks(suffix, raw)
    # Bound how long native application work can wait for a malformed structured document.
    command = [sys.executable, "-B", "-m", "continuity_diary.local_files", suffix]
    try:
        process = subprocess.run(command, input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Document extraction exceeded 25 seconds.") from exc
    if process.returncode:
        raise ValueError("The local document parser stopped.")
    result = json.loads(process.stdout)
    if result.get("error"):
        raise ValueError(result["error"])
    return result["chunks"]


class LocalFiles:
    def __init__(self, store):
        self.store = store

    def authorize(self, path, folder=False):
        path = guard(Path(os.path.abspath(path)))
        path = guard(path.resolve())
        if path == Path(path.anchor):
            raise ValueError("Select a specific local file or folder without aliases.")
        if path == self.store.path.parent or path in self.store.path.parents or self.store.path.parent in path.parents:
            raise ValueError("Choose a source outside the private assistant profile.")
        info = safe_stat(path)
        if folder and not stat.S_ISDIR(info.st_mode):
            raise ValueError("Select a folder.")
        if not folder and (not stat.S_ISREG(info.st_mode) or path.suffix.lower() not in SUFFIXES):
            raise ValueError("Select a supported text, PDF, DOCX or XLSX file.")
        with self.store.connect(write=True) as conn:
            conn.execute("INSERT OR IGNORE INTO grants(path,kind) VALUES(?,?)",
                         (str(path), "folder" if folder else "file"))

    def grants(self):
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT g.*,COUNT(f.id) AS files,COUNT(f.error) AS errors,s.attempted,s.error AS scan_error
                FROM grants g LEFT JOIN grant_scans s ON s.grant_id=g.id
                LEFT JOIN files f ON f.grant_id=g.id GROUP BY g.id ORDER BY g.id
            """)]

    def revoke(self, grant):
        with self.store.connect(write=True) as conn:
            conn.execute("DELETE FROM grants WHERE id=?", (grant,))

    def _paths(self, grant):
        root = guard(Path(grant["path"]))
        if grant["kind"] == "file":
            return [(root.name, root)]
        paths, entries = [], 0
        stack = [root]
        while stack:
            path = guard(stack.pop())
            for item in sorted(path.iterdir(), key=lambda p: p.name.casefold()):
                entries += 1
                if entries > MAX_FOLDER_ENTRIES or len(paths) >= MAX_FOLDER_FILES:
                    raise ValueError("The folder is too broad. Authorize a smaller folder or specific files.")
                if item.name.startswith("."):
                    continue
                try:
                    info = safe_stat(item)
                except (OSError, ValueError):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    stack.append(item)
                elif item.suffix.lower() in SUFFIXES:
                    paths.append((str(item.relative_to(root)), item))
        return paths

    def refresh(self):
        notices = []
        for grant in self.grants():
            try:
                paths = self._paths(grant)
            except (OSError, ValueError) as exc:
                with self.store.connect(write=True) as conn:
                    conn.execute("DELETE FROM files WHERE grant_id=?", (grant["id"],))
                    self._save_scan(conn, grant["id"], str(exc)[:240])
                notices.append(f"{Path(grant['path']).name}: {exc}")
                continue
            with self.store.connect() as conn:
                previous = {row["relative"]: dict(row) for row in conn.execute(
                    "SELECT * FROM files WHERE grant_id=?", (grant["id"],))}
            retained = set()
            for relative, path in paths:
                retained.add(relative)
                current = previous.get(relative)
                ident = ""
                try:
                    ident = signature(safe_stat(path))
                    if current and current["signature"] == ident and not current["error"]:
                        continue
                    raw = read_authorized(path, ident)
                    digest = hashlib.sha256(raw).hexdigest()
                    chunks = parse_chunks(path.suffix.lower(), raw)
                    if not chunks:
                        raise ValueError("No searchable text found.")
                    if signature(safe_stat(path)) != ident:
                        raise ValueError("The file changed during extraction.")
                    error = None
                except Exception as exc:
                    error, digest, chunks = str(exc)[:250], "", []
                    notices.append(f"{relative}: {error}")
                self._write_file(grant["id"], relative, ident, digest, chunks, error)
            removed = set(previous) - retained
            if removed:
                with self.store.connect(write=True) as conn:
                    conn.executemany("DELETE FROM files WHERE grant_id=? AND relative=?",
                                     [(grant["id"], name) for name in removed])
                notices.append(f"{len(removed)} previously indexed files are now unavailable.")
            if grant["attempted"] is None or grant["scan_error"] or time.time() - grant["attempted"] > 300:
                with self.store.connect(write=True) as conn:
                    self._save_scan(conn, grant["id"], None)
        return notices

    @staticmethod
    def _save_scan(conn, grant, error):
        conn.execute("""
            INSERT INTO grant_scans(grant_id,attempted,error) SELECT id,?,? FROM grants WHERE id=?
            ON CONFLICT(grant_id) DO UPDATE SET attempted=excluded.attempted,error=excluded.error
        """, (time.time(), error, grant))

    def _write_file(self, grant, relative, ident, digest, chunks, error):
        with self.store.connect(write=True) as conn:
            if not conn.execute("SELECT 1 FROM grants WHERE id=?", (grant,)).fetchone():
                return
            row = conn.execute("""
                INSERT INTO files(grant_id,relative,signature,sha256,updated,error) VALUES(?,?,?,?,?,?)
                ON CONFLICT(grant_id,relative) DO UPDATE SET signature=excluded.signature,sha256=excluded.sha256,
                updated=excluded.updated,error=excluded.error RETURNING id
            """, (grant, relative, ident, digest, time.time(), error)).fetchone()
            fid = row[0]
            conn.execute("DELETE FROM file_search WHERE file_id=?", (fid,))
            conn.executemany("INSERT INTO file_search(file_id,location,name,text) VALUES(?,?,?,?)",
                             [(fid, location, relative, text) for location, text in chunks])

    def hits(self, words, limit=12):
        if not words:
            return []
        with self.store.connect() as conn:
            rows = conn.execute("""
                SELECT f.id,f.sha256,f.relative,g.kind,g.path,fts.location,fts.text,f.signature,
                bm25(file_search,0,0,2,1) AS score
                FROM file_search fts JOIN files f ON f.id=fts.file_id JOIN grants g ON g.id=f.grant_id
                WHERE file_search MATCH ? AND f.error IS NULL ORDER BY score,fts.rowid LIMIT ?
            """, (match_query(words), limit)).fetchall()
        result = []
        seen = set()
        for row in rows:
            path = Path(row["path"])
            candidate = path / row["relative"] if row["kind"] == "folder" else path
            key = row["sha256"], row["location"]
            try:
                fresh = signature(safe_stat(guard(candidate))) == row["signature"]
            except (OSError, ValueError):
                fresh = False
            if fresh and key not in seen:
                seen.add(key)
                result.append(dict(row))
        return result


if __name__ == "__main__":
    suffix = sys.argv[1] if len(sys.argv) == 2 else ""
    if suffix not in BINARY_DOCUMENTS:
        raise SystemExit(2)
    try:
        source_bytes = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(source_bytes) > MAX_BYTES:
            raise ValueError("Document exceeds the input size limit.")
        response = {"chunks": collect_chunks(suffix, source_bytes)}
    except Exception as exc:
        response = {"error": str(exc)[:250] or type(exc).__name__}
    sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False).encode("utf-8"))
