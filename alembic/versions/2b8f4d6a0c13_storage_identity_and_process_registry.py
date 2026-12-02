"""storage-identity-and-process-registry

Storage identities, the deployment's pacing rows, and the worker identity of each Orthanc process
(oak-tree/medical-imaging/orthanc-sonador#67 and oak-tree/medical-imaging/orthanc-sonador#63).

Revision ID: 2b8f4d6a0c13
Revises: 7c3e91a5d2b4
Create Date: 2026-12-01 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '2b8f4d6a0c13'
down_revision = '7c3e91a5d2b4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('sonador_storage_identity',
        sa.Column('digest', sa.String(length=64), nullable=False),
        sa.Column('fields', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('digest'),
    )
    op.create_table('sonador_deferred_pacing',
        sa.Column('name', sa.String(length=32), nullable=False),
        sa.Column('last_grant_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('name'),
    )
    op.create_table('sonador_deferred_process',
        sa.Column('epoch', sa.String(length=36), nullable=False),
        sa.Column('hostname', sa.String(length=255), nullable=False),
        sa.Column('version', sa.String(length=64), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('heartbeat_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('stopped_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('enable', sa.Boolean(), nullable=False),
        sa.Column('worker', sa.Boolean(), nullable=False),
        sa.Column('refusal_active', sa.Boolean(), nullable=False),
        sa.Column('provider_active', sa.Boolean(), nullable=False),
        sa.Column('provider_reason', sa.String(length=255), nullable=True),
        sa.Column('storage_identity', sa.String(length=64), nullable=True),
        sa.Column('transaction_mode', sa.String(length=32), nullable=True),
        sa.Column('intervals', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('capabilities', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.PrimaryKeyConstraint('epoch'),
    )
    op.create_index('ix_sonador_deferred_process_heartbeat_at', 'sonador_deferred_process', ['heartbeat_at'], unique=False)


def downgrade():
    op.drop_index('ix_sonador_deferred_process_heartbeat_at', table_name='sonador_deferred_process')
    op.drop_table('sonador_deferred_process')
    op.drop_table('sonador_deferred_pacing')
    op.drop_table('sonador_storage_identity')
