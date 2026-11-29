"""EFATA-DG09 R06. Disposable local PostgreSQL rehearsal; never accepts an external DSN.
Execution is opt-in, non-root, private Unix socket, fresh databases, synthetic fixtures only.
No production authorization. PostgreSQL execution is unverified until run on qualified host.
"""
from __future__ import annotations
import hashlib, importlib.util, json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import quote
from collections import defaultdict

HEAD = '016_thread_participant_access_expiry'
PARENT = '581c1b680ed54bf46dc1dc2c293f04b4ff0b7ecc59b2837acf8ec7f5f01c8665'
TOOLS = ('postgres','initdb','pg_ctl','psql','createdb','pg_dump','pg_restore')
PORT = 55439
ROLE = 'dg09_lab'
DBS = ('dg09_blue','dg09_green')

def sha(b): return hashlib.sha256(b).hexdigest()
def digest(value): return sha(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
def check(condition, message):
    if not condition: raise ValueError(message)

def preflight():
    bindir = None
    if shutil.which('pg_config'):
        p = subprocess.run(['pg_config','--bindir'],capture_output=True,text=True,timeout=5)
        if p.returncode == 0: bindir=Path(p.stdout.strip())
    bins={n:shutil.which(n) or (str(bindir/n) if bindir and (bindir/n).is_file() else None) for n in TOOLS}
    blockers=[n for n,p in bins.items() if not p]
    if importlib.util.find_spec('psycopg') is None: blockers.append('psycopg')
    if not hasattr(os,'geteuid') or os.geteuid()==0: blockers.append('NON_ROOT_POSIX_REQUIRED')
    return bins,blockers

def local_env(work, root):
    return {'PATH':os.defpath,'HOME':str(work),'LANG':'C','LC_ALL':'C','TZ':'UTC',
            'PYTHONPATH':os.pathsep.join((str(root/'src'),str(Path(__file__).resolve().parent))),
            'PYTHONDONTWRITEBYTECODE':'1','PLATFORM_ENVIRONMENT':'test','PLATFORM_AUTH_MODE':'test',
            'PGPASSFILE':str(work/'no-password-file'),'PGSERVICEFILE':str(work/'no-service-file')}

def dsn(sock, database):
    check(database in DBS and sock.is_absolute() and sock.is_dir() and not sock.is_symlink(),'INVALID_LOCAL_TARGET')
    return f'postgresql+psycopg://{ROLE}@/{database}?host={quote(str(sock),safe="")}&port={PORT}'

def grouped_receipt(rows, blobs, schema):
    """Rows are (PG JSON text, SQL-null column names); preserve JSON null vs SQL NULL.
    This is parity, not ACL. Global rows explicitly separated; never export row bodies.
    """
    decoded={n:[(json.loads(v),[v,nulls]) for v,nulls in rs] for n,rs in rows.items()}
    tenants={r['id'] for r,_ in decoded['tenants']}; groups=defaultdict(list); refs=set()
    table_hashes={}
    for n,rs in decoded.items():
        table_hashes[n]={'count':len(rs),'sha256':digest(sorted((p for _,p in rs),key=lambda x:x[0]))}
        for row,payload in rs:
            t=row['id'] if n=='tenants' else row.get('tenant_id')
            check(t is None or t in tenants,'UNKNOWN_TENANT')
            groups[(t,n)].append(payload)
            if n in ('attachments','artifacts','knowledge_documents','knowledge_document_derivatives'):
                k=row.get('storage_key')
                if k is None:
                    check(n=='knowledge_document_derivatives' and row.get('status')!='READY','MISSING_BLOB_REF');continue
                check(k in blobs and sha(blobs[k])==row['sha256'],'BLOB_MISMATCH')
                if 'size_bytes' in row: check(len(blobs[k])==row['size_bytes'],'BLOB_SIZE')
                refs.add(k)
    check(refs==set(blobs),'BLOB_COVERAGE')
    scope={}
    for (t,n),rs in groups.items():
        # namespace global distinctly from tenant IDs
        key='global' if t is None else 'tenant:'+t
        scope.setdefault(key,{})[n]={'count':len(rs),'sha256':digest(sorted(rs,key=lambda x:x[0]))}
    return {'contract':'MigrationReceipt.v1','parent_tree_sha256':PARENT,'schema_sha256':digest(schema),
            'tables':table_hashes,'scopes':scope,'blobs':{k:sha(v) for k,v in sorted(blobs.items())},
            'cutover_allowed':False,'security_gate':'NOT_PROVEN'}

def _child(mode):
    # Internal child invocation only, parent constructs fresh local socket DSN.
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.exc import IntegrityError
    from cutover_rehearsal import populate_all
    from orkio_v2.models import Base
    from sqlalchemy.engine import make_url
    url=make_url(os.environ['DATABASE_URL']); host=Path(url.query['host'])
    check(str(url)==str(make_url(dsn(host,url.database))) and host.parent.name.startswith('dg09pg-'),'INVALID_CHILD_TARGET')
    engine=create_engine(url)
    try:
        if mode=='seed':
            blobs=populate_all(engine)
            Path(url.database+'.blobs.json').write_text(json.dumps({k:v.hex() for k,v in blobs.items()}))
            # Test migration-created constraint, not the unratified ORM proposal.
            with engine.begin() as c:
                for value in (None,1,8760,0,-1,8761):
                    sp=c.begin_nested()
                    try:
                        c.execute(text("UPDATE thread_invitations SET access_duration_hours=:v WHERE id='i1'"),{'v':value})
                    except IntegrityError:
                        check(value in (0,-1,8761),'VALID_DURATION_REJECTED')
                    else:
                        check(value in (None,1,8760),'INVALID_DURATION_ACCEPTED')
                    finally: sp.rollback()
            return
        check(mode=='capture','UNKNOWN_MODE')
        blobs={k:bytes.fromhex(v) for k,v in json.loads(Path(url.database+'.blobs.json').read_text()).items()}
        with engine.connect().execution_options(isolation_level='REPEATABLE READ') as c, c.begin():
            c.exec_driver_sql('SET TRANSACTION READ ONLY'); c.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
            i=inspect(c); names=sorted(i.get_table_names(schema='public'))
            check(set(names)==set(Base.metadata.tables)|{'alembic_version'},'SCHEMA_COVERAGE')
            check(c.exec_driver_sql('SELECT version_num FROM alembic_version').scalars().all()==[HEAD],'ALEMBIC_HEAD')
            schema={}; rows={}; q=c.dialect.identifier_preparer.quote_identifier
            for n in names:
                cols=i.get_columns(n,schema='public'); cols=sorted(cols,key=lambda x:x['name'])
                schema[n]={'columns':[(x['name'],str(x['type']),x['nullable'],x['default']) for x in cols],
                           'constraints':c.exec_driver_sql("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=to_regclass(%s) ORDER BY conname",('public.'+n,)).all(),
                           'indexes':c.exec_driver_sql("SELECT indexname,indexdef FROM pg_indexes WHERE schemaname='public' AND tablename=%s ORDER BY indexname",(n,)).all()}
                schema[n]['constraints']=[list(x) for x in schema[n]['constraints']];schema[n]['indexes']=[list(x) for x in schema[n]['indexes']]
                if n=='alembic_version':continue
                nulls=','.join("CASE WHEN t."+q(x['name'])+" IS NULL THEN '"+x['name'].replace("'","''")+"' END" for x in cols)
                sql=f'SELECT to_jsonb(t)::text, array_remove(ARRAY[{nulls}]::text[], NULL) FROM public.{q(n)} t'
                rows[n]=[(v,list(ns)) for v,ns in c.exec_driver_sql(sql)]
            check(any(x[0]=='ck_thread_invitation_access_duration' for x in schema['thread_invitations']['constraints']),'ORM016_CONSTRAINT_MISSING')
            result=grouped_receipt(rows,blobs,schema)
            result['wal_lsn']=c.exec_driver_sql('SELECT pg_current_wal_lsn()::text').scalar_one()
            print(json.dumps(result,sort_keys=True))
    finally: engine.dispose()

def run(execute=False):
    bins,blockers=preflight(); result={'owner':'EFATA-DG09','parent_tree_sha256':PARENT,'production':'DENY','status':'BLOCKED' if blockers else 'NOT_RUN','blockers':blockers,'steps':[]}
    if blockers or not execute:return result
    root=Path(__file__).resolve().parents[2]; started=False
    with tempfile.TemporaryDirectory(prefix='dg09pg-',dir='/tmp') as name:
        work=Path(name); sock=work/'s';sock.mkdir(mode=0o700); data=work/'data'; env=local_env(work,root)
        def cmd(label,args,db=None):
            e=dict(env)
            if db:e['DATABASE_URL']=dsn(sock,db)
            start=time.monotonic(); p=subprocess.run(args,cwd=work,env=e,capture_output=True,text=True,timeout=180)
            result['steps'].append({'step':label,'exit':p.returncode,'seconds':round(time.monotonic()-start,6)})
            check(p.returncode==0,'STEP_FAILED:'+label); return p.stdout
        def pg(n,*args):return [bins[n],'-h',str(sock),'-p',str(PORT),'-U',ROLE,*args]
        def child(mode,db):return cmd(mode+':'+db,[sys.executable,'-c',f'from pg_rehearsal_r06 import _child; _child({mode!r})'],db)
        try:
            cmd('initdb',[bins['initdb'],'-D',str(data),'-U',ROLE,'--auth=trust','--locale=C','--encoding=UTF8'])
            started=True
            cmd('start',[bins['pg_ctl'],'-D',str(data),'-l',str(work/'server.log'),'-o',f"-c listen_addresses='' -k {sock} -p {PORT}",'-w','start'])
            actual=cmd('verify_cluster',pg('psql','-XAt','-d','postgres','-c','SHOW data_directory')).strip();check(Path(actual).resolve()==data.resolve(),'CLUSTER_IDENTITY')
            for db in DBS:cmd('create:'+db,pg('createdb',db))
            ini=work/'alembic.ini';ini.write_text('[alembic]\nscript_location = '+str(root/'migrations')+'\n')
            cmd('alembic_upgrade',[sys.executable,'-m','alembic','-c',str(ini),'upgrade',HEAD],DBS[0]);child('seed',DBS[0]);
            before=json.loads(child('capture',DBS[0]));dump=work/'blue.dump'
            cmd('dump',pg('pg_dump','--format=custom','--no-owner','--no-privileges','-f',str(dump),DBS[0]));result['dump_sha256']=sha(dump.read_bytes())
            cmd('restore',pg('pg_restore','--exit-on-error','--no-owner','--no-privileges','-d',DBS[1],str(dump)))
            shutil.copyfile(work/(DBS[0]+'.blobs.json'),work/'backup.blobs.json')
            shutil.copyfile(work/'backup.blobs.json',work/(DBS[1]+'.blobs.json'))
            after=json.loads(child('capture',DBS[1]));blue=json.loads(child('capture',DBS[0]))
            def without_lsn(r):return {k:v for k,v in r.items() if k!='wal_lsn'}
            check(without_lsn(before)==without_lsn(after)==without_lsn(blue),'PARITY_MISMATCH')
            result.update(status='PASS_LOCAL_PG_SYNTHETIC',receipt=without_lsn(before),observed_lsn=before['wal_lsn'],rollback_blue_parity=True,coordinated_watermark='NOT_PROVEN',blob_store='SYNTHETIC_FILE_COPY_ONLY',rpo_rto='NOT_PROVEN',production='DENY')
        except (ValueError,OSError,subprocess.SubprocessError) as e:result.update(status='FAIL',failure=type(e).__name__+': '+str(e)[:160])
        finally:
            if started:
                try:cmd('stop',[bins['pg_ctl'],'-D',str(data),'-m','fast','-w','stop'])
                except Exception:result.update(status='FAIL',cleanup='NOT_PROVEN')
    return result

if __name__=='__main__':
    check(sys.argv[1:] in ([],['--execute-local-synthetic']),'UNKNOWN_ARGUMENT')
    r=run(bool(sys.argv[1:]));print(json.dumps(r,indent=2,sort_keys=True));sys.exit(0 if r['status'].startswith('PASS') else 2)
