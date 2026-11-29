import os,uuid,unittest
import pytest
from sqlalchemy import create_engine,text
from sqlalchemy.exc import DBAPIError
from pg_writer_barrier_r06 import TABLES, statements,install_lab_barrier,LAB_DB
from pg_queue import metadata
from worker_r04 import extra

S='dg07_r06_'+'a'*32; W='dg07_r06_writer_'+'b'*32

def test_ddl_covers_all_tables():
    sql=list(statements(S,W)); assert sql[0].endswith('IN ACCESS EXCLUSIVE MODE')
    assert 'session_user::text' in sql[1] and "TG_OP = 'TRUNCATE'" in sql[1]
    assert len(sql)==3+4*len(TABLES)
    for t in TABLES:
        assert any('CREATE TRIGGER' in q and t in q and 'FOR EACH STATEMENT' in q for q in sql)
        assert any('ENABLE ALWAYS' in q and t in q for q in sql)

@pytest.mark.parametrize('schema,writer',[('public',W),(S,'postgres'),(S+';DROP',W),(S,W+'"')])
def test_invalid_identifier(schema,writer):
    with pytest.raises(ValueError):list(statements(schema,writer))

def test_non_pg_install_denied():
    e=create_engine('sqlite://')
    with e.begin() as db:
        with pytest.raises(PermissionError):install_lab_barrier(db,S,W,lab_only=True)
    e.dispose()

@unittest.skipUnless(os.environ.get('DG07_RUN_LOCAL_PG_R06')=='1','explicit disposable local PG R06 opt-in required')
class TestPGBarrier(unittest.TestCase):
    def test_role_barrier(self):
        # Dedicated disposable PG cluster only: operator must be superuser to
        # simulate distinct session_user values, no real credentials read.
        suffix=uuid.uuid4().hex;s='dg07_r06_'+suffix;w='dg07_r06_writer_'+suffix;old='dg07_r06_old_'+suffix
        e=create_engine('postgresql+psycopg:///'+LAB_DB+'?host=/var/run/postgresql',connect_args={'connect_timeout':5})
        self.addCleanup(e.dispose)
        with e.begin() as db:
            assert db.scalar(text('SELECT current_database()'))==LAB_DB
            assert db.scalar(text('SELECT inet_server_addr()')) is None
            assert db.scalar(text('SELECT rolsuper FROM pg_roles WHERE rolname=session_user')) is True
            # Transactional test; explicit cleanup below, no external roles.
            db.exec_driver_sql(f'CREATE ROLE "{w}" NOLOGIN');db.exec_driver_sql(f'CREATE ROLE "{old}" NOLOGIN')
            db.exec_driver_sql(f'CREATE SCHEMA "{s}"');db.exec_driver_sql(f'SET LOCAL search_path TO "{s}"')
            metadata.create_all(db);extra.create_all(db)
            install_lab_barrier(db,s,w,lab_only=True)
            db.exec_driver_sql(f'GRANT USAGE ON SCHEMA "{s}" TO "{w}","{old}"')
            # Deliberately grant old SQL DML: trigger still rejects it.
            db.exec_driver_sql(f'GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA "{s}" TO "{old}"')
            db.exec_driver_sql(f'GRANT "{w}" TO "{old}"')
            db.exec_driver_sql(f'SET SESSION AUTHORIZATION "{old}"')
            for table in TABLES:
                with self.assertRaises(DBAPIError) as err:
                    with db.begin_nested():db.exec_driver_sql(f'DELETE FROM "{s}"."{table}" WHERE false')
                self.assertEqual(err.exception.orig.sqlstate,'42501')
            with self.assertRaises(DBAPIError):
                with db.begin_nested():db.exec_driver_sql(f'TRUNCATE "{s}".dg07_r04_reservation')
            db.exec_driver_sql(f'SET ROLE "{w}"')
            with self.assertRaises(DBAPIError):
                with db.begin_nested():db.exec_driver_sql(f'DELETE FROM "{s}".dg07_mission WHERE false')
            db.exec_driver_sql('RESET ROLE')
            db.exec_driver_sql('RESET SESSION AUTHORIZATION')
            db.exec_driver_sql(f'SET SESSION AUTHORIZATION "{w}"')
            db.exec_driver_sql(f'INSERT INTO "{s}".dg07_tenant_budget VALUES (\'t\',10,0)')
            db.exec_driver_sql('RESET SESSION AUTHORIZATION')
            assert db.scalar(text(f'SELECT count(*) FROM "{s}".dg07_tenant_budget'))==1
            db.exec_driver_sql(f'DROP SCHEMA "{s}" CASCADE');db.exec_driver_sql(f'DROP ROLE "{old}"');db.exec_driver_sql(f'DROP ROLE "{w}"')
