import json, pathlib, sqlite3, tempfile, unittest
from contextlib import contextmanager
from importlib.util import spec_from_file_location,module_from_spec
spec=spec_from_file_location('probe',pathlib.Path(__file__).resolve().parents[1]/'scripts/acp_presend_probe.py');probe=module_from_spec(spec);spec.loader.exec_module(probe)
class Probe(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.path=pathlib.Path(self.tmp.name)/'j.sqlite'
        with sqlite3.connect(self.path) as db:
            db.execute('create table acp_executions(command_id,state,launcher,session,cwd,result_json)')
            db.execute('insert into acp_executions values(?,?,?,?,?,?)',('c','PRE_SEND_REJECTED','runner','session','dir','{"reason":"private"}'))
        self.called=[]
    def read(self,connect,active=True):
        return probe.inspect(self.path,'c',active,connect,deadline_seconds=5)
    @contextmanager
    def client(self,*_):
        class C:
            def exchange(_,rid,m,p,d):self.called.append(m)
            def verify_session(c,cwd,t):
                c.exchange(1,'initialize',{},t);c.exchange(2,'session/list',{},t)
                return 'session/resume'
        yield C()
    def test_no_write_or_prompt(self):
        b=self.path.read_bytes();r=self.read(self.client);self.assertEqual(r['status'],'inventory_matches_now');self.assertEqual(self.called,['initialize','session/list']);self.assertNotIn('private',json.dumps(r));self.assertEqual(b,self.path.read_bytes());self.assertFalse(r['prompt_sent'])
    def test_uncertain_and_foreign(self):
        with sqlite3.connect(self.path) as c:c.execute('insert into acp_executions values(?,?,?,?,?,?)',('other','UNCERTAIN','r','session','dir','{}'))
        self.assertEqual(self.read(self.fail)['status'],'overlapping_or_uncertain_work')
        with sqlite3.connect(self.path) as c:c.execute("update acp_executions set state='WRITTEN' where command_id='c'")
        self.assertEqual(self.read(self.fail)['status'],'not_a_proven_pre_send_rejection')
    def test_no_native_call_without_optin(self):
        self.assertEqual(self.read(self.fail,False)['status'],'journal_only')
    def test_block_future_session_write(self):
        @contextmanager
        def conn(*a):
            class C:
                exchange=lambda *x:self.fail('unexpected write')
                def verify_session(c,cwd,t):c.exchange(3,'session/prompt',{},t)
            yield C()
        self.assertEqual(self.read(conn)['status'],'probe_failed_now')
    def test_safe_local_failure(self):
        @contextmanager
        def conn(*a):
            raise FileNotFoundError(2,'private location')
            yield
        r=self.read(conn);self.assertEqual(r['phase'],'launcher');self.assertEqual(r['errno'],2);self.assertNotIn('private',json.dumps(r))
