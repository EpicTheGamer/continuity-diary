import hashlib
import json
import sqlite3
import tempfile
import time
import tkinter as tk
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from continuity_diary.brief import PAST_CHANGES, PAST_COMPLETIONS, TASKS, build_brief, render_overview
from continuity_diary.browser import clean_display_text
from continuity_diary.desktop import App
from continuity_diary.importer import create_archive, import_export, raw_conversation
from continuity_diary.markdown_view import runs
from continuity_diary.retrieval import ARCHIVE, Hit, conversation_view, search, validate_archive
from continuity_diary.reader_diagnostics import ReaderDiagnostics
from continuity_diary.semantic_links import suggest_links

DEMO = Path(__file__).resolve().parents[1] / "continuity_diary" / "static" / "demo-conversations.json"


class PortfolioWorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.archive = self.root / "reader.sqlite3"

    def test_export_zip_reopens_read_only_and_does_not_extract_other_members(self):
        export = self.root / "download.zip"
        with ZipFile(export, "w") as bundle:
            bundle.write(DEMO, "ChatGPT/conversations-000.json")
            bundle.writestr("../untouched.txt", "External asset")
        before = hashlib.sha256(export.read_bytes()).digest()
        summary = create_archive(export, self.archive)
        self.assertEqual(summary.conversations, 6)
        archive_hash = hashlib.sha256(self.archive.read_bytes()).digest()
        self.assertEqual(validate_archive(self.archive), 6)
        hits, _, errors = search(self.archive, (), "harbor lantern")
        self.assertEqual(len(hits), 5)
        self.assertFalse(errors)
        self.assertEqual(hashlib.sha256(self.archive.read_bytes()).digest(), archive_hash)
        self.assertEqual(hashlib.sha256(export.read_bytes()).digest(), before)
        self.assertFalse((self.root.parent / "untouched.txt").exists())
        duplicate = import_export(export, self.archive)
        self.assertEqual((duplicate.conversations, duplicate.unchanged), (0, 6))

    def test_bad_export_never_publishes_archive_or_modifies_unrelated_sqlite(self):
        invalid = self.root / "wrong.zip"
        with ZipFile(invalid, "w") as bundle:
            bundle.write(DEMO, "conversations-000.json")
            bundle.writestr("conversations-001.json", '[{"id":"unrelated data"}]')
        with self.assertRaisesRegex(ValueError, "supported ChatGPT export"):
            create_archive(invalid, self.archive)
        self.assertFalse(self.archive.exists())
        with closing(sqlite3.connect(self.archive)) as conn:
            conn.execute("CREATE TABLE inventory (name TEXT)")
        before = self.archive.read_bytes()
        with self.assertRaisesRegex(ValueError, "compatible Continuity Diary"):
            import_export(DEMO, self.archive)
        with self.assertRaises(FileExistsError):
            create_archive(DEMO, self.archive)
        self.assertEqual(self.archive.read_bytes(), before)

    def test_fictional_history_highlights_evidence_without_inventing_current_status(self):
        create_archive(DEMO, self.archive)
        briefing = build_brief(self.archive, (), "What did we discuss about Harbor Lantern, and what changed?")
        self.assertTrue(any(entry.section == PAST_CHANGES and "North Pier Hall" in entry.text for entry in briefing.entries))
        self.assertTrue(any(entry.section == PAST_COMPLETIONS and "printed signs" in entry.text
                            for entry in briefing.entries))
        self.assertFalse(any(entry.section == TASKS for entry in briefing.entries))
        overview = render_overview(briefing)
        self.assertIn("North Pier Hall", overview)
        self.assertIn("do not establish current status", overview)
        self.assertLess(len(overview), 2900)
        self.assertIn("No matching evidence", render_overview(build_brief(self.archive, (), "rarebirdspaceship")))

    def test_reader_prefers_a_complete_title_match_to_repeated_body_mentions(self):
        title_match = {"id": "titled", "title": "Boardwalk survey", "current_node": "titled-message",
                       "mapping": {"titled-message": {"parent": None, "message": {"id": "titled-message",
                                   "author": {"role": "user"}, "content": {"parts": ["Confirm the schedule."]}}}}}
        incidental = {"id": "incidental", "title": "Weekly notes", "current_node": "incidental-message",
                      "mapping": {"incidental-message": {"parent": None, "message": {"id": "incidental-message",
                                  "author": {"role": "user"}, "content": {"parts": ["Boardwalk survey " * 20]}}}}}
        source = self.root / "conversations.json"
        source.write_text(json.dumps([title_match, incidental]), encoding="utf-8")
        create_archive(source, self.archive)
        hits, _, _ = search(self.archive, (), "boardwalk survey", size=1)
        self.assertEqual(hits[0].key, "titled")

    def test_reader_returns_original_markdown_and_formats_tables_without_firing_links(self):
        create_archive(DEMO, self.archive)
        hit = Hit(ARCHIVE, "fictional-harbor-rain", "Venue switch", "")
        _, messages = conversation_view(hit, self.archive)
        raw = json.loads(raw_conversation(self.archive, hit.key))
        original = messages[1][1]
        self.assertEqual(original, raw["mapping"]["fictional-harbor-rain-2"]["message"]["content"]["parts"][0])
        tokens = list(runs(clean_display_text(original, preserve_layout=True)))
        self.assertTrue(any("md-h1" in styles for _, styles in tokens))
        self.assertTrue(any("md-bold" in styles for _, styles in tokens))
        self.assertTrue(any("md-emphasis" in styles for _, styles in tokens))
        self.assertTrue(any("md-table-row" in styles and "Pier doors" in text for text, styles in tokens))
        self.assertIn(("    print(x)\n", ("md-codeblock",)),
                      list(runs(clean_display_text("```python\n    print(x)\n```", preserve_layout=True))))

    def test_model_suggestions_cannot_create_claims_or_unknown_citations(self):
        create_archive(DEMO, self.archive)
        briefing = build_brief(self.archive, (), "harbor lantern")

        class LocalModel:
            def complete(self, messages, **_):
                records = json.loads(messages[-1]["content"])
                first, second = records[0]["ref"], records[1]["ref"]
                return json.dumps({"links": [
                    {"first": first, "second": second, "relation": "possible update"},
                    {"first": 1000, "second": second, "relation": "related"},
                    {"first": first, "second": second, "relation": "completed"},
                ]})

        links = suggest_links(briefing, LocalModel())
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0][2], "possible update")
        self.assertFalse(any(entry.section == TASKS for entry in briefing.entries))

    def test_existing_archive_join_uses_both_message_identity_columns(self):
        with closing(sqlite3.connect(self.archive)) as conn:
            conn.executescript("""
                CREATE TABLE conversations(conversation_id TEXT PRIMARY KEY, title TEXT, update_time REAL,
                                           create_time REAL);
                CREATE TABLE messages (conversation_id TEXT, message_id TEXT, active_path INTEGER, role TEXT,
                                       content_type TEXT, content_json TEXT,
                                       PRIMARY KEY (conversation_id,message_id));
                CREATE VIRTUAL TABLE message_fts USING fts5(text_content,title,role,conversation_id UNINDEXED,
                                                           message_id UNINDEXED);
                INSERT INTO conversations VALUES ('a','Fictional event',1,1),('b','Other event',2,2);
                INSERT INTO messages VALUES ('a','shared',0,'user','text','{}'),('b','shared',1,'user','text','{}');
                INSERT INTO message_fts VALUES ('lantern code','Fictional event','user','a','shared');
            """)
        hits, counts, errors = search(self.archive, (), "lantern code")
        self.assertFalse(errors)
        self.assertEqual((hits, counts[ARCHIVE]), ([], 0))

    def test_diagnostics_accept_only_fixed_events_and_numeric_metrics(self):
        path = self.root / "reader-diagnostics.jsonl"
        diagnostic = ReaderDiagnostics(path)
        diagnostic.record("brief", "error", {"lookup_ms": 5.3, "entries": 2, "query": "private phrase",
                                             "render_ms": "private phrase"})
        diagnostic.record("private phrase", "ok", {})
        saved = path.read_text(encoding="utf-8")
        self.assertNotIn("private phrase", saved)
        event = json.loads(saved)
        self.assertEqual((event["operation"], event["status"], event["lookup_ms"]), ("brief", "error", 5.3))

    def test_native_first_run_import_reopen_and_isolated_demo(self):
        settings = self.root / "fresh-profile" / "settings.json"
        try:
            reader = App(config_path=settings, autoload=False)
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        reader.withdraw()

        def wait(predicate):
            deadline = time.monotonic() + 12
            while not predicate():
                reader.update()
                if time.monotonic() > deadline:
                    self.fail(reader.status.get())
                time.sleep(0.01)

        def button(widget, label):
            for child in widget.winfo_children():
                if "text" in child.keys() and child.cget("text") == label:
                    return child
                match = button(child, label)
                if match is not None:
                    return match
            return None

        try:
            with patch("continuity_diary.desktop.filedialog.askopenfilename", return_value=str(DEMO)), \
                 patch("continuity_diary.desktop.filedialog.asksaveasfilename", return_value=str(self.archive)):
                reader.import_button.invoke()
                button(reader, "Choose ZIP or JSON…").invoke()
                button(reader, "Create archive…").invoke()
                wait(lambda: reader.db == self.archive.resolve() and not reader.busy and reader.hits)
            saved = settings.read_bytes()
            self.assertNotIn("Brain Dump Ledger", saved.decode())
            reader.close()

            with patch("continuity_diary.desktop.create_archive", side_effect=AssertionError("Unexpected re-import")):
                reader = App(config_path=settings)
                reader.withdraw()
                wait(lambda: reader.db == self.archive.resolve() and not reader.busy and reader.hits)
            key = next(key for key, hit in reader.hits.items() if hit.key == "fictional-harbor-rain")
            reader.tree.selection_set(key)
            reader.read_selected()
            wait(lambda: not reader.busy and reader.selected)
            self.assertTrue(reader.reader.tag_ranges("md-table-row"))
            self.assertIn("| Venue | Library terrace | North Pier Hall |", reader.original_reader.get("1.0", "end"))

            reader.open_demo.invoke()
            wait(lambda: reader.demo is not None and reader.brief is not None and not reader.busy)
            self.assertIn("North Pier Hall", reader.brief_reader.get("1.0", "end"))
            self.assertIn("Fictional demo", reader.archive_label.get())
            self.assertFalse(reader.evidence_drawn)
            reader.tabs.select(reader.evidence_tab)
            wait(lambda: reader.evidence_drawn)
            self.assertTrue(reader.evidence_reader.tag_ranges("md-table-row"))
            self.assertTrue(reader.evidence_reader.tag_ranges("md-codeblock"))
            self.assertEqual(settings.read_bytes(), saved)
            self.assertNotEqual(reader.db, self.archive)
        finally:
            if reader.winfo_exists():
                reader.destroy()
