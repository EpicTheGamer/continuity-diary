import gc
import json
import tempfile
import time
import unittest
from pathlib import Path

from continuity_diary.brain_dump import TABS
from continuity_diary.brain_sources import open_brain_file
from continuity_diary.contextual_retrieval import plan_question
from continuity_diary.importer import import_export
from continuity_diary.personal_assistant import PersonalAssistant


class InspectableModel:
    def __init__(self):
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append(messages)
        if kwargs.get("schema"):
            # A planner must not displace the explicit search terms with this unrelated result.
            return '{"thread":0,"terms":"garden hose"}'
        return "Response fixture [S1]."

    def close(self):
        pass


class ContextualRetrievalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "continuity_diary.sqlite3"
        self.model = InspectableModel()
        self.app = PersonalAssistant(self.root / "profile" / "assistant.sqlite3", self.model)
        tabs = {name: [["Title", "Summary"], ["Placeholder", "Content"]]
                for name in TABS}
        tabs["CURRENT"] = [
            ["ID", "Area", "Open loop / priority", "Status", "Next action", "Deadline / review trigger"],
            ["C-1", "Housing", "Apartment move", "Active", "Sign Cedar lease", "2027-01-30"],
            ["C-2", "Ensemble", "Choir rehearsal", "Active", "Reserve Alto Hall", "2027-01-31"],
            ["C-3", "Administration", "Passport renewal", "Active", "Submit the photo", "2027-02-03"],
            ["C-4", "Other", "Garden hose", "Completed", "Pay old invoice", "2027-01-20"],
        ]
        tabs["LEDGER"] = [
            ["Entry ID", "Timestamp", "Topic", "Summary", "Detailed context / evidence"],
            ["L-1", "2026-01-01", "Apartment move", "Discussed the Elm lease", "An older apartment possibility"],
            ["L-2", "2026-01-02", "Choir rehearsal", "Compared venues", "North Church was full"],
        ]
        self.book = self.root / "snapshot.json"
        self.book.write_text(json.dumps({"tabs": tabs}), encoding="utf-8")
        self.brain = (open_brain_file(self.book),)
        conversations = []
        for i, (title, content) in enumerate([
            ("Unrelated phrase", "An apartment situation we were supposed to discuss on a TV program."),
            ("Apartment move", "The Cedar apartment replaced Elm after the inspection."),
            ("Choir rehearsal", "We discussed booking an accessible choir rehearsal room."),
            ("Garden hose", "The garden hose purchase was paid in full."),
        ]):
            message = f"m-{i}"
            conversations.append({
                "id": f"chat-{i}", "title": title, "current_node": message,
                "mapping": {message: {"id": message, "parent": None, "message": {
                    "id": message, "author": {"role": "user"}, "create_time": 1760000000,
                    "content": {"content_type": "text", "parts": [content]},
                }}},
            })
        raw = self.root / "conversations-001.json"
        raw.write_text(json.dumps(conversations), encoding="utf-8")
        import_export(raw, self.db)

    def send(self, question, **kwargs):
        sources = {"archive": self.db, "brain": self.brain, **kwargs}
        return self.app.dispatch(question, **sources)

    def test_multi_part_keeps_topic_actions_history_and_other_obligations(self):
        question = ("What do you know about my apartment situation, what I'm supposed to be doing next, "
                    "and what other obligations I need to balance around that?")
        result = self.send(question)
        evidence = result["evidence"]
        self.assertTrue(any("Sign Cedar lease" in row["text"] and row["kind"] == "Brain Dump CURRENT"
                            for row in evidence))
        self.assertTrue(any(row["kind"] == "Brain Dump LEDGER" and "Elm lease" in row["text"] for row in evidence))
        self.assertTrue(any(row["kind"] == "archived conversation excerpt" and "apartment" in row["text"]
                            for row in evidence))
        other = [row for row in evidence if row["facet"] == "other obligations"]
        self.assertTrue(any("Submit the photo" in row["text"] for row in other))
        self.assertFalse(any("old invoice" in row["text"] or "Sign Cedar" in row["text"] for row in other))
        self.assertIn("other obligations:", self.model.calls[-1][0]["content"])

    def test_indirect_and_multipart_queries_cover_each_topic(self):
        result = self.send("Where did we land on the place I'm going to live and what about the choir rehearsal?")
        rows = [row for row in result["evidence"] if row["kind"] == "Brain Dump CURRENT"]
        self.assertTrue(any("Apartment move" in row["title"] for row in rows))
        self.assertTrue(any("Choir rehearsal" in row["title"] for row in rows))
        self.assertEqual(len({row["facet"] for row in rows}), 2)

    def test_model_expansion_cannot_replace_direct_topic(self):
        from continuity_diary.continuity_memory import apply_events
        self.app.store.record_user(None, "The ferry tickets are ready.", apply_events)
        result = self.send("What did we talk about earlier for the choir?")
        self.assertIn("Plan private search", self.model.calls[0][0]["content"])
        self.assertTrue(any("Reserve Alto Hall" in row["text"] for row in result["evidence"]))

    def test_true_no_match_and_failed_source_have_distinct_coverage(self):
        question = "What do you know about my quartzzorni glipfeln?"
        absent = self.send(question)
        self.assertFalse(absent["evidence"])
        self.assertIn("sources I searched", absent["answer"])
        self.assertFalse(absent["notices"])
        partial = self.send(question, archive=self.root / "missing.sqlite3")
        self.assertFalse(partial["evidence"])
        self.assertIn("partial lookup", partial["answer"])
        self.assertTrue(any("Archive search failed" in note for note in partial["notices"]))
        retry = self.app.dispatch(question, absent["thread"], archive=self.root / "missing.sqlite3", brain=self.brain)
        self.assertIn("partial lookup", retry["answer"])
        self.assertFalse(retry["evidence"])
        available = self.send("What should I do next for apartment?", archive=self.root / "missing.sqlite3")
        self.assertTrue(any("Sign Cedar lease" in row["text"] for row in available["evidence"]))
        self.assertTrue(available["notices"])
        self.assertIn("Incomplete source coverage", self.model.calls[-1][0]["content"])

    def test_same_thread_followup_inherits_current_topic(self):
        first = self.send("What is the apartment move plan?")
        result = self.app.dispatch("What am I supposed to do next about that?", first["thread"],
                                   archive=self.db, brain=self.brain)
        self.assertTrue(any("Sign Cedar lease" in row["text"] for row in result["evidence"]))
        self.assertEqual(plan_question("What am I supposed to do next about that?",
                                       "What is the apartment move plan?").topics[0].words[0], "apartment")

    def test_reasking_a_failed_question_uses_fresh_evidence(self):
        from continuity_diary.continuity_memory import apply_events

        question = "What do you know about my apartment?"
        thread, turn, _ = self.app.store.record_user(None, question, apply_events)
        self.app.store.save_reply(turn, "I don't have relevant information.", ())
        result = self.app.dispatch(question, thread=thread, archive=self.db, brain=self.brain)
        self.assertTrue(any("Sign Cedar lease" in row["text"] for row in result["evidence"]))
        prompt = self.model.calls[-1]
        self.assertFalse(any("I don't have relevant information" in row["content"] for row in prompt))
        self.assertEqual(sum(row["content"] == question for row in prompt), 1)

    def test_general_advice_remains_available_without_personal_records(self):
        result = self.app.dispatch("How can I organize my tasks better?")
        self.assertEqual(result["answer"], "Response fixture [unverified citation].")
        self.assertFalse(result["evidence"])

    def test_desktop_sends_first_question_after_primary_sources_load(self):
        try:
            from tkinter import TclError
            from continuity_diary.assistant_desktop import AssistantWindow
            from continuity_diary.desktop import App
        except ImportError:
            self.skipTest("Tk unavailable")
        settings = self.root / "reader-settings.json"
        settings.write_text(json.dumps({"archive": str(self.db), "brain_files": [str(self.book)]}))
        try:
            reader = App(config_path=settings)
        except TclError as exc:
            self.skipTest(f"Tk unavailable: {str(exc).splitlines()[0]}")
        reader.withdraw()
        ui = AssistantWindow(reader, self.app.store.path.parent, service=self.app)
        ui.withdraw()
        self.addCleanup(gc.collect)
        try:
            ui.input.insert("1.0", "What should I do next about the apartment?")
            ui.send_button.invoke()
            deadline = time.monotonic() + 10
            while ui.busy and time.monotonic() < deadline:
                reader.update()
                time.sleep(.015)
            self.assertFalse(ui.busy)
            self.assertIsNotNone(ui.current)
            answer = self.app.store.transcript(ui.current)[-1]
            self.assertTrue(any("Sign Cedar lease" in row["text"] for row in json.loads(answer["evidence"])))
        finally:
            ui.close()
