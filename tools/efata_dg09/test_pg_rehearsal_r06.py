import unittest, tempfile, json, os
from pathlib import Path
from unittest.mock import patch
from pg_rehearsal_r06 import run, local_env, dsn, grouped_receipt, sha

class PGRehearsalContract(unittest.TestCase):
    def test_missing_prerequisites_never_start(self):
        with patch('pg_rehearsal_r06.preflight',return_value=({},['psycopg'])),patch('pg_rehearsal_r06.subprocess.run') as call:
            r=run(True);self.assertEqual(r['status'],'BLOCKED');self.assertEqual(r['steps'],[]);call.assert_not_called()
    def test_opt_in_required(self):
        with patch('pg_rehearsal_r06.preflight',return_value=({},[])),patch('pg_rehearsal_r06.subprocess.run') as call:
            self.assertEqual(run()['status'],'NOT_RUN');call.assert_not_called()
    def test_environment_scrub(self):
        with patch.dict(os.environ,{'DATABASE_URL':'postgresql://external','PGHOST':'external','OPENAI_API_KEY':'fake'}):
            e=local_env(Path('/tmp/lab'),Path('/tmp/source'));self.assertFalse({'DATABASE_URL','PGHOST','OPENAI_API_KEY'} & set(e))
    def test_local_target_only(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);self.assertIn('host=%2Ftmp%2F',dsn(p,'dg09_blue'))
            for bad in ('postgres','prod','dg09_blue?host=evil'):
                with self.assertRaises(ValueError):dsn(p,bad)
    def rows(self):
        b=b'a';return {'tenants':[(json.dumps({'id':'t1'}),[]),(json.dumps({'id':'t2'}),[])], 'attachments':[(json.dumps({'id':'a','tenant_id':'t1','storage_key':'lab/a','sha256':sha(b),'size_bytes':1}),[])], 'users':[(json.dumps({'id':'u','grant':None}),['grant'])]}, {'lab/a':b}
    def test_receipt_deterministic(self):
        r,b=self.rows();a=grouped_receipt(r,b,{});r['tenants'].reverse();self.assertEqual(a,grouped_receipt(r,b,{}));self.assertFalse(a['cutover_allowed'])
    def test_sql_null_distinct(self):
        r,b=self.rows();a=grouped_receipt(r,b,{});r['users'][0]=(r['users'][0][0],[]);self.assertNotEqual(a,grouped_receipt(r,b,{}))
    def test_cross_tenant_unknown_denied(self):
        r,b=self.rows();v=json.loads(r['attachments'][0][0]);v['tenant_id']='unknown';r['attachments']=[(json.dumps(v),[])];self.assertRaises(ValueError,grouped_receipt,r,b,{})
    def test_blob_missing_corrupt_extra(self):
        r,b=self.rows()
        for bad in ({},{'lab/a':b'x'},{**b,'lab/extra':b'x'}):self.assertRaises(ValueError,grouped_receipt,r,bad,{})
