"""DG07 R06: opt-in proposal for a disposable PG schema. No automatic installation.
The dedicated login is the only permitted unprivileged DML session. NOT a
protection against privileged DB owners, stolen/shared credentials, or direct
SQL by the dedicated login. No network, no production migration.
"""
import re

TABLES = ('dg07_tenant_budget', 'dg07_mission', 'dg07_task', 'dg07_receipt',
          'dg07_outbox', 'dg07_r04_control', 'dg07_r04_plan', 'dg07_r04_reservation')
LAB_DB = 'efata_dg07_r06_lab'


def _name(value, prefix):
    if type(value) is not str or not re.fullmatch(prefix + r'[a-f0-9]{32}', value):
        raise ValueError('DISPOSABLE_NAME_REQUIRED')
    return '"' + value + '"'


def statements(schema, writer):
    """Static DDL; identifiers restricted to generated lab names. No input SQL."""
    s = _name(schema, 'dg07_r06_'); w = _name(writer, 'dg07_r06_writer_')
    tables = tuple(f'{s}."{t}"' for t in TABLES)
    fn = f'{s}.dg07_guard_writer_r06'
    yield 'LOCK TABLE ' + ', '.join(tables) + ' IN ACCESS EXCLUSIVE MODE'
    yield f'''CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql
      SET search_path = pg_catalog AS $$
      BEGIN
        IF session_user::text <> '{writer}' OR TG_OP = 'TRUNCATE' THEN
          RAISE EXCEPTION 'DG07_WRITER_DENIED' USING ERRCODE = '42501';
        END IF;
        RETURN NULL;
      END;
      $$'''
    yield f'REVOKE ALL ON FUNCTION {fn}() FROM PUBLIC'
    for table in tables:
        yield f'REVOKE ALL ON TABLE {table} FROM PUBLIC'
        yield f'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {w}'
        yield (f'CREATE TRIGGER dg07_writer_r06 BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE '
               f'ON {table} FOR EACH STATEMENT EXECUTE FUNCTION {fn}()')
        yield f'ALTER TABLE {table} ENABLE ALWAYS TRIGGER dg07_writer_r06'


def install_lab_barrier(conn, schema, writer, *, lab_only=False):
    """Must be called by operator in a new isolated local lab transaction.
    No credential provisioning. Requires separate role, verified nonprivileged
    role; does not certify session drain, ownership, or role membership topology.
    """
    from sqlalchemy import text
    if lab_only is not True or conn.dialect.name != 'postgresql' or not conn.in_transaction():
        raise PermissionError('POSTGRES_LAB_TRANSACTION_REQUIRED')
    ddl = tuple(statements(schema, writer))
    database, remote = conn.execute(text('SELECT current_database(), inet_server_addr()')).one()
    if database != LAB_DB or remote is not None:
        raise PermissionError('LOCAL_DISPOSABLE_DATABASE_REQUIRED')
    role = conn.execute(text('SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls FROM pg_roles WHERE rolname=:r'), {'r':writer}).one_or_none()
    if role is None or any(role):
        raise PermissionError('UNPRIVILEGED_WRITER_ROLE_REQUIRED')
    # The writer must not own or inherit the owner role of the schema/tables:
    # otherwise it could disable the triggers using DDL. Superusers and owners
    # remain a separate trusted administrative boundary.
    ownership = conn.execute(text("""SELECT c.relname, pg_has_role((SELECT oid FROM pg_roles WHERE rolname=:r), c.relowner, 'MEMBER'),
                   pg_has_role((SELECT oid FROM pg_roles WHERE rolname=:r), n.nspowner, 'MEMBER')
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname=:s AND c.relkind='r'"""), {'r':writer,'s':schema}).all()
    if {r[0] for r in ownership} != set(TABLES) or any(r[1] or r[2] for r in ownership):
        raise PermissionError('EXACT_SCHEMA_AND_SEPARATE_OWNER_REQUIRED')
    for stmt in ddl:
        conn.exec_driver_sql(stmt)
