"""Regressions from the native launcher acceptance cases."""
import json
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from continuity_diary.desktop import App
from continuity_diary.importer import create_archive
from continuity_diary.topic_answer import answer_topic


DEMO = Path(__file__).resolve().parents[1] / "continuity_diary" / "static" / "demo-conversations.json"


class AcceptanceRepairs(unittest.TestCase):
    def test_fresh_indirect_request_does_not_search_unrelated_threads(self):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "test.sqlite3"
            create_archive(DEMO, archive)
            answer = answer_topic(archive, (), "Did we ever settle that?")
            self.assertEqual(answer.lines[0].kind, "Clarification")
            self.assertFalse(answer.brief.entries)

    def test_named_thread_retrieves_the_original_preference(self):
        with tempfile.TemporaryDirectory() as folder:
            archive, source = Path(folder) / "test.sqlite3", Path(folder) / "conversations.json"
            data = json.loads(DEMO.read_bytes())
            thread = data[0]
            existing = next(node for node in thread["mapping"].values() if node.get("message")
                            and node["message"]["author"]["role"] == "user")
            existing["message"]["content"]["parts"].append("I prefer a single appointment window.")
            source.write_text(json.dumps(data), encoding="utf-8")
            create_archive(source, archive)
            answer = answer_topic(archive, (), f"Looking back at “{thread['title']}”, what approach did I say I preferred?")
            self.assertEqual(answer.lines[0].kind, "Recorded preference")
            self.assertIn("single appointment window", answer.lines[0].text)
            self.assertEqual(answer.brief.entries[0].citation.message_id, existing["message"]["id"])
            followup = answer_topic(archive, (), "What approach did I say I preferred there?",
                                    previous=answer.topic, previous_title=answer.named_title)
            self.assertEqual(followup.lines[0].kind, "Recorded preference")
            self.assertIn("single appointment window", followup.lines[0].text)

    def test_native_answer_exports_its_own_footer_citations(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            try:
                app = App(config_path=root / "settings.json", autoload=False)
            except tk.TclError:
                self.skipTest("Native Tk display unavailable")
            app.withdraw()

            def wait(condition):
                deadline = time.monotonic()+12
                while not condition():
                    app.update()
                    if time.monotonic() > deadline:
                        self.fail("Native Reader timed out.")
                    time.sleep(.01)

            try:
                app.show_demo()
                wait(lambda: app.brief is not None and not app.busy)
                app.query.set("What did we decide about admission for Harbor Lantern, and how many people came?")
                app.ask.invoke()
                wait(lambda: app.tabs.select() == str(app.answer_tab) and not app.busy)
                app.update()
                self.assertEqual(app.save_brief.cget("text"), "Export answer…")
                answer_file = root / "answer.md"
                with patch("continuity_diary.desktop.filedialog.asksaveasfilename", return_value=str(answer_file)):
                    app.save_brief.invoke()
                exported = answer_file.read_text(encoding="utf-8")
                self.assertIn("# Continuity answer", exported)
                self.assertIn("Attendance unknown", exported)
                self.assertIn("## Source references", exported)
                self.assertNotIn("Relevant historical excerpts", exported)
                app.tabs.select(app.brief_tab)
                app.update()
                brief_file = root / "brief.md"
                with patch("continuity_diary.desktop.filedialog.asksaveasfilename", return_value=str(brief_file)):
                    app.save_brief.invoke()
                self.assertTrue(brief_file.read_text(encoding="utf-8").startswith("# Continuity brief"))
            finally:
                app.destroy()
