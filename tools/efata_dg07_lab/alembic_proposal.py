"""DG07 proposal only: NOT in migrations/versions; DG09 assigns revision/parent.
Call upgrade(op) on an isolated database only after approval. No automatic execution.
"""
from pg_queue import metadata


def upgrade(op):
    metadata.create_all(bind=op.get_bind(), checkfirst=False)


def downgrade(op):
    # Destructive for DG07 data. Requires explicit backup and human gate.
    metadata.drop_all(bind=op.get_bind(), checkfirst=False)
