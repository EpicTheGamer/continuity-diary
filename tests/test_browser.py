import json
import tempfile
import unittest
from pathlib import Path

from continuity_diary.browser import (
    ConversationHit,
    clean_display_text,
    conversation_info,
    display_turns,
    file_source_notes,
    get_transcript,
    page_hits,
    recent_conversations,
    search_conversations,
    search_conversations_page,
    search_snippet_for_display,
    sort_hits,
    source_note_text,
    strip_citation_markers,
)
from continuity_diary.importer import import_export


class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        citation = "\ue200filecite\ue202turn0file0\ue202L5-L13\ue201"
        payload = [{
            "id": "c1",
            "conversation_id": "c1",
            "title": "Guild Podcast Plan",
            "create_time": 10.0,
            "update_time": 20.0,
            "current_node": "a2",
            "mapping": {
                "root": {"id": "root", "message": None, "parent": None},
                "u1": {"id": "u1", "parent": "root", "message": {
                    "id": "u1", "author": {"role": "user", "name": None},
                    "create_time": 11.0, "content": {"content_type": "text", "parts": ["The podcast needs a format"]}}},
                "a1": {"id": "a1", "parent": "u1", "message": {
                    "id": "a1", "author": {"role": "assistant", "name": None},
                    "create_time": 12.0,
                    "content": {"content_type": "text", "parts": [f"Use interviews and acoustic sessions. {citation}"]},
                    "metadata": {"content_references": [{
                        "type": "file", "source": "my_files", "name": "handoff.pdf",
                        "id": "file_1", "library_file_id": "lib_1",
                        "page_range_start": 1, "page_range_end": 1,
                        "input_pointer": {"line_range_start": 5, "line_range_end": 13},
                        "snippet": "source snippet"
                    }]}
                }},
                "a_alt": {"id": "a_alt", "parent": "u1", "message": {
                    "id": "a_alt", "author": {"role": "assistant", "name": None},
                    "create_time": 12.5, "content": {"content_type": "text", "parts": ["Alternate answer about livestreaming"]}}},
                "u2": {"id": "u2", "parent": "a1", "message": {
                    "id": "u2", "author": {"role": "user", "name": None},
                    "create_time": 13.0, "content": {"content_type": "text", "parts": ["Keep the acoustic idea"]}}},
                "a2": {"id": "a2", "parent": "u2", "message": {
                    "id": "a2", "author": {"role": "assistant", "name": None},
                    "create_time": 14.0, "content": {"content_type": "text", "parts": ["That becomes the current plan"]}}},
            }
        }]
        export = self.root / "conversations-000.json"
        export.write_text(json.dumps(payload), encoding="utf-8")
        self.db = self.root / "archive.sqlite3"
        import_export(self.root, self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_recent(self):
        rows = recent_conversations(self.db)
        self.assertEqual(rows[0].title, "Guild Podcast Plan")
        self.assertEqual(rows[0].off_branch_messages, 1)

    def test_search_dedupes_conversation(self):
        rows = search_conversations(self.db, "acoustic")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].conversation_id, "c1")

    def test_search_alternate_branch_toggle(self):
        self.assertEqual(search_conversations(self.db, "livestreaming", active_only=True), [])
        rows = search_conversations(self.db, "livestreaming", active_only=False)
        self.assertEqual(len(rows), 1)

    def test_transcript_visible_branch(self):
        rows = get_transcript(self.db, "c1")
        self.assertEqual([r["message_id"] for r in rows], ["u1", "a1", "u2", "a2"])

    def test_info_counts(self):
        info = conversation_info(self.db, "c1")
        self.assertEqual(info["active_count"], 4)
        self.assertEqual(info["off_branch_count"], 1)

    def test_raw_citation_marker_can_be_hidden_without_changing_source(self):
        rows = get_transcript(self.db, "c1")
        raw = rows[1]["text"]
        self.assertIn("filecite", raw)
        cleaned = strip_citation_markers(raw)
        self.assertEqual(cleaned, "Use interviews and acoustic sessions.")
        self.assertIn("filecite", rows[1]["text"])

    def test_file_provenance_survives_import(self):
        rows = get_transcript(self.db, "c1")
        sources = rows[1]["file_sources"]
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["name"], "handoff.pdf")
        self.assertEqual(sources[0]["line_start"], 5)
        self.assertEqual(source_note_text(sources[0]), "handoff.pdf — page 1 — lines 5-13")

    def test_file_source_notes_handles_bad_metadata(self):
        self.assertEqual(file_source_notes(None), [])
        self.assertEqual(file_source_notes("not json"), [])

    def test_sort_hits_title(self):
        rows = recent_conversations(self.db)
        # Create a second hit without touching the database to test visible-column sorting.
        second = type(rows[0])("c2", "Alpha", 1.0, 1.0, None, "zzz", 4)
        ordered = sort_hits([rows[0], second], "title")
        self.assertEqual([x.title for x in ordered], ["Alpha", "Guild Podcast Plan"])

    def test_sort_hits_branch_desc(self):
        rows = recent_conversations(self.db)
        second = type(rows[0])("c2", "Alpha", 1.0, 1.0, None, "zzz", 4)
        ordered = sort_hits([rows[0], second], "branch", reverse=True)
        self.assertEqual([x.off_branch_messages for x in ordered], [4, 1])

    def test_search_snippet_hides_citations_by_default(self):
        marker = "\ue200filecite\ue202turn0file0\ue202L5-L13\ue201"
        hit = ConversationHit("c", "T", 1.0, 1.0, "assistant", f"A result {marker} [Xbox]", 0)
        self.assertEqual(search_snippet_for_display(hit), "A result [Xbox]")
        self.assertIn("filecite", search_snippet_for_display(hit, show_raw_markers=True))

    def test_clean_display_text_preserves_entity_label_but_hides_ui_control(self):
        entity = '\ue200entity\ue202["turn1product0","Xbox Series X"]\ue201'
        explore = '\ue200explore_more\ue202{"selections":[]}\ue201'
        cleaned = clean_display_text(f"Compare {entity}.\n{explore}")
        self.assertEqual(cleaned, "Compare Xbox Series X.")

    def test_display_turns_groups_activity_with_answer(self):
        rows = [
            {
                "message_id": "t1", "role": "assistant", "create_time": 1.0,
                "content_type": "thoughts", "text": "ignored",
                "content_json": json.dumps({"content_type": "thoughts", "thoughts": [
                    {"summary": "Searching sources", "finished": False},
                    {"summary": "Searched 9 websites", "finished": True},
                ]}), "file_sources": [],
            },
            {
                "message_id": "r1", "role": "assistant", "create_time": 2.0,
                "content_type": "reasoning_recap", "text": "Worked for 13s",
                "content_json": json.dumps({"content_type": "reasoning_recap", "content": "Worked for 13s"}),
                "file_sources": [],
            },
            {
                "message_id": "a1", "role": "assistant", "create_time": 3.0,
                "content_type": "text", "text": "Final answer", "content_json": "{}", "file_sources": [],
            },
        ]
        turns = display_turns(rows)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["text"], "Final answer")
        self.assertEqual(turns[0]["activity"], ["Searched 9 websites", "Worked for 13s"])

    def test_display_turns_can_show_export_internals_separately(self):
        rows = [{
            "message_id": "r1", "role": "assistant", "create_time": 2.0,
            "content_type": "reasoning_recap", "text": "Worked for 13s",
            "content_json": json.dumps({"content_type": "reasoning_recap", "content": "Worked for 13s"}),
            "file_sources": [],
        }]
        turns = display_turns(rows, include_export_internals=True)
        self.assertEqual(turns[0]["kind"], "internal")
        self.assertEqual(turns[0]["text"], "Worked for 13s")

    def test_page_hits_advances_without_losing_full_result_set(self):
        hits = [ConversationHit(str(i), str(i), float(i), float(i), None, "", 0) for i in range(250)]
        first, loaded = page_hits(hits, 0, 100)
        second, loaded2 = page_hits(hits, loaded, 100)
        third, loaded3 = page_hits(hits, loaded2, 100)
        self.assertEqual((len(first), len(second), len(third)), (100, 100, 50))
        self.assertEqual(loaded3, 250)

    def test_database_paging_and_full_set_sorting(self):
        # Add enough tiny conversations to require multiple pages.
        payload = []
        for i in range(12):
            payload.append({
                "id": f"p{i}", "conversation_id": f"p{i}",
                "title": f"Paged {i:02d}",
                "create_time": float(100 + i), "update_time": float(100 + i),
                "current_node": f"a{i}",
                "mapping": {
                    f"r{i}": {"id": f"r{i}", "message": None, "parent": None},
                    f"u{i}": {"id": f"u{i}", "parent": f"r{i}", "message": {
                        "id": f"u{i}", "author": {"role": "user", "name": None},
                        "create_time": float(100 + i),
                        "content": {"content_type": "text", "parts": ["common paging term"]}}},
                    f"a{i}": {"id": f"a{i}", "parent": f"u{i}", "message": {
                        "id": f"a{i}", "author": {"role": "assistant", "name": None},
                        "create_time": float(100 + i) + 0.1,
                        "content": {"content_type": "text", "parts": ["common paging response"]}}},
                },
            })
        (self.root / "conversations-001.json").write_text(json.dumps(payload), encoding="utf-8")
        import_export(self.root, self.db)

        page1, total = search_conversations_page(self.db, "common paging", offset=0, limit=5)
        page2, total2 = search_conversations_page(self.db, "common paging", offset=5, limit=5)
        self.assertEqual(total, 12)
        self.assertEqual(total2, 12)
        self.assertEqual(len(page1), 5)
        self.assertEqual(len(page2), 5)
        self.assertTrue(set(x.conversation_id for x in page1).isdisjoint(x.conversation_id for x in page2))

        oldest, _ = search_conversations_page(
            self.db, "common paging", offset=0, limit=3, sort_column="date", reverse=False
        )
        newest, _ = search_conversations_page(
            self.db, "common paging", offset=0, limit=3, sort_column="date", reverse=True
        )
        self.assertEqual([x.title for x in oldest], ["Paged 00", "Paged 01", "Paged 02"])
        self.assertEqual([x.title for x in newest], ["Paged 11", "Paged 10", "Paged 09"])


if __name__ == "__main__":
    unittest.main()
