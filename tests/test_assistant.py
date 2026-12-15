from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

from continuity_diary.assistant import ContinuityAssistant, LocalModel, _safe_messages, make_handler, db_connect


class FakeModel:
    def __init__(self):
        self.calls = []

    def complete(self, messages, temperature=0.3):
        self.calls.append(messages)
        system = messages[0]["content"]
        if "Identify at most 3 genuinely durable" in system:
            turns = json.loads(messages[1]["content"])
            user_turn = next(m for m in turns if m["role"] == "user")
            quote = "I decided to keep the raw conversation as the source of truth."
            return json.dumps({"candidates": [{
                "kind": "decision", "title": "Keep raw conversations canonical",
                "content": "The user decided raw conversations remain the source of truth.",
                "evidence": [{"message_id": user_turn["id"], "quote": quote}], "confidence": 0.98,
            }]})
        return "That gives us a clear evidence trail."


class AssistantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "assistant.sqlite3"
        self.model = FakeModel()
        self.app = ContinuityAssistant(self.db, self.model)

    def tearDown(self):
        self.tmp.cleanup()

    def test_database_connections_close_after_success_and_failure(self):
        # Hold references so CPython GC cannot accidentally conceal a leak.
        connections = []

        def tracked_connect(path):
            conn = db_connect(path)
            connections.append(conn)
            return conn

        with patch("continuity_diary.assistant.db_connect", side_effect=tracked_connect):
            result = self.app.chat("I decided to keep the raw conversation as the source of truth.")
            candidate = result["candidates"][0]
            self.app.decide_candidate(candidate["id"], True)
            with self.assertRaises(ValueError):
                self.app.decide_candidate(candidate["id"], True)
            self.assertEqual(len(self.app.search_memories("raw source")), 1)
        self.assertGreater(len(connections), 5)
        for conn in connections:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_chat_preserves_raw_before_review_and_retrieves_after_accept(self):
        text = "I decided to keep the raw conversation as the source of truth."
        first = self.app.chat(text)
        stored = self.app.session(first["session_id"])
        self.assertEqual(stored["conversation"]["messages"][0]["content"], text)
        self.assertEqual(len(stored["sha256"]), 64)
        self.assertEqual(len(first["candidates"]), 1)
        candidate = first["candidates"][0]
        self.assertEqual(candidate["evidence"][0]["quote"], text)

        rejected = self.app.decide_candidate(candidate["id"], False)
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(self.app.search_memories("raw source"), [])

        second = self.app.chat("What did I decide about the source of truth?")
        self.assertEqual(second["retrieved"], [])
        # Create a second independent user statement and accept it.
        again = self.app.chat("I decided to keep the raw conversation as the source of truth.")
        accepted = self.app.decide_candidate(again["candidates"][0]["id"], True)
        self.assertEqual(accepted["status"], "accepted")
        third = self.app.chat("What is my source-of-truth decision?")
        self.assertEqual(len(third["retrieved"]), 1)
        self.assertEqual(third["retrieved"][0]["source_title"], again["title"])
        self.assertIn("raw conversations remain the source of truth", self.model.calls[-2][0]["content"])

    def test_imported_chatgpt_export_keeps_original_and_maps_active_branch(self):
        raw = {
            "id": "synthetic-1", "title": "Synthetic project discussion", "current_node": "u2",
            "mapping": {
                "root": {"id": "root", "parent": None, "message": None},
                "u1": {"id": "u1", "parent": "root", "message": {"id": "u1", "author": {"role": "user"}, "content": {"content_type": "text", "parts": ["I decided to keep the raw conversation as the source of truth."]}}},
                "a1": {"id": "a1", "parent": "u1", "message": {"id": "a1", "author": {"role": "assistant"}, "content": {"content_type": "text", "parts": ["A response"]}}},
                "u2": {"id": "u2", "parent": "a1", "message": {"id": "u2", "author": {"role": "user"}, "content": {"content_type": "text", "parts": ["Keep the source reliable."]}}},
                "alt": {"id": "alt", "parent": "u1", "message": {"id": "alt", "author": {"role": "assistant"}, "content": {"content_type": "text", "parts": ["This branch is not active"]}}},
            },
        }
        normalized = _safe_messages(raw)
        self.assertEqual([m["id"] for m in normalized], ["u1", "a1", "u2"])
        result = self.app.import_conversation(raw)
        session = self.app.session(result["session_id"])
        self.assertEqual(session["conversation"]["original_import"], raw)
        self.assertEqual(session["source"], "imported")
        self.assertEqual(result["message_count"], 3)
        # Continuing the imported thread must not replace the exact imported source.
        self.app.chat("Can you retrieve that?", result["session_id"])
        session2 = self.app.session(result["session_id"])
        self.assertEqual(session2["conversation"]["original_import"], raw)

    def test_model_rejects_nonverbatim_evidence(self):
        class InventingModel(FakeModel):
            def complete(self, messages, temperature=0.3):
                self.calls.append(messages)
                if "Identify at most 3 genuinely durable" in messages[0]["content"]:
                    return json.dumps({"candidates": [{"kind": "rule", "title": "Invented", "content": "Not supported.",
                        "evidence": [{"message_id": "m1", "quote": "I said a different thing."}]}]})
                return "Okay."
        app = ContinuityAssistant(self.db, InventingModel())
        result = app.chat("Just chatting about lunch.")
        self.assertEqual(result["candidates"], [])

    def test_http_interface_end_to_end_with_synthetic_model_server(self):
        # This local fake implements only the OpenAI-compatible route we depend on.
        class ModelHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers["Content-Length"])
                body = json.loads(self.rfile.read(n))
                system = body["messages"][0]["content"]
                if "Identify at most 3 genuinely durable" in system:
                    turns = json.loads(body["messages"][1]["content"])
                    user = next(m for m in turns if m["role"] == "user")
                    quote = "I decided to keep the raw conversation as the source of truth."
                    content = json.dumps({"candidates": [{"kind": "decision", "title": "Raw source is canonical",
                        "content": "Keep original conversation evidence intact.", "evidence": [{"message_id": user["id"], "quote": quote}]}]})
                else:
                    content = "Understood."
                payload = json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(payload))); self.end_headers(); self.wfile.write(payload)
            def log_message(self, *_):
                pass

        model_server = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
        thread = threading.Thread(target=model_server.serve_forever, daemon=True); thread.start()
        try:
            app = ContinuityAssistant(self.db, LocalModel(f"http://127.0.0.1:{model_server.server_port}/v1", "synthetic"))
            web = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app, Path(__file__).parents[1] / "continuity_diary" / "static"))
            web_thread = threading.Thread(target=web.serve_forever, daemon=True); web_thread.start()
            try:
                body = json.dumps({"message": "I decided to keep the raw conversation as the source of truth."}).encode()
                req = Request(f"http://127.0.0.1:{web.server_port}/api/chat", data=body, headers={"Content-Type": "application/json"})
                with urlopen(req) as response:
                    result = json.loads(response.read())
                with urlopen(f"http://127.0.0.1:{web.server_port}/") as response:
                    self.assertIn(b"Continuity Assistant", response.read())
                self.assertEqual(result["answer"], "Understood.")
                self.assertEqual(len(result["candidates"]), 1)
                self.assertEqual(app.session(result["session_id"])["conversation"]["messages"][0]["content"], "I decided to keep the raw conversation as the source of truth.")
                saved = app.decide_candidate(result["candidates"][0]["id"], True)
                self.assertEqual(len(app.search_memories("raw conversation")), 1)
                self.assertEqual(saved["status"], "accepted")
            finally:
                web.shutdown(); web.server_close()
        finally:
            model_server.shutdown(); model_server.server_close()

    def test_remote_model_endpoint_is_rejected(self):
        with self.assertRaises(ValueError):
            LocalModel("https://example.com/v1")

    def test_source_is_still_saved_when_local_model_is_offline(self):
        class OfflineModel:
            def complete(self, *_args, **_kwargs):
                raise RuntimeError("local server is offline")
        app = ContinuityAssistant(self.db, OfflineModel())
        result = app.chat("Keep this thought even if the model is off.")
        self.assertIn("offline", result["error"])
        self.assertEqual(app.session(result["session_id"])["conversation"]["messages"][0]["content"],
                         "Keep this thought even if the model is off.")
        imported = app.import_conversation({"title": "offline import", "messages": [
            {"id": "u1", "role": "user", "content": "A source statement."}]})
        self.assertIn("offline", imported["analysis_error"])
        self.assertIsNotNone(app.session(imported["session_id"]))


if __name__ == "__main__":
    unittest.main()
