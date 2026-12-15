"""Native answer path and conservative factual boundaries."""
import json
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path

from continuity_diary.desktop import App
from continuity_diary.importer import create_archive
from continuity_diary.topic_answer import answer_topic, render_answer


DEMO = Path(__file__).resolve().parents[1] / "continuity_diary" / "static" / "demo-conversations.json"


class TopicAnswerTests(unittest.TestCase):
    def test_native_question_followup_citation_and_local_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            try:
                app = App(config_path=root / "settings.json", autoload=False)
            except tk.TclError as exc:
                self.skipTest(f"Tk display unavailable: {exc}")
            app.withdraw()

            def wait(condition):
                deadline = time.monotonic() + 12
                while not condition():
                    app.update()
                    if time.monotonic() >= deadline:
                        self.fail("Native archive answer did not complete.")
                    time.sleep(.01)

            try:
                app.show_demo()
                wait(lambda: app.brief is not None and not app.busy)
                app.query.set("What did we decide about admission for Harbor Lantern, and how many people came?")
                app.ask.invoke()
                wait(lambda: app.tabs.select() == str(app.answer_tab) and not app.busy)
                self.assertIn("free and walk-in", app.answer_reader.get("1.0", "end"))
                self.assertIn("48 seats, but no confirmed turnout", app.answer_reader.get("1.0", "end"))
                self.assertTrue(any(tag.startswith("answer-ref") for tag in app.answer_reader.tag_names()))
                self.assertFalse(app.evidence_drawn)
                app.query.set("And how many people came?")
                app.ask.invoke()
                wait(lambda: not app.busy)
                self.assertEqual(app.answer_subject, "harbor lantern")
                self.assertIn("Attendance unknown", app.answer_reader.get("1.0", "end"))
                evidence = next((i, entry) for i, entry in enumerate(app.brief.entries, 1)
                                if entry.citation.conversation_id == "fictional-harbor-tickets")
                app._show_evidence(f"evidence-{evidence[0]}")
                self.assertTrue(app.evidence_drawn)
                app.open_brief_source(evidence[1])
                wait(lambda: not app.busy)
                self.assertIn("free and walk-in", app.original_reader.get("1.0", "end"))
                diagnostics = (root / "reader-diagnostics.jsonl").read_text()
                self.assertIn('"operation":"answer"', diagnostics)
                self.assertIn('"reconcile_ms"', diagnostics)
                self.assertNotIn("Harbor Lantern", diagnostics)
            finally:
                app.destroy()

    def test_conditional_turnout_and_assistant_prediction_never_become_facts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = json.loads(DEMO.read_bytes())
            record = next(item for item in payload if item["conversation_id"] == "fictional-harbor-tickets")
            user = record["mapping"]["fictional-harbor-tickets-1"]["message"]
            user["content"]["parts"].append("If 60 people attended, the venue would be crowded.")
            assistant = record["mapping"]["fictional-harbor-tickets-2"]["message"]
            assistant["content"]["parts"].append("82 people attended Harbor Lantern.")
            source = root / "conversations.json"
            source.write_text(json.dumps(payload), encoding="utf-8")
            archive = root / "check.sqlite3"
            create_archive(source, archive)
            result = answer_topic(archive, (), "How many people came to Harbor Lantern?")
            text = render_answer(result, markdown=False)
            self.assertIn("48 seats", text)
            self.assertIn("unknown", text)
            self.assertNotIn("60", text)
            self.assertNotIn("82", text)
            unknown_topic = answer_topic(archive, (), "How many people came to Umber Star?", previous="harbor lantern")
            self.assertNotIn("48", render_answer(unknown_topic, markdown=False))
            self.assertFalse(unknown_topic.brief.entries)

    def test_answer_after_source_loss_is_not_claimed_as_missing_evidence(self):
        response = answer_topic(Path("unavailable.sqlite3"), (), "What did we decide about Harbor Lantern?")
        self.assertEqual(response.lines[0].kind, "Source unavailable")
