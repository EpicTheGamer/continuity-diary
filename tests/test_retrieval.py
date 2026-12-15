import json, sqlite3, tempfile, unittest
from pathlib import Path
from continuity_diary.brain_dump import TABS, load_snapshot
from continuity_diary.importer import import_export
from continuity_diary.browser import connect
from continuity_diary.retrieval import auto_archive, validate_archive, search, detail, ARCHIVE

class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        exp=self.root/'conversations-001.json';exp.write_text(json.dumps([{'id':'c1','title':'Guild plan','current_node':'a','mapping':{'u':{'id':'u','parent':None,'message':{'id':'u','author':{'role':'user'},'content':{'content_type':'text','parts':['Guild rehearsal Thursday']}}},'a':{'id':'a','parent':'u','message':{'id':'a','author':{'role':'assistant'},'content':{'content_type':'text','parts':['Bring guitar']}}}}}]),encoding='utf-8')
        folder=self.root/'history';folder.mkdir();self.db=folder/'continuity_diary.sqlite3';import_export(exp,self.db)
        self.src=self.root/'brain.json';self.src.write_text(json.dumps({'tabs':{t:[['ID','Area','Title','Details','Summary'],['x','music','Guild','Thursday','rehearsal'],[],['y','music','Guild','Friday','other']] for t in TABS}}),encoding='utf-8');self.snap=load_snapshot(self.src)
    def test_combined_search_and_provenance(self):
        hits,counts,errors=search(self.db,self.snap,'Guild Thursday');self.assertFalse(errors);self.assertEqual(set(counts),{ARCHIVE,*TABS});self.assertEqual(counts[ARCHIVE],1);self.assertEqual(counts['CURRENT'],1)
        chat=detail(hits[0],self.db,self.snap);self.assertIn('Conversation ID: c1',chat);self.assertIn('Bring guitar',chat)
        current=next(h for h in hits if h.source=='CURRENT');text=detail(current,self.db,self.snap);self.assertIn('CURRENT!2',text);self.assertIn('last',text.lower());self.assertIn(self.snap['source_sha256'],text)
    def test_pagination_preserves_source_row_numbers(self):
        hits,counts,errors=search(self.db,self.snap,'Guild',source='LEDGER',page=1,size=1);self.assertEqual(counts,{'LEDGER':2});self.assertEqual(hits[0].key,'4');self.assertFalse(errors)
    def test_only_unique_auto_detect(self):
        self.assertEqual(auto_archive(self.root),self.db);(self.root/'continuity_diary.sqlite3').touch();self.assertIsNone(auto_archive(self.root))
    def test_archive_read_only_and_missing_not_created(self):
        before=self.db.read_bytes();self.assertEqual(validate_archive(self.db),1);search(self.db,None,'Guild');self.assertEqual(self.db.read_bytes(),before)
        conn=connect(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):conn.execute('DELETE FROM conversations')
        finally:conn.close()
        missing=self.root/'missing.sqlite3'
        with self.assertRaises(sqlite3.OperationalError):validate_archive(missing)
        self.assertFalse(missing.exists())
    def test_corrupt_source_does_not_hide_snapshot_results(self):
        hits,counts,errors=search(self.root/'bad.db',self.snap,'Guild');self.assertIn(ARCHIVE,errors);self.assertEqual(counts['LEDGER'],2)
    def test_snapshot_round_trip_preserves_declared_origin(self):
        other=self.root/'export.json';other.write_text(json.dumps(self.snap),encoding='utf-8');restored=load_snapshot(other)
        self.assertEqual(restored['tabs'],self.snap['tabs']);self.assertEqual(restored['declared_origin']['source_sha256'],self.snap['source_sha256']);self.assertNotEqual(restored['source_sha256'],self.snap['source_sha256'])
