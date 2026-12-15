from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .importer import active_chain, content_to_text
from .local_inference import Loopback, local_model_name, local_endpoint


SCHEMA = """
CREATE TABLE IF NOT EXISTS assistant_sessions (
  session_id TEXT PRIMARY KEY, title TEXT NOT NULL, source TEXT NOT NULL,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  raw_json TEXT NOT NULL, sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS assistant_messages (
  message_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL,
  content TEXT NOT NULL, created_at REAL NOT NULL, source_message_id TEXT,
  FOREIGN KEY(session_id) REFERENCES assistant_sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_assistant_messages_session ON assistant_messages(session_id, created_at);
CREATE TABLE IF NOT EXISTS memory_candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, kind TEXT NOT NULL,
  title TEXT NOT NULL, content TEXT NOT NULL, evidence_json TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 0.5, status TEXT NOT NULL DEFAULT 'pending',
  created_at REAL NOT NULL,
  FOREIGN KEY(session_id) REFERENCES assistant_sessions(session_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS durable_memories (
  id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id INTEGER UNIQUE NOT NULL,
  kind TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL,
  evidence_json TEXT NOT NULL, session_id TEXT NOT NULL, created_at REAL NOT NULL,
  FOREIGN KEY(candidate_id) REFERENCES memory_candidates(id),
  FOREIGN KEY(session_id) REFERENCES assistant_sessions(session_id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS durable_memories_fts USING fts5(
  title, content, tokenize='unicode61'
);
"""


def db_connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        return conn
    except BaseException:
        conn.close()
        raise


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _local_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.port is None and parsed.hostname:
        parsed = parsed._replace(netloc=f"{parsed.netloc}:{443 if parsed.scheme == 'https' else 80}")
    return local_endpoint(parsed.geturl())


class LocalModel:
    """Model-independent adapter for local OpenAI-compatible chat servers."""

    def __init__(self, base_url: str | None = None, model: str | None = None, timeout: int = 180):
        self.base_url = _local_url(base_url or os.getenv("CONTINUITY_MODEL_BASE_URL", "http://127.0.0.1:11434/v1"))
        self.model = local_model_name(model or os.getenv("CONTINUITY_MODEL", "qwen3:8b"))
        self.timeout = timeout
        self.client = Loopback(self.base_url)

    def complete(self, messages: list[dict[str, str]], temperature: float = 0.3) -> str:
        data = self.client.json("/chat/completions", {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": False,
        }, timeout=self.timeout)
        try:
            return data["choices"][0]["message"]["content"].strip()
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise RuntimeError("The local model returned an unexpected chat-completions response.") from exc


def _safe_messages(conversation: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize imported ChatGPT exports or simple role/content JSON for prompts."""
    if isinstance(conversation.get("messages"), list):
        out = []
        for i, msg in enumerate(conversation["messages"]):
            if not isinstance(msg, dict):
                continue
            role = msg.get("role", "unknown")
            content = msg.get("content", msg.get("text", ""))
            if isinstance(content, (dict, list)):
                content = json.dumps(content, ensure_ascii=False)
            out.append({"id": str(msg.get("id") or f"m{i+1}"), "role": str(role), "content": str(content)})
        return out

    mapping = conversation.get("mapping") or {}
    active, depths = active_chain(mapping, conversation.get("current_node"))
    nodes = sorted((n for n in mapping.values() if n.get("id") in active and n.get("message")),
                   key=lambda n: depths.get(n.get("id"), 0))
    out = []
    for i, node in enumerate(nodes):
        msg = node["message"]
        author = msg.get("author") or {}
        role = author.get("role") or "unknown"
        content = content_to_text(msg.get("content") or {})
        if content.strip():
            out.append({"id": str(msg.get("id") or node.get("id") or f"m{i+1}"), "role": role, "content": content})
    return out


def _parse_candidates(text: str) -> list[dict[str, Any]]:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return []
        try:
            obj = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return []
    items = obj.get("candidates", []) if isinstance(obj, dict) else []
    return [x for x in items if isinstance(x, dict)][:5]


class ContinuityAssistant:
    def __init__(self, db_path: Path, model: LocalModel | None = None):
        self.db_path = db_path
        self.model = model or LocalModel()
        db_connect(db_path).close()

    def _save_session(self, session_id: str, title: str, source: str, messages: list[dict[str, Any]], original: Any = None) -> None:
        raw = {"schema_version": 1, "session_id": session_id, "title": title, "source": source,
               "messages": messages, "original_import": original}
        raw_json = _canonical(raw)
        now = time.time()
        with closing(db_connect(self.db_path)) as conn, conn:
            old = conn.execute("SELECT created_at FROM assistant_sessions WHERE session_id=?", (session_id,)).fetchone()
            conn.execute("""INSERT INTO assistant_sessions(session_id,title,source,created_at,updated_at,raw_json,sha256)
              VALUES(?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET title=excluded.title,
              source=excluded.source,updated_at=excluded.updated_at,raw_json=excluded.raw_json,sha256=excluded.sha256""",
              (session_id, title, source, old[0] if old else now, now, raw_json, _hash(raw_json)))
            conn.execute("DELETE FROM assistant_messages WHERE session_id=?", (session_id,))
            conn.executemany("""INSERT INTO assistant_messages(message_id,session_id,role,content,created_at,source_message_id)
              VALUES(?,?,?,?,?,?)""", [(str(m["id"]), session_id, str(m["role"]), str(m["content"]),
              float(m.get("created_at", now)), m.get("source_message_id")) for m in messages])

    def _accepted_memories(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        if not query.strip():
            return []
        terms = [re.sub(r'[^\w-]', '', x) for x in query.split()]
        terms = [x for x in terms if len(x) > 1][:8]
        if not terms:
            return []
        conn = db_connect(self.db_path)
        try:
            match = " OR ".join('"' + x.replace('"', '""') + '"' for x in terms)
            try:
                rows = conn.execute("""SELECT d.id,d.kind,d.title,d.content,d.evidence_json,d.session_id,s.title AS source_title,
                  snippet(durable_memories_fts,1,'[',']',' … ',20) AS hit
                  FROM durable_memories_fts f JOIN durable_memories d ON d.id=f.rowid
                  JOIN assistant_sessions s ON s.session_id=d.session_id
                  WHERE durable_memories_fts MATCH ? ORDER BY bm25(durable_memories_fts) LIMIT ?""", (match, limit)).fetchall()
            except sqlite3.OperationalError:
                rows = []
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def _propose(self, session_id: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        user_turns = [m for m in messages if m["role"] == "user"]
        if not user_turns:
            return []
        sample = [{"id": m["id"], "role": m["role"], "content": m["content"][:4000]} for m in messages[-24:]]
        extraction = self.model.complete([
            {"role": "system", "content": (
                "Identify at most 3 genuinely durable user-stated developments worth asking the user to preserve: "
                "decisions, stable preferences/rules, meaningful evolving interpretations, project state, or open loops. "
                "Ignore assistant claims unless the user explicitly confirms them. Do not preserve ordinary chat or temporary trivia. "
                "Every candidate must cite an exact verbatim quote from a user message and that message's id. "
                "Return only JSON: {\"candidates\":[{\"kind\":\"decision|insight|state_change|open_loop|rule\","
                "\"title\":string,\"content\":string,\"evidence\":[{\"message_id\":string,\"quote\":string}],\"confidence\":number}]}"
            )},
            {"role": "user", "content": json.dumps(sample, ensure_ascii=False)},
        ], temperature=0.1)
        accepted = []
        user_by_id = {str(m["id"]): str(m["content"]) for m in user_turns}
        allowed_kinds = {"decision", "insight", "state_change", "open_loop", "rule"}
        for item in _parse_candidates(extraction):
            title, content = str(item.get("title", "")).strip(), str(item.get("content", "")).strip()
            kind = str(item.get("kind", "insight"))
            evidence = item.get("evidence")
            if kind not in allowed_kinds or not title or not content or not isinstance(evidence, list):
                continue
            valid_evidence = []
            for e in evidence:
                if not isinstance(e, dict):
                    continue
                mid, quote = str(e.get("message_id", "")), str(e.get("quote", "")).strip()
                if mid in user_by_id and quote and quote in user_by_id[mid]:
                    valid_evidence.append({"message_id": mid, "quote": quote})
            if not valid_evidence:
                continue
            conf = item.get("confidence", 0.5)
            try:
                conf = min(1.0, max(0.0, float(conf)))
            except (ValueError, TypeError):
                conf = 0.5
            accepted.append((kind, title[:160], content[:3000], valid_evidence, conf))

        with closing(db_connect(self.db_path)) as conn, conn:
            for kind, title, content, evidence, conf in accepted:
                # An extraction retry should not create duplicate pending candidates.
                exists = conn.execute("SELECT id FROM memory_candidates WHERE session_id=? AND title=? AND status='pending'", (session_id, title)).fetchone()
                if exists:
                    continue
                cur = conn.execute("""INSERT INTO memory_candidates(session_id,kind,title,content,evidence_json,confidence,created_at)
                  VALUES(?,?,?,?,?,?,?)""", (session_id, kind, title, content, _canonical(evidence), conf, time.time()))
                yield_id = cur.lastrowid
        return self.pending_candidates(session_id=session_id)

    def pending_candidates(self, session_id: str | None = None) -> list[dict[str, Any]]:
        conn = db_connect(self.db_path)
        try:
            sql = """SELECT c.id,c.session_id,c.kind,c.title,c.content,c.evidence_json,c.confidence,c.created_at,s.title AS source_title
              FROM memory_candidates c JOIN assistant_sessions s ON s.session_id=c.session_id WHERE c.status='pending'"""
            args: tuple[Any, ...] = ()
            if session_id:
                sql += " AND c.session_id=?"
                args = (session_id,)
            sql += " ORDER BY c.created_at DESC,c.id DESC"
            rows = conn.execute(sql, args).fetchall()
            return [{**dict(r), "evidence": json.loads(r["evidence_json"])} for r in rows]
        finally:
            conn.close()

    def chat(self, message: str, session_id: str | None = None) -> dict[str, Any]:
        message = message.strip()
        if not message:
            raise ValueError("Write a message first.")
        sid = session_id or str(uuid.uuid4())
        conn = db_connect(self.db_path)
        try:
            row = conn.execute("SELECT title,source,raw_json FROM assistant_sessions WHERE session_id=?", (sid,)).fetchone()
        finally:
            conn.close()
        if row:
            raw = json.loads(row["raw_json"])
            messages = raw["messages"]
            original = raw.get("original_import")
            title = row["title"]
            source = row["source"]
        else:
            messages, original, title, source = [], None, message[:72], "live"
        user_msg = {"id": str(uuid.uuid4()), "role": "user", "content": message, "created_at": time.time()}
        messages.append(user_msg)
        self._save_session(sid, title, source, messages, original=original)

        memories = self._accepted_memories(message)
        memory_context = "\n\n".join(
            f"[Memory {m['id']} | {m['kind']} | source conversation: {m['source_title']} | source session: {m['session_id']}]\n"
            f"{m['content']}\nUser evidence: " + "; ".join(e["quote"] for e in json.loads(m["evidence_json"]))
            for m in memories
        )
        system = (
            "You are a thoughtful, analytical personal assistant. Respond naturally and challenge reasoning when warranted. "
            "Use retrieved memories as user-attributed prior context, not unquestionable truth. They may be outdated; distinguish "
            "the quoted user evidence from any inference. When relevant, cite the memory number and source conversation title. "
            "Do not claim a memory exists if none was provided."
        )
        if memory_context:
            system += "\n\nRetrieved prior context (source-linked; may be superseded):\n" + memory_context
        prompt_messages = [{"role": "system", "content": system}]
        prompt_messages.extend({"role": m["role"], "content": m["content"]} for m in messages[-30:])
        try:
            answer = self.model.complete(prompt_messages, temperature=0.7)
        except RuntimeError as exc:
            return {"session_id": sid, "title": title, "answer": "", "error": str(exc), "candidates": [], "retrieved": []}
        answer_msg = {"id": str(uuid.uuid4()), "role": "assistant", "content": answer, "created_at": time.time()}
        messages.append(answer_msg)
        self._save_session(sid, title, source, messages, original=original)
        extraction_error = None
        try:
            candidates = self._propose(sid, messages)
        except RuntimeError as exc:
            candidates, extraction_error = [], str(exc)
        return {"session_id": sid, "title": title, "answer": answer, "candidates": candidates,
                "extraction_error": extraction_error,
                "retrieved": [{"id": m["id"], "kind": m["kind"], "title": m["title"], "content": m["content"],
                               "source_title": m["source_title"], "session_id": m["session_id"],
                               "evidence": json.loads(m["evidence_json"])} for m in memories]}

    def import_conversation(self, original: Any, analyze: bool = True) -> dict[str, Any]:
        if isinstance(original, list):
            if len(original) != 1:
                raise ValueError("Select one conversation JSON object. A multi-conversation export is not accepted in this first slice.")
            original = original[0]
        if not isinstance(original, dict):
            raise ValueError("Expected one conversation object in JSON.")
        messages = _safe_messages(original)
        if not messages:
            raise ValueError("No readable messages found in that conversation.")
        sid = str(uuid.uuid4())
        title = str(original.get("title") or "Imported conversation")[:160]
        # Preserve the imported object byte-for-byte at the JSON data level, alongside normalized turns.
        self._save_session(sid, title, "imported", messages, original=original)
        analysis_error = None
        try:
            candidates = self._propose(sid, messages) if analyze else []
        except RuntimeError as exc:
            candidates, analysis_error = [], str(exc)
        return {"session_id": sid, "title": title, "message_count": len(messages), "messages": messages,
                "candidates": candidates, "analysis_error": analysis_error}

    def decide_candidate(self, candidate_id: int, accept: bool) -> dict[str, Any]:
        with closing(db_connect(self.db_path)) as conn, conn:
            row = conn.execute("SELECT * FROM memory_candidates WHERE id=? AND status='pending'", (candidate_id,)).fetchone()
            if not row:
                raise ValueError("That review candidate is no longer pending.")
            status = "accepted" if accept else "rejected"
            conn.execute("UPDATE memory_candidates SET status=? WHERE id=?", (status, candidate_id))
            memory_id = None
            if accept:
                cur = conn.execute("""INSERT INTO durable_memories(candidate_id,kind,title,content,evidence_json,session_id,created_at)
                  VALUES(?,?,?,?,?,?,?)""", (candidate_id,row["kind"],row["title"],row["content"],row["evidence_json"],row["session_id"],time.time()))
                memory_id = cur.lastrowid
                conn.execute("INSERT INTO durable_memories_fts(rowid,title,content) VALUES(?,?,?)", (memory_id,row["title"],row["content"]))
            return {"candidate_id": candidate_id, "status": status, "memory_id": memory_id}

    def search_memories(self, query: str) -> list[dict[str, Any]]:
        return self._accepted_memories(query, limit=10)

    def session(self, session_id: str) -> dict[str, Any] | None:
        conn = db_connect(self.db_path)
        try:
            row = conn.execute("SELECT session_id,title,source,created_at,updated_at,raw_json,sha256 FROM assistant_sessions WHERE session_id=?", (session_id,)).fetchone()
            if not row:
                return None
            result = dict(row)
            result["conversation"] = json.loads(result.pop("raw_json"))
            return result
        finally:
            conn.close()


def make_handler(assistant: ContinuityAssistant, static_dir: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[http] {self.address_string()} {fmt % args}")

        def _json(self, status: int, data: Any) -> None:
            payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _body(self) -> dict[str, Any]:
            size = int(self.headers.get("Content-Length", "0"))
            if size > 5_000_000:
                raise ValueError("Request is too large (5 MB maximum).")
            value = json.loads(self.rfile.read(size).decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Expected a JSON object.")
            return value

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/":
                payload = (static_dir / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif path == "/api/candidates":
                self._json(200, {"candidates": assistant.pending_candidates()})
            elif path == "/api/memories":
                from urllib.parse import parse_qs
                q = parse_qs(urlparse(self.path).query).get("q", [""])[0]
                self._json(200, {"memories": assistant.search_memories(q)})
            else:
                self._json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                data = self._body()
                if path == "/api/chat":
                    result = assistant.chat(str(data.get("message", "")), data.get("session_id"))
                    self._json(200, result)
                elif path == "/api/import":
                    result = assistant.import_conversation(data.get("conversation"), bool(data.get("analyze", True)))
                    self._json(200, result)
                elif path.startswith("/api/candidates/") and path.endswith("/decision"):
                    cid = int(path.split("/")[3])
                    result = assistant.decide_candidate(cid, bool(data.get("accept")))
                    self._json(200, result)
                else:
                    self._json(404, {"error": "Not found"})
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except RuntimeError as exc:
                self._json(502, {"error": str(exc)})
            except Exception as exc:
                self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    return Handler


def serve(db_path: Path, host: str = "127.0.0.1", port: int = 8765) -> None:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("For privacy, the web interface can bind only to loopback.")
    assistant = ContinuityAssistant(db_path)
    static_dir = Path(__file__).resolve().parent / "static"
    server = ThreadingHTTPServer((host, port), make_handler(assistant, static_dir))
    print(f"Continuity Assistant is local at http://{host}:{port}")
    print(f"SQLite archive: {db_path.resolve()}")
    print(f"Local model endpoint: {assistant.model.base_url} ({assistant.model})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping local assistant…")
    finally:
        server.server_close()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Run the local Continuity Assistant.")
    parser.add_argument("--db", type=Path, default=Path("continuity_assistant.sqlite3"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    serve(args.db, args.host, args.port)
