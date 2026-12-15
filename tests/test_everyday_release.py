import json
import tempfile
import threading
import time
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from continuity_diary.assistant_portability import export_diagnostics
from continuity_diary.brain_dump import TABS
from continuity_diary.brain_sources import open_brain_file
from continuity_diary.local_inference import GenerationCancelled, GenerationControl, Loopback
from continuity_diary.markdown_view import runs
from continuity_diary.personal_assistant import PersonalAssistant
from continuity_diary.turn_routing import answer_established, resolve_turn


class StreamFixture:
    model = "fixture"
    last_metrics = {"done_reason": "stop"}

    def __init__(self):
        self.prompts = []

    def stream(self, messages, *, on_chunk, control, **settings):
        self.prompts.append(messages)
        on_chunk("A **")
        control.check()
        on_chunk("useful** reply.")
        return "A **useful** reply."

    def complete(self, messages, **settings):
        self.prompts.append(messages)
        return '{"thread":0,"terms":""}'

    def close(self):
        pass


class EverydayReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.model = StreamFixture()
        self.service = PersonalAssistant(self.root / "private" / "store.sqlite3", self.model)

    def sources(self, extra=(), name="snapshot.json"):
        tabs = {tab: [["Title", "Summary"], ["Unrelated", "Unrelated fixture"]] for tab in TABS}
        tabs["CURRENT"] = [
            ["ID", "Area", "Open loop / priority", "Status", "Next action", "Deadline / review trigger"],
            ["C1", "Housing", "Apartment move", "Active", "Sign the cedar lease", "2026-12-31"],
            ["C2", "Admin", "Passport renewal", "Active", "Submit the portrait photo", "2026-12-30"],
        ]
        tabs["LEDGER"] = [
            ["Entry ID", "Timestamp", "Topic", "Summary", "Detailed context / evidence"],
            ["L1", "2026-11-15", "Aurora Cup", "Group-stage result", "The Owls won an Aurora Cup group-stage game in 2026."],
            ["L2", "2026-11-15", "Guitar festival", "Unrelated", "In 2026, the amps went down."],
            ["L3", "2026-11-15", "Apartment move", "Earlier room", "The old option was the Birch unit."],
            *extra,
        ]
        path = self.root / name
        path.write_text(json.dumps({"tabs": tabs}), encoding="utf-8")
        return path

    def test_general_conversation_skips_source_access(self):
        with patch.object(self.service, "_recall", side_effect=AssertionError("Unexpected retrieval")):
            hi = self.service.dispatch("Hello.", archive=Path("inaccessible.sqlite3"))
            answer = self.service.dispatch("Explain how a sundial works.", hi["thread"],
                                           archive=Path("inaccessible.sqlite3"))
        self.assertEqual(hi["details"]["route"], "chat")
        self.assertEqual(answer["details"]["route"], "general")
        self.assertFalse(answer["evidence"])
        self.assertEqual(answer["details"]["metrics"]["retrieval_ms"], 0)
        self.assertEqual(answer["details"]["metrics"]["inference_calls"], 1)

    def test_retry_resolves_effective_question_and_keeps_context(self):
        book = open_brain_file(self.sources())
        initial = self.service.dispatch("What should I do next about my apartment?", brain=(book,))
        retry = self.service.dispatch("Can you try this again?", initial["thread"], brain=(book,))
        self.assertEqual(retry["details"]["effective_question"], "What should I do next about my apartment?")
        self.assertEqual(retry["details"]["reference_turn"], initial["turn"])
        self.assertTrue(any("cedar lease" in item["text"] for item in retry["evidence"]))
        self.assertFalse(any("Passport" in item["title"] for item in retry["evidence"]))
        follow = self.service.dispatch("When is it due?", retry["thread"], brain=(book,))
        self.assertTrue(any("2026-12-31" in item["text"] for item in follow["evidence"]))
        self.assertEqual(follow["details"]["reference_turn"], initial["turn"])

    def test_group_stage_final_scores_and_wrong_editions_are_not_final_proof(self):
        request = "Who won the 2026 Aurora Cup? How did it go down?"
        book = open_brain_file(self.sources(extra=[
            ["L4", "2026-11-15", "Aurora Cup", "Final score", "In 2026, the Owls won the game with a final score of 4–2."],
            ["L5", "2025-11-15", "Aurora Cup", "Older final", "The Otters won the Aurora Cup championship in 2025."],
        ]))
        route = resolve_turn(request, now=date(2026, 12, 13))
        self.assertEqual(route.anchors, ("aurora", "cup"))
        for text in ("The Owls won a group-stage game in the 2026 Aurora Cup.",
                     "The 2026 Aurora Cup game had a final score of 4–2 and the Owls won.",
                     "The Owls won the 2025 Aurora Cup championship.",
                     "The Owls could win the 2026 Aurora Cup championship."):
            self.assertFalse(answer_established(route, "Aurora Cup", text))
        result = self.service.dispatch(request, brain=(book,))
        self.assertEqual(result["details"]["outcome"], "insufficient factual evidence")
        self.assertNotIn("Guitar", result["answer"])
        self.assertLessEqual(len(result["evidence"]), 1)
        self.assertEqual(self.model.prompts, [])

    def test_verified_outcome_can_be_quoted_with_exact_source(self):
        book = open_brain_file(self.sources(extra=[
            ["L4", "2026-12-01", "Aurora Cup", "2026 title match",
             "The Terns won the 2026 Aurora Cup championship, defeating the Foxes 4–1."],
        ]))
        result = self.service.dispatch("Who won the 2026 Aurora Cup?", brain=(book,))
        self.assertEqual(result["details"]["outcome"], "documented outcome")
        self.assertIn("Terns", result["answer"])
        self.assertTrue(result["evidence"][0]["establishes_answer"])
        self.assertFalse(result["evidence"][0]["supplied_to_model"])

    def test_same_result_establishes_requested_stage_only(self):
        book = open_brain_file(self.sources())
        result = self.service.dispatch("Who won the 2026 Aurora Cup group-stage game?", brain=(book,))
        self.assertEqual(result["details"]["outcome"], "documented outcome")
        self.assertIn("Owls", result["answer"])

    def test_stream_and_local_diagnostics_keep_exact_evidence(self):
        book = open_brain_file(self.sources())
        chunks = []
        result = self.service.dispatch("What should I do next about my apartment?", brain=(book,),
                                       on_chunk=chunks.append)
        self.assertEqual(len(chunks), 2)
        self.assertIsNotNone(result["details"]["metrics"]["first_token_ms"])
        target = self.root / "answer.json"
        export_diagnostics(self.service.store, result["thread"], target, {"window_ready_ms": 40})
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(data["evidence"], result["evidence"])
        self.assertTrue(data["question"].endswith("apartment?"))
        self.assertIn("retrieval_ms", data["details"]["metrics"])
        self.assertIn("cedar lease", data["evidence"][0]["text"])
        with self.assertRaises(FileExistsError):
            export_diagnostics(self.service.store, result["thread"], target)

    def test_cancellation_keeps_the_user_turn_and_its_event(self):
        control = GenerationControl()
        reply = self.service.dispatch("I decided to use green labels.", control=control,
                                      on_chunk=lambda _: control.cancel())
        self.assertTrue(reply["cancelled"])
        self.assertEqual(self.service.store.pending_reply(reply["thread"]), reply["turn"])
        self.assertEqual(len(self.service.store.events()), 1)
        done = self.service.retry(reply["turn"])
        self.assertTrue(done["answer"])
        self.assertFalse(self.service.store.pending_reply(reply["thread"]))
        self.assertEqual(len(self.service.store.events()), 1)

    def test_cache_uses_source_hash_and_recovers_from_invalid_cache(self):
        path = self.sources()
        cache = self.root / "cache"
        first = open_brain_file(path, cache)
        with patch("continuity_diary.brain_sources.load_snapshot", side_effect=AssertionError("reparsed")):
            warmed = open_brain_file(path, cache)
        self.assertEqual(first.rows, warmed.rows)
        changed = path.read_text().replace("cedar", "maple")
        path.write_text(changed)
        self.assertNotEqual(first.sha256, open_brain_file(path, cache).sha256)
        next(cache.glob("*.bdi.gz")).write_bytes(b"not gzip")
        self.assertTrue(any("maple" in row.indexed for row in open_brain_file(path, cache).rows))

    def test_markdown_headings_bold_lists_and_code(self):
        parsed = list(runs("# Heading\n\n- **Bold** and \x60a()\x60\n\n\x60\x60\x60py\nprint(1)\n\x60\x60\x60\n"))
        self.assertIn(("Heading\n", ("md-h1",)), parsed)
        self.assertIn(("Bold", ("md-bold",)), parsed)
        self.assertIn(("• ", ("md-list",)), parsed)
        self.assertIn(("a()", ("md-code",)), parsed)
        self.assertIn(("print(1)\n", ("md-codeblock",)), parsed)

    def test_cancel_interrupts_a_blocking_loopback_response(self):
        received, release = threading.Event(), threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"message":{"content":"hello"}}\n')
                self.wfile.flush()
                release.wait(4)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            background = threading.Thread(target=server.serve_forever, daemon=True)
            background.start()
            control = GenerationControl()
            state = []

            def wait_stream():
                try:
                    for _ in Loopback(f"http://127.0.0.1:{server.server_port}").events("/chat", {}, control):
                        received.set()
                except GenerationCancelled:
                    state.append("cancelled")

            stream = threading.Thread(target=wait_stream, daemon=True)
            stream.start()
            try:
                self.assertTrue(received.wait(2))
                control.cancel()
                stream.join(1.5)
                self.assertEqual(state, ["cancelled"])
            finally:
                release.set()
                server.shutdown()
                background.join()
