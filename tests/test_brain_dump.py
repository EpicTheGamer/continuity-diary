import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from continuity_diary.brain_dump import TABS, build_viewer, load_snapshot, vendor_path


class BrainDumpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'sample.json'
        self.tabs = {name: [['ID', 'Summary'], ['1', 'Synthetic sample'], [], ['2', '</script><script>alert(1)</script>\nExact text']] for name in TABS}
        self.source.write_text(json.dumps({'tabs': self.tabs}), encoding='utf-8')

    def test_snapshot_preserves_cells_and_order(self):
        snap = load_snapshot(self.source)
        self.assertEqual(snap['tabs'], self.tabs)
        self.assertEqual(snap['source_sha256'], hashlib.sha256(self.source.read_bytes()).hexdigest())

    def test_viewer_payload_safe_and_round_trips(self):
        path = self.root / 'view.html'
        build_viewer(self.source, path)
        html = path.read_text(encoding='utf-8')
        payload = html.split('id="snapshot">', 1)[1].split('</script>', 1)[0]
        self.assertNotIn('<script>', payload)
        self.assertEqual(json.loads(payload)['tabs'], self.tabs)
        with self.assertRaises(FileExistsError):
            build_viewer(self.source, path)

    def test_missing_tab_rejected(self):
        self.source.write_text(json.dumps({'tabs': {'CURRENT': [['ID']]}}))
        with self.assertRaises(ValueError):
            load_snapshot(self.source)

    def test_source_not_overwritten(self):
        before = self.source.read_bytes()
        with self.assertRaises(ValueError):
            build_viewer(self.source, self.source)
        self.assertEqual(self.source.read_bytes(), before)

    def test_xlsx_import(self):
        vendor_path()
        from openpyxl import Workbook
        book = Workbook()
        book.remove(book.active)
        for name in TABS:
            ws = book.create_sheet(name)
            ws.append(['ID', 'Summary'])
            ws.append(['1', 'First\nline'])
            ws.append([None, None])
            ws.append(['2', '=1+1'])
        path = self.root / 'sample.xlsx'
        book.save(path)
        snap = load_snapshot(path)
        self.assertEqual(snap['tabs']['CURRENT'], [['ID','Summary'], ['1','First\nline'], [], ['2','=1+1']])
        self.assertEqual(list(snap['tabs']), list(TABS))
