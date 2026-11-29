"""Additive R04 proposal only; requires R03 schema and DG09 ratification."""
from worker_r04 import extra

def upgrade(op):
    extra.create_all(bind=op.get_bind(), checkfirst=False)

def downgrade(op):
    # Isolated lab rollback only; backup and explicit decision before any real use.
    extra.drop_all(bind=op.get_bind(), checkfirst=False)
