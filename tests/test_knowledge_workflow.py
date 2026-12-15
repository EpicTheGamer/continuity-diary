import csv
import hashlib
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from continuity_diary.brain_dump import TABS, vendor_path
from continuity_diary.brain_sources import HISTORY, LEGACY, auto_brain_files, open_brain_file
from continuity_diary.brief import (
    ARCHIVE_HISTORY, CLOSED, CURRENT, LEDGER, QUESTIONS, REVIEW, SUPERSEDED, TASKS,
    build_brief, export_brief, render_brief,
)
from continuity_diary.importer import import_export
from continuity_diary.retrieval import ARCHIVE, detail, search


class KnowledgeWorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "continuity_diary.sqlite3"
        export = self.root / "conversations-001.json"
        mapping = {}
        for key, parent, role, content_type, content in [
            ("u1", None, "user", "text", "Northstar rehearsal moved to Thursday.\nNext action: confirm hall access"),
            ("branch", "u1", "assistant", "text", "Offbranchsentinel for Northstar"),
            ("internal", "u1", "assistant", "thoughts", "Internalsentinel for Northstar"),
            ("a1", "internal", "assistant", "text", "Northstar suggestion.\nNext action: Invent a venue"),
        ]:
            mapping[key] = {
                "id": key,
                "parent": parent,
                "message": {"id": key, "author": {"role": role}, "create_time": 1_760_000_000,
                            "content": {"content_type": content_type, "parts": [content]}},
            }
        export.write_text(json.dumps([{"id": "chat-1", "title": "Northstar rehearsal",
                                      "current_node": "a1", "mapping": mapping}]), encoding="utf-8")
        import_export(export, self.db)
        vendor_path()
        from openpyxl import Workbook
        book = Workbook()
        book.remove(book.active)
        tabs = {
            "CURRENT": [
                ["ID", "Area", "Open loop / priority", "Status", "Next action",
                 "Context / notes", "Last updated", "Open questions", "Supersedes"],
                ["C-1", "Music", "Northstar rehearsal", "Active — confirmed", "Mira will book the hall",
                 "Decision: Use the Thursday slot.", datetime(2026, 12, 1), "Who holds the key?", "L-1"],
                ["C-2", "Music", "Northstar flyer", "Completed — Dec 1", "Print the flyer", "Printed."],
                ["C-3", "Music", "Northstar room layout", "Revised", None, "Confirmed layout."],
            ],
            "LEDGER": [
                ["Entry ID", "Timestamp", "Topic", "Type", "Summary", "Detailed context / evidence",
                 "Status / next step"],
                ["L-1", "2026-11-18", "Northstar rehearsal", "Decision", "Wednesday slot",
                 "The Wednesday slot was chosen.", "Next: Check the hall door code"],
                ["L-2", "2026-11-19", "Northstar rehearsal", "Note", "Attendance",
                 "Historical context", "Next step — ask Sam"],
            ],
            "START HERE": [["Purpose", "Notes"], ["Workflow", "Northstar record notes"]],
            LEGACY: [
                ["Archive ID", "Source paragraph", "Original text", "Text SHA-256"],
                ["A-1", "67", "Northstar café prior discussion", "ad4"],
            ],
        }
        self.book_path = self.root / "Brain Dump Test.xlsx"
        for tab in TABS:
            sheet = book.create_sheet(tab)
            for row in tabs[tab]:
                sheet.append(row)
        book.save(self.book_path)
        book.close()
        self.book = open_brain_file(self.book_path)
        self.csv_path = self.root / "brain_dump_legacy_archive.csv"
        with self.csv_path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file)
            writer.writerows([*tabs[LEGACY], [], ["A-2", "69", "Northstar café standalone evidence", "ad5"]])
        self.csv = open_brain_file(self.csv_path)
        self.brain = self.book, self.csv

    def test_search_unifies_sources_preserving_citations_and_branches(self):
        db_before = self.db.read_bytes()
        workbook_before = self.book_path.read_bytes()
        hits, counts, errors = search(self.db, self.brain, "Northstar")
        self.assertFalse(errors)
        self.assertEqual(counts[ARCHIVE], 1)
        self.assertEqual(counts["CURRENT"], 3)
        self.assertEqual(counts[LEGACY], 2)
        self.assertEqual(counts["LEDGER"], 2)
        archive_hit = next(hit for hit in hits if hit.source == ARCHIVE)
        self.assertIn(archive_hit.message_id, {"u1", "a1"})
        self.assertIn("Matching message ID", detail(archive_hit, self.db, self.brain))
        self.assertIn("Thursday", detail(archive_hit, self.db, self.brain))
        for term in ("offbranchsentinel", "internalsentinel"):
            self.assertEqual(search(self.db, self.brain, term)[1][ARCHIVE], 0)
        rows, counts, _ = search(self.db, self.brain, "northstar, cafe", source=LEGACY)
        self.assertEqual(counts[LEGACY], 2)
        standalone = next(hit for hit in rows if hit.path == self.csv.path)
        self.assertIn("!4", detail(standalone, self.db, self.brain))
        self.assertEqual(self.db.read_bytes(), db_before)
        self.assertEqual(self.book_path.read_bytes(), workbook_before)

    def test_brief_keeps_current_state_explicit_and_connects_superseded_evidence(self):
        result = build_brief(self.db, self.brain, "Northstar")
        by_section = {}
        for entry in result.entries:
            by_section.setdefault(entry.section, []).append(entry)
        self.assertTrue(any("Thursday slot" in e.text for e in by_section[CURRENT]))
        self.assertEqual([e.text for e in by_section[QUESTIONS]], ["Who holds the key?"])
        self.assertEqual([e.text for e in by_section[TASKS]], ["Mira will book the hall"])
        self.assertEqual(by_section[CLOSED][0].record_id, "C-2")
        stale = [entry for entry in by_section[SUPERSEDED] if entry.record_id == "L-1"]
        self.assertTrue(stale)
        self.assertTrue(all(entry.related_citation.location == "CURRENT!2" for entry in stale))
        self.assertTrue(any(e.citation.location == "LEDGER!3" for e in by_section[LEDGER]))
        self.assertTrue(any(e.text == "ask Sam" for e in by_section[REVIEW]))
        self.assertTrue(any(e.text == "confirm hall access" for e in by_section[REVIEW]))
        self.assertTrue(any(e.citation.conversation_id == "chat-1" for e in by_section[ARCHIVE_HISTORY]))
        self.assertFalse(any("Invent a venue" in e.text for e in by_section[TASKS] + by_section[REVIEW]))
        rendered = render_brief(result)
        self.assertIn("Last updated", rendered)
        self.assertIn("Source ·", rendered)
        self.assertIn(hashlib.sha256(self.book_path.read_bytes()).hexdigest(), rendered)

    def test_portable_exports_protect_existing_files_and_do_not_promote_old_claims(self):
        brief = build_brief(self.db, (self.csv,), "Northstar")
        self.assertFalse(any(e.section in {CURRENT, QUESTIONS, TASKS} for e in brief.entries))
        self.assertTrue(any("No matching CURRENT" in note for note in brief.notes))
        md = self.root / "brief.md"
        artifact = self.root / "brief.json"
        export_brief(brief, md)
        export_brief(brief, artifact)
        self.assertIn("## Current state", md.read_text(encoding="utf-8"))
        exported = json.loads(artifact.read_text(encoding="utf-8"))
        self.assertEqual(exported["schema_version"], 1)
        self.assertTrue(any(e["citation"]["message_id"] == "u1" for e in exported["entries"]))
        with self.assertRaises(FileExistsError):
            export_brief(brief, md)
        with self.assertRaises(ValueError):
            export_brief(brief, self.book_path)

    def test_multiple_current_snapshots_do_not_establish_one_live_state(self):
        older = self.root / "CURRENT.csv"
        older.write_text("ID,Topic,Status,Next action\nC-1,Northstar,Active,Use the older room\n", encoding="utf-8")
        brief = build_brief(self.db, (*self.brain, open_brain_file(older)), "Northstar")
        self.assertFalse(any(e.section in {CURRENT, QUESTIONS, TASKS} for e in brief.entries))
        self.assertTrue(any(e.section == REVIEW and e.text == "Use the older room" for e in brief.entries))
        self.assertTrue(any("Multiple local CURRENT" in note for note in brief.notes))

    def test_pdf_extracts_exact_page_and_reports_scanned_page(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        pdf = self.root / "Ongoing-Brain-Dump-synthetic.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=300, height=400)
        page = writer.add_blank_page(width=300, height=400)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
        })
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 10 300 Td (Northstar PDF evidence) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(stream)
        writer.write(pdf)
        writer.close()
        loaded = open_brain_file(pdf)
        self.assertEqual(loaded.warnings, ("Page 1 has no extractable text",))
        self.assertEqual([row.number for row in loaded.rows], [2])
        self.assertIn(pdf, auto_brain_files(self.root))
        hits, counts, errors = search(None, (loaded,), "PDF evidence", source=HISTORY)
        self.assertEqual(counts, {HISTORY: 1})
        self.assertFalse(errors)
        self.assertIn("page 2", detail(hits[0], None, (loaded,)))

    def test_partial_search_with_damaged_source_and_punctuation(self):
        damaged = self.root / "broken.xlsx"
        damaged.write_text("not a workbook", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "could not open snapshot"):
            open_brain_file(damaged)
        with self.assertRaisesRegex(ValueError, "letter or number"):
            search(self.db, self.brain, "***")
        results, counts, errors = search(self.root / "missing.db", self.brain, "Northstar")
        self.assertIn(ARCHIVE, errors)
        self.assertTrue(results)
        self.assertEqual(counts["CURRENT"], 3)

    def test_desktop_search_reader_brief_and_export(self):
        try:
            from tkinter import TclError
            from continuity_diary.desktop import App
        except ImportError:
            self.skipTest("Tk unavailable")
        try:
            app = App(autoload=False, config_path=self.root / "settings.json")
        except TclError as exc:
            self.skipTest(f"Tk display unavailable: {str(exc).splitlines()[0]}")
        self.addCleanup(app.destroy)
        app.withdraw()

        def wait_for(condition):
            deadline = time.monotonic() + 8
            while not condition():
                app.update()
                if time.monotonic() >= deadline:
                    self.fail(app.status.get())
                time.sleep(0.01)

        app.open_archive(self.db)
        app.load_sources([self.book_path, self.root / "missing.pdf"])
        wait_for(lambda: app.db and not app.busy and not app.pending)
        self.assertEqual(len(app.source_errors), 1)
        app.query.set("Northstar")
        app.find.invoke()
        wait_for(lambda: not app.busy)
        self.assertEqual(app.counts[ARCHIVE], 1)
        hit = next(key for key, hit in app.hits.items() if hit.source == "CURRENT")
        app.tree.selection_set(hit)
        app.read_selected()
        wait_for(lambda: app.selected and not app.busy)
        self.assertIn("Source SHA-256", app.selected)
        app.make_brief.invoke()
        wait_for(lambda: app.brief and not app.busy)
        self.assertEqual(app.tabs.select(), str(app.brief_tab))
        self.assertTrue(any("missing.pdf" in note for note in app.brief.notes))
        target = self.root / "desktop-brief.json"
        with patch("continuity_diary.desktop.filedialog.asksaveasfilename", return_value=str(target)):
            app.save_brief.invoke()
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["topic"], "Northstar")
