"""Local append-only conversation and evidence store."""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .brain_sources import tokens

RESERVE = 3_000_000_000
APP_ID = 0x43444131
SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
 id TEXT PRIMARY KEY, title TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
 seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, thread TEXT NOT NULL REFERENCES threads(id),
 role TEXT NOT NULL CHECK(role IN ('user','assistant')), text TEXT NOT NULL, created REAL NOT NULL,
 reply_to TEXT UNIQUE REFERENCES turns(id), evidence TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS turns_thread ON turns(thread,seq);
CREATE TABLE IF NOT EXISTS response_details (
 reply TEXT PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE, data TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS turn_search USING fts5(text, title, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, turn TEXT NOT NULL REFERENCES turns(id), kind TEXT NOT NULL,
 title TEXT NOT NULL, quote TEXT NOT NULL, state TEXT NOT NULL,
 deadline TEXT, previous INTEGER REFERENCES events(id), void INTEGER NOT NULL DEFAULT 0,
 UNIQUE(turn,kind,quote)
);
CREATE INDEX IF NOT EXISTS events_previous ON events(previous,void);
CREATE TABLE IF NOT EXISTS imports (
 sha256 TEXT PRIMARY KEY, name TEXT NOT NULL, original BLOB NOT NULL, imported REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS grants (
 id INTEGER PRIMARY KEY, path TEXT NOT NULL, kind TEXT NOT NULL, UNIQUE(path,kind)
);
CREATE TABLE IF NOT EXISTS grant_scans (
 grant_id INTEGER PRIMARY KEY REFERENCES grants(id) ON DELETE CASCADE, attempted REAL NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS files (
 id INTEGER PRIMARY KEY, grant_id INTEGER NOT NULL REFERENCES grants(id) ON DELETE CASCADE,
 relative TEXT NOT NULL, signature TEXT NOT NULL, sha256 TEXT NOT NULL, updated REAL NOT NULL,
 error TEXT, UNIQUE(grant_id,relative)
);
CREATE VIRTUAL TABLE IF NOT EXISTS file_search USING fts5(
 file_id UNINDEXED, location UNINDEXED, name, text, tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS file_cleanup BEFORE DELETE ON files BEGIN
 DELETE FROM file_search WHERE file_id=old.id;
END;
"""
ACTIVE_EVENT = """
 e.void=0 AND NOT EXISTS (
  SELECT 1 FROM events newer WHERE newer.previous=e.id AND newer.void=0
 )
"""


def check_space(path: Path, extra=0):
    if shutil.disk_usage(path).free < RESERVE + extra:
        raise OSError("The write would cross the 3 GB free-space reserve.")


def match_query(words):
    return " OR ".join(f'"{word}"' for word in dict.fromkeys(words))


class AssistantStore:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.read_only = False
        ancestor = next(p for p in self.path.parents if p.is_dir())
        check_space(ancestor, 2_000_000)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            app_id = conn.execute("PRAGMA application_id").fetchone()[0]
            existing = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
            if app_id != APP_ID and (app_id or existing):
                raise ValueError("Choose a separate Continuity Diary assistant store.")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise ValueError("The assistant store requires a newer Continuity Diary.")
            conn.execute(f"PRAGMA application_id={APP_ID}")
            conn.executescript(SCHEMA)
            conn.execute("PRAGMA user_version=1")
            conn.execute("PRAGMA journal_mode=WAL")

    @classmethod
    def read_existing(cls, path: Path):
        store = cls.__new__(cls)
        store.path = path.resolve(strict=True)
        store.read_only = True
        with store.connect() as conn:
            if conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                raise ValueError("The selected file is not a Continuity Diary store.")
        return store

    @contextmanager
    def connect(self, write=False):
        if write and self.read_only:
            raise ValueError("This Continuity Diary store was opened read-only.")
        if write:
            check_space(self.path.parent, 1_000_000)
        target = self.path.as_uri() + "?mode=ro" if self.read_only else self.path
        conn = sqlite3.connect(target, timeout=10, uri=self.read_only)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        finally:
            conn.close()

    @staticmethod
    def add_turn(conn, thread, uid, role, text, created, reply_to=None, evidence=()):
        row = conn.execute(
            "INSERT INTO turns(id,thread,role,text,created,reply_to,evidence) VALUES(?,?,?,?,?,?,?)",
            (uid, thread, role, text, created, reply_to, json.dumps(evidence, ensure_ascii=False)),
        )
        if role == "user":
            title = conn.execute("SELECT title FROM threads WHERE id=?", (thread,)).fetchone()[0]
            conn.execute("INSERT INTO turn_search(rowid,text,title) VALUES(?,?,?)", (row.lastrowid, text, title))
        return uid

    def record_user(self, thread, text, event_builder):
        now = time.time()
        uid = uuid.uuid4().hex
        thread = thread or uuid.uuid4().hex
        if not text.strip() or len(text) > 32_000:
            raise ValueError("Enter a message of 1 to 32,000 characters.")
        with self.connect(write=True) as conn:
            conn.execute("INSERT OR IGNORE INTO threads VALUES(?,?,?)", (thread, " ".join(text.split())[:90], now))
            self.add_turn(conn, thread, uid, "user", text, now)
            events = event_builder(conn, uid, text)
        return thread, uid, events

    def save_reply(self, user_turn, text, evidence, details=None):
        with self.connect(write=True) as conn:
            row = conn.execute("SELECT thread FROM turns WHERE id=? AND role='user'", (user_turn,)).fetchone()
            if row is None:
                raise ValueError("The saved user message could not be found.")
            reply = conn.execute("SELECT id FROM turns WHERE reply_to=?", (user_turn,)).fetchone()
            if reply:
                return reply["id"]
            identifier = self.add_turn(conn, row["thread"], uuid.uuid4().hex, "assistant", text, time.time(),
                                       reply_to=user_turn, evidence=evidence)
            if details is not None:
                conn.execute("INSERT INTO response_details VALUES(?,?)",
                             (identifier, json.dumps(details, ensure_ascii=False)))
            return identifier

    def response_details(self, reply):
        with self.connect() as conn:
            row = conn.execute("SELECT data FROM response_details WHERE reply=?", (reply,)).fetchone()
            return json.loads(row[0]) if row else {}

    def latest_answer(self, thread):
        with self.connect() as conn:
            row = conn.execute("""SELECT a.*, u.text AS question FROM turns a
                LEFT JOIN turns u ON u.id=a.reply_to
                WHERE a.thread=? AND a.role='assistant' ORDER BY a.seq DESC LIMIT 1""", (thread,)).fetchone()
            return dict(row) if row else None

    def thread_list(self):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT t.id,t.title,t.created,MAX(m.seq) AS last
                FROM threads t LEFT JOIN turns m ON m.thread=t.id
                GROUP BY t.id ORDER BY last DESC
            """)]

    def transcript(self, thread, tail=None):
        with self.connect() as conn:
            if tail is None:
                rows = conn.execute("SELECT * FROM turns WHERE thread=? ORDER BY seq", (thread,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM turns WHERE thread=? ORDER BY seq DESC LIMIT ?",
                                    (thread, tail)).fetchall()[::-1]
            return [dict(row) for row in rows]

    def get_turn(self, uid):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM turns WHERE id=?", (uid,)).fetchone()
            return dict(row) if row else None

    def reply_for(self, uid):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM turns WHERE reply_to=?", (uid,)).fetchone()
            return dict(row) if row else None

    def pending_reply(self, thread):
        with self.connect() as conn:
            row = conn.execute("""
                SELECT u.id FROM turns u LEFT JOIN turns a ON a.reply_to=u.id
                WHERE u.thread=? AND u.role='user' AND u.id NOT LIKE 'import-%' AND a.id IS NULL
                ORDER BY u.seq DESC LIMIT 1
            """, (thread,)).fetchone()
            return row[0] if row else None

    def conversation_hits(self, words, thread, limit=18):
        if not words:
            return []
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("""
                WITH ranked AS (
                 SELECT m.id,m.thread,m.text,t.title,m.created,bm25(turn_search,1,1.4) AS score
                 FROM turn_search JOIN turns m ON m.seq=turn_search.rowid JOIN threads t ON t.id=m.thread
                 WHERE turn_search MATCH ? AND m.thread<>?
                 ORDER BY score,m.seq DESC LIMIT ?
                )
                SELECT * FROM ranked
            """, (match_query(words), thread, limit))]

    def events(self, include_history=False):
        condition = "1" if include_history else ACTIVE_EVENT
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(f"""
                SELECT e.*,u.thread,u.created FROM events e JOIN turns u ON u.id=e.turn
                WHERE {condition} ORDER BY e.id DESC
            """)]

    def rebuild_message_index(self):
        check_space(self.path.parent, self.path.stat().st_size + 1_000_000)
        with self.connect(write=True) as conn:
            conn.execute("DELETE FROM turn_search")
            conn.execute("""
                INSERT INTO turn_search(rowid,text,title)
                SELECT m.seq,m.text,t.title FROM turns m JOIN threads t ON t.id=m.thread WHERE m.role='user'
            """)

    def withdraw_event(self, event_id):
        with self.connect(write=True) as conn:
            row = conn.execute(f"SELECT id FROM events e WHERE e.id=? AND {ACTIVE_EVENT}", (event_id,)).fetchone()
            if row is None:
                raise ValueError("Only an active continuity record can be withdrawn.")
            conn.execute("UPDATE events SET void=1 WHERE id=?", (event_id,))

    def rebuild_events(self, event_builder):
        check_space(self.path.parent, self.path.stat().st_size + 1_000_000)
        with self.connect(write=True) as conn:
            ignored = [tuple(row) for row in conn.execute("SELECT turn,kind,quote FROM events WHERE void=1")]
            conn.execute("DELETE FROM events")
            for turn in conn.execute("SELECT id,text FROM turns WHERE role='user' AND id NOT LIKE 'import-%' ORDER BY seq"):
                event_builder(conn, turn["id"], turn["text"])
                conn.executemany("UPDATE events SET void=1 WHERE turn=? AND kind=? AND quote=?",
                                 [item for item in ignored if item[0] == turn["id"]])


def significant(text, limit=16):
    stop = set("""what whats where when who how why which the a an is was were are am to of in and or do did
    does be can could would should will it its that this those these there here about tell me my our your for
    from with please again get have had has we i you us on at as up out if just want need help find know asked
    mentioned say said discussion conversation remember talk talked previous old earlier more use so s t
    according file files document documents pdf spreadsheet workbook xlsx read check summarize""".split())
    return tuple(dict.fromkeys(word for word in tokens(text) if len(word) > 1 and word not in stop))[:limit]
