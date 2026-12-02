"""server-configuration

Server configuration stored in the Orthanc database: one row for each setting that has been set
(oak-tree/medical-imaging/orthanc-sonador#65). A key with no row reads as the default declared in
`sonador_orthanc/configuration.py`.

Revision ID: 7c3e91a5d2b4
Revises: e4b7d1a9c3f5
Create Date: 2026-12-01 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '7c3e91a5d2b4'
down_revision = 'e4b7d1a9c3f5'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('sonador_server_configuration',
        sa.Column('key', sa.String(length=128), nullable=False),
        sa.Column('value', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_by', sa.String(length=255), nullable=True),
        sa.PrimaryKeyConstraint('key'),
    )


def downgrade():
    op.drop_table('sonador_server_configuration')
