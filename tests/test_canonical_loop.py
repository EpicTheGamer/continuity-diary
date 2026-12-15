import tempfile
import unittest
from pathlib import Path

from continuity_diary.assistant_portability import export_thread, import_threads
from continuity_diary.assistant_store import AssistantStore
from continuity_diary.brief import CLOSED, CURRENT, SUPERSEDED, TASKS, build_brief
from continuity_diary.personal_assistant import PersonalAssistant


class CanonicalLoopTests(unittest.TestCase):
    def test_recovers_indirect_reference_and_updates_reader_after_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "continuity.sqlite3"
            workspace = PersonalAssistant(path, None)
            workspace.dispatch("We decided the Cedar Observatory access route will use the north gate.")
            workspace.dispatch("I need to submit the Cedar Observatory permit by 2027-01-15.")
            self.assertEqual(next(e for e in workspace.store.events() if e["state"] == "open")["deadline"],
                             "2027-01-15")
            first = workspace.dispatch("Where did we leave that Observatory access route?")
            self.assertIn("north gate", first["answer"])
            self.assertEqual(first["details"]["metrics"]["inference_calls"], 0)
            workspace.dispatch("Actually, the Cedar Observatory access route will use the east gate instead.",
                               first["thread"])
            workspace.dispatch("I submitted the Cedar Observatory permit.", first["thread"])
            workspace.close()

            workspace = PersonalAssistant(path, None)
            second = workspace.dispatch("Where did we leave that Observatory access route?")
            self.assertNotEqual(first["thread"], second["thread"])
            self.assertIn("east gate", second["answer"])
            self.assertFalse(any(e["state"] == "open" for e in workspace.store.events()))
            reader = AssistantStore.read_existing(path)
            brief = build_brief(None, (), "Cedar Observatory", continuity=lambda: reader)
            self.assertFalse(any(item.section == TASKS for item in brief.entries))
            for section, phrase in ((CURRENT, "east gate"), (SUPERSEDED, "north gate"),
                                    (CLOSED, "submitted the Cedar Observatory permit")):
                selected = next(item for item in brief.entries if item.section == section and phrase in item.text)
                self.assertIsNotNone(reader.get_turn(selected.citation.message_id))
            self.assertTrue(next(item for item in brief.entries if item.section == SUPERSEDED).related_citation)

    def test_ambiguous_completion_and_missing_evidence_remain_explicit(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = PersonalAssistant(Path(temporary) / "continuity.sqlite3", None)
            app.dispatch("I need to submit the Apollo lab permit by 2027-01-15.")
            app.dispatch("I need to submit the Artemis lab permit by 2027-01-16.")
            completion = app.dispatch("I submitted the lab permit.")
            self.assertEqual(completion["events"][0]["state"], "review")
            self.assertEqual(sum(e["state"] == "open" for e in app.store.events()), 2)
            vague = app.dispatch("Can you try that again?")
            self.assertEqual(vague["details"]["outcome"], "missing antecedent")
            self.assertFalse(vague["evidence"])
            absent = app.dispatch("What did we decide about my Zephyr tailoring deposit?")
            self.assertEqual(absent["details"]["outcome"], "no matching records")
            self.assertFalse(absent["evidence"])

    def test_portable_exchange_merges_once_and_preserves_original_turn_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            origin = PersonalAssistant(root / "origin.sqlite3", None)
            other = PersonalAssistant(root / "other.sqlite3", None)
            message = "We decided the choir will rehearse in the gallery.\nI need to email the choir schedule."
            result = origin.dispatch(message)
            transfer = root / "thread.json"
            export_thread(origin.store, result["thread"], transfer)
            self.assertEqual(import_threads(other.store, transfer), 1)
            self.assertEqual(import_threads(other.store, transfer), 0)
            self.assertEqual(other.store.get_turn(result["turn"])["text"], message)
            self.assertEqual({item["kind"] for item in other.store.events()}, {"commitment", "decision"})

    def test_extracts_explicit_appointment_and_followup_without_promoting_exploration(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = PersonalAssistant(Path(temporary) / "continuity.sqlite3", None)
            appointment = app.dispatch("I have a records review appointment on 2027-01-15.")
            self.assertEqual(appointment["events"][0]["deadline"], "2027-01-15")
            followup = app.dispatch("I’ll follow up with the museum registrar tomorrow.")
            self.assertEqual(followup["events"][0]["kind"], "commitment")
            speculative = app.dispatch("I’ll probably call the gallery if I have time.")
            self.assertFalse(speculative["events"])
            self.assertIn("probably", app.store.get_turn(speculative["turn"])["text"])
