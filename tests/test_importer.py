import json
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path

from continuity_diary.importer import active_chain, conversation_rows, import_export, raw_conversation, search


def sample_conversation():
    return {
        "conversation_id": "conv-1",
        "id": "conv-1",
        "title": "Branch test",
        "create_time": 1.0,
        "update_time": 5.0,
        "current_node": "a2",
        "default_model_slug": "test-model",
        "is_archived": False,
        "is_starred": None,
        "memory_scope": "global_enabled",
        "mapping": {
            "root": {"id": "root", "message": None, "parent": None},
            "u1": {"id": "u1", "parent": "root", "message": {
                "id": "u1", "author": {"role": "user", "name": None},
                "content": {"content_type": "text", "parts": ["question"]},
                "create_time": 2.0}},
            "old": {"id": "old", "parent": "u1", "message": {
                "id": "old", "author": {"role": "assistant", "name": None},
                "content": {"content_type": "text", "parts": ["abandoned answer"]},
                "create_time": 3.0}},
            "a1": {"id": "a1", "parent": "u1", "message": {
                "id": "a1", "author": {"role": "assistant", "name": None},
                "content": {"content_type": "text", "parts": ["selected answer"]},
                "create_time": 3.1}},
            "u2": {"id": "u2", "parent": "a1", "message": {
                "id": "u2", "author": {"role": "user", "name": None},
                "content": {"content_type": "text", "parts": ["followup"]},
                "create_time": 4.0}},
            "a2": {"id": "a2", "parent": "u2", "message": {
                "id": "a2", "author": {"role": "assistant", "name": None},
                "content": {"content_type": "text", "parts": ["final answer"]},
                "create_time": 5.0}},
        }
    }


class ImporterTests(unittest.TestCase):
    def test_active_chain_selects_current_branch(self):
        c = sample_conversation()
        active, depths = active_chain(c["mapping"], c["current_node"])
        self.assertEqual(active, {"root", "u1", "a1", "u2", "a2"})
        self.assertNotIn("old", active)
        self.assertEqual(depths["a2"], 4)

    def test_conversation_rows_preserve_alternate(self):
        c = sample_conversation()
        conv, messages = conversation_rows(c, "conversations-000.json")
        by_id = {m["message_id"]: m for m in messages}
        self.assertEqual(by_id["old"]["active_path"], 0)
        self.assertEqual(by_id["a2"]["active_path"], 1)
        raw = json.loads(zlib.decompress(conv["raw_json_zlib"]).decode("utf-8"))
        self.assertEqual(raw["mapping"]["old"]["message"]["content"]["parts"][0], "abandoned answer")

    def test_import_and_fts_default_to_active_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "conversations-000.json").write_text(json.dumps([sample_conversation()]), encoding="utf-8")
            db = root / "archive.sqlite3"
            s = import_export(root, db)
            self.assertEqual(s.conversations, 1)
            self.assertEqual(s.messages, 5)
            self.assertEqual(s.off_branch_messages, 1)
            self.assertEqual(len(search(db, "selected")), 1)
            self.assertEqual(len(search(db, "abandoned")), 0)
            self.assertEqual(len(search(db, "abandoned", active_only=False)), 1)

    def test_reimport_does_not_duplicate(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            file = root / "conversations-000.json"
            file.write_text(json.dumps([sample_conversation()]), encoding="utf-8")
            db = root / "archive.sqlite3"
            import_export(root, db)
            repeated = import_export(root, db)
            self.assertEqual((repeated.conversations, repeated.unchanged), (0, 1))
            conn = sqlite3.connect(db)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 5)
            finally:
                conn.close()

    def test_new_revision_preserves_original_and_an_older_import_cannot_replace_it(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "conversations-000.json"
            db = root / "archive.sqlite3"
            original = sample_conversation()
            original_sha = conversation_rows(original, src.name)[0]["raw_sha256"]
            src.write_text(json.dumps([original]), encoding="utf-8")
            import_export(src, db)
            updated = sample_conversation()
            updated["update_time"] = 8.0
            updated["mapping"]["a2"]["message"]["content"]["parts"] = ["revised transcript"]
            src.write_text(json.dumps([updated]), encoding="utf-8")
            import_export(src, db)
            src.write_text(json.dumps([original]), encoding="utf-8")
            result = import_export(src, db)
            self.assertEqual(result.historical, 1)
            self.assertEqual(json.loads(raw_conversation(db, "conv-1")), updated)
            self.assertEqual(json.loads(raw_conversation(db, "conv-1", original_sha)), original)
            self.assertEqual(len(search(db, "revised")), 1)


if __name__ == "__main__":
    unittest.main()
