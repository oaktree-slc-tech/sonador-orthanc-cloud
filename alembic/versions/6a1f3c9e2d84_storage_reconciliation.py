"""storage-reconciliation

Storage reconciliation runs and their objects (oak-tree/medical-imaging/orthanc-sonador#68). A partial
unique index allows one unfinished run (`running` or `removing`) for the deployment. Object names
are kept with the "C" collation, so that they compare and sort byte-wise, as the stores list them.

Revision ID: 6a1f3c9e2d84
Revises: 9e4c1b7a3d58
Create Date: 2026-12-02 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '6a1f3c9e2d84'
down_revision = '9e4c1b7a3d58'
branch_labels = None
depends_on = None

UNFINISHED = "state IN ('running', 'removing')"


def upgrade():
    op.create_table('sonador_storage_reconcile',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('state', sa.String(length=16), nullable=False),
        sa.Column('stopped_from', sa.String(length=16), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('storage_identity', sa.String(length=64), nullable=False),
        sa.Column('retention', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('minimum_age_seconds', sa.Integer(), nullable=False),
        sa.Column('requester', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('generation', sa.BigInteger(), nullable=False),
        sa.Column('owner_epoch', sa.String(length=36), nullable=True),
        sa.Column('ownership_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('cursor', sa.Text(), nullable=True),
        sa.Column('failed_batches', sa.Integer(), nullable=False),
        sa.Column('referenced', sa.BigInteger(), nullable=False),
        sa.Column('candidates', sa.BigInteger(), nullable=False),
        sa.Column('protected', sa.BigInteger(), nullable=False),
        sa.Column('foreign', sa.BigInteger(), nullable=False),
        sa.Column('removal_requested_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('removal_requester', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('removal_minimum_age_seconds', sa.Integer(), nullable=True),
        sa.Column('removal_single_database', sa.Boolean(), nullable=True),
        sa.ForeignKeyConstraint(['storage_identity'], ['sonador_storage_identity.digest']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.execute('CREATE UNIQUE INDEX uq_sonador_storage_reconcile_unfinished ON sonador_storage_reconcile '
        '((%s)) WHERE %s' % (UNFINISHED, UNFINISHED))
    op.create_table('sonador_storage_reconcile_object',
        sa.Column('run_id', sa.String(length=36), nullable=False),
        sa.Column('name', sa.Text(collation='C'), nullable=False),
        sa.Column('attachment_uuid', sa.String(length=64), nullable=True),
        sa.Column('size', sa.BigInteger(), nullable=True),
        sa.Column('last_modified', sa.DateTime(timezone=True), nullable=True),
        sa.Column('list', sa.String(length=16), nullable=False),
        sa.Column('outcome', sa.String(length=16), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(['run_id'], ['sonador_storage_reconcile.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('run_id', 'name'),
    )
    op.execute('CREATE INDEX ix_sonador_storage_reconcile_object_list ON sonador_storage_reconcile_object '
        '(run_id, list, name COLLATE "C")')


def downgrade():
    op.drop_table('sonador_storage_reconcile_object')
    op.execute('DROP INDEX IF EXISTS uq_sonador_storage_reconcile_unfinished')
    op.drop_table('sonador_storage_reconcile')
