"""deletion-jobs

Deletion jobs, their scope (one row per attachment, which is also the object record), takeover
holds and bulk submissions (oak-tree/medical-imaging/orthanc-sonador#62). A partial unique index
allows one open job per resource. The cache tables of patients, studies and series gain a nullable
`state` column, the projection of the job record for list queries; null means active, so existing
rows need no backfill.

Revision ID: 5d9a2c7e4f61
Revises: 2b8f4d6a0c13
Create Date: 2026-12-01 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '5d9a2c7e4f61'
down_revision = '2b8f4d6a0c13'
branch_labels = None
depends_on = None

OPEN_JOB = sa.text("state NOT IN ('purged', 'cancelled', 'superseded')")


CACHE_TABLES = ('sonador_cache_patient', 'sonador_cache_study', 'sonador_cache_series')


def upgrade():
    for table in CACHE_TABLES:
        op.add_column(table, sa.Column('state', sa.String(length=32), nullable=True))
    op.create_table('sonador_deletion_submission',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('requester', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_table('sonador_deletion_job',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('level', sa.SmallInteger(), nullable=False),
        sa.Column('resource', sa.String(length=64), nullable=False),
        sa.Column('dicom_uid', sa.String(length=128), nullable=True),
        sa.Column('patient_id', sa.String(length=64), nullable=False),
        sa.Column('study_id', sa.String(length=64), nullable=True),
        sa.Column('series_id', sa.String(length=64), nullable=True),
        sa.Column('state', sa.String(length=32), nullable=False),
        sa.Column('failed_from', sa.String(length=32), nullable=True),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('requester', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('completion_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('reason', sa.String(length=64), nullable=True),
        sa.Column('storage_identity', sa.String(length=64), nullable=False),
        sa.Column('superseded_by', sa.String(length=36), nullable=True),
        sa.Column('generation', sa.BigInteger(), nullable=False),
        sa.Column('owner_epoch', sa.String(length=36), nullable=True),
        sa.Column('ownership_expires_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('step_size', sa.Integer(), nullable=False),
        sa.Column('overruns', sa.Integer(), nullable=False),
        sa.Column('retry_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('retry_count', sa.Integer(), nullable=False),
        sa.Column('pause_requested', sa.Boolean(), nullable=False),
        sa.Column('conflict', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('conflict_revision', sa.Integer(), nullable=False),
        sa.Column('removed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['storage_identity'], ['sonador_storage_identity.digest']),
        sa.ForeignKeyConstraint(['superseded_by'], ['sonador_deletion_job.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('uq_sonador_deletion_job_open_resource', 'sonador_deletion_job', ['resource'], unique=True, postgresql_where=OPEN_JOB)
    op.create_index('ix_sonador_deletion_job_patient', 'sonador_deletion_job', ['patient_id'], unique=False, postgresql_where=OPEN_JOB)
    op.create_index('ix_sonador_deletion_job_study', 'sonador_deletion_job', ['study_id'], unique=False, postgresql_where=OPEN_JOB)
    op.create_index('ix_sonador_deletion_job_series', 'sonador_deletion_job', ['series_id'], unique=False, postgresql_where=OPEN_JOB)
    op.create_index('ix_sonador_deletion_job_state', 'sonador_deletion_job', ['state'], unique=False)
    op.create_table('sonador_deletion_submission_job',
        sa.Column('submission_id', sa.String(length=36), nullable=False),
        sa.Column('job_id', sa.String(length=36), nullable=False),
        sa.Column('path', sa.String(length=255), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['job_id'], ['sonador_deletion_job.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['submission_id'], ['sonador_deletion_submission.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('submission_id', 'job_id'),
    )
    op.create_table('sonador_deletion_object',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('job_id', sa.String(length=36), nullable=False),
        sa.Column('owner_internalid', sa.BigInteger(), nullable=False),
        sa.Column('owner_publicid', sa.String(length=64), nullable=False),
        sa.Column('owner_level', sa.SmallInteger(), nullable=False),
        sa.Column('attachment_uuid', sa.String(length=64), nullable=False),
        sa.Column('attachment_type', sa.Integer(), nullable=False),
        sa.Column('index_state', sa.String(length=16), nullable=False),
        sa.Column('step', sa.BigInteger(), nullable=True),
        sa.Column('generation', sa.BigInteger(), nullable=True),
        sa.Column('index_removed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('object_state', sa.String(length=16), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('checked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['job_id'], ['sonador_deletion_job.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_sonador_deletion_object_job_index', 'sonador_deletion_object', ['job_id', 'index_state'], unique=False)
    op.create_index('ix_sonador_deletion_object_job_object', 'sonador_deletion_object', ['job_id', 'object_state'], unique=False)
    op.create_index('ix_sonador_deletion_object_owner', 'sonador_deletion_object', ['job_id', 'owner_internalid'], unique=False)
    op.create_index('ix_sonador_deletion_object_uuid', 'sonador_deletion_object', ['attachment_uuid'], unique=False)
    op.create_table('sonador_deletion_resource',
        sa.Column('job_id', sa.String(length=36), nullable=False),
        sa.Column('publicid', sa.String(length=64), nullable=False),
        sa.Column('level', sa.SmallInteger(), nullable=False),
        sa.ForeignKeyConstraint(['job_id'], ['sonador_deletion_job.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('job_id', 'publicid'),
    )
    op.create_index('ix_sonador_deletion_resource_publicid', 'sonador_deletion_resource', ['publicid'], unique=False)
    op.create_table('sonador_deletion_hold',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('job_id', sa.String(length=36), nullable=False),
        sa.Column('epoch', sa.String(length=36), nullable=False),
        sa.Column('placed_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('step', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('late_step', sa.String(length=16), nullable=False),
        sa.Column('released_by', sa.String(length=16), nullable=True),
        sa.Column('released_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['job_id'], ['sonador_deletion_job.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_sonador_deletion_hold_job', 'sonador_deletion_hold', ['job_id'], unique=False)


def downgrade():
    op.drop_index('ix_sonador_deletion_hold_job', table_name='sonador_deletion_hold')
    op.drop_table('sonador_deletion_hold')
    op.drop_index('ix_sonador_deletion_resource_publicid', table_name='sonador_deletion_resource')
    op.drop_table('sonador_deletion_resource')
    for name in ('ix_sonador_deletion_object_uuid', 'ix_sonador_deletion_object_owner', 'ix_sonador_deletion_object_job_object',
            'ix_sonador_deletion_object_job_index'):
        op.drop_index(name, table_name='sonador_deletion_object')
    op.drop_table('sonador_deletion_object')
    op.drop_table('sonador_deletion_submission_job')
    for name in ('ix_sonador_deletion_job_state', 'ix_sonador_deletion_job_series', 'ix_sonador_deletion_job_study',
            'ix_sonador_deletion_job_patient', 'uq_sonador_deletion_job_open_resource'):
        op.drop_index(name, table_name='sonador_deletion_job')
    op.drop_table('sonador_deletion_job')
    op.drop_table('sonador_deletion_submission')
    for table in CACHE_TABLES:
        op.drop_column(table, 'state')
