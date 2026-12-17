"""add audit tables (audit_log / audit_anchor)

Revision ID: 9c3e7a21f8b4
Revises: c9d2f8e1b3a4
Create Date: 2026-09-18 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
import docy

# revision identifiers, used by Alembic.
revision: str = '9c3e7a21f8b4'
down_revision: Union[str, None] = 'c9d2f8e1b3a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('audit_log',
    sa.Column('chain_id', sa.String(length=64), nullable=False, comment='Chain ID'),
    sa.Column('seq', sa.BIGINT(), nullable=False, comment='Log sequence number'),
    sa.Column('previous_hash', sa.String(length=64), nullable=False, comment='Hash of the previous entry'),
    sa.Column('hash', sa.String(length=64), nullable=False, comment='SHA256'),
    sa.Column('event_time', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False, comment='UTC time'),
    sa.Column('trusted_timestamp', sa.Text(), nullable=True, comment='Trusted timestamp'),
    sa.Column('user_id', sa.String(length=64), nullable=False, comment='User ID'),
    sa.Column('space_id', sa.String(length=64), nullable=False, comment='Workspace ID for data isolation'),
    sa.Column('actor_id', sa.String(length=64), nullable=False, comment='Actor ID'),
    sa.Column('actor_type', sa.String(length=20), nullable=False, comment='Actor type'),
    sa.Column('resource_type', sa.String(length=30), nullable=False, comment='Resource type'),
    sa.Column('resource_id', sa.String(length=64), nullable=False, comment='Resource ID'),
    sa.Column('action', sa.String(length=30), nullable=False, comment='Action verb'),
    sa.Column('outcome', sa.String(length=20), nullable=False, comment='Outcome: success/failure'),
    sa.Column('source_ip', sa.String(length=45), nullable=True, comment='Source IP'),
    sa.Column('request_id', sa.String(length=36), nullable=True, comment='Request ID'),
    sa.Column('payload', sa.JSON(), nullable=False, comment='Custom payload'),
    sa.Column('payload_hash', sa.String(length=64), nullable=False, comment='SHA256'),
    sa.Column('signature', sa.String(length=128), nullable=True, comment='HMAC-SHA256(chain_hash, secret_key)'),
    sa.Column('delete_at', sa.DateTime(), nullable=True),
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('is_delete', sa.Boolean(), nullable=True),
    sa.Column('created_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.Column('update_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('chain_id', 'seq', name='uk_chain_seq'),
    sa.UniqueConstraint('id')
    )
    op.create_index('idx_audit_chain', 'audit_log', ['chain_id', 'seq'], unique=False)
    op.create_index('idx_audit_time', 'audit_log', ['event_time'], unique=False)
    op.create_index('idx_audit_user', 'audit_log', ['user_id'], unique=False)
    op.create_index('idx_audit_resource', 'audit_log', ['resource_type', 'resource_id'], unique=False)
    op.create_table('audit_anchor',
    sa.Column('chain_id', sa.String(length=64), nullable=False, comment='Chain ID'),
    sa.Column('seq', sa.BIGINT(), nullable=False, comment='Max seq at anchor time'),
    sa.Column('hash', sa.String(length=64), nullable=False, comment='Chain hash at that seq'),
    sa.Column('delete_at', sa.DateTime(), nullable=True),
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('is_delete', sa.Boolean(), nullable=True),
    sa.Column('created_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.Column('update_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('chain_id', 'seq', name='uk_anchor_chain_seq'),
    sa.UniqueConstraint('id')
    )
    op.create_index('idx_anchor_chain', 'audit_anchor', ['chain_id', 'seq'], unique=False)


def downgrade() -> None:
    op.drop_index('idx_anchor_chain', table_name='audit_anchor')
    op.drop_table('audit_anchor')
    op.drop_index('idx_audit_resource', table_name='audit_log')
    op.drop_index('idx_audit_user', table_name='audit_log')
    op.drop_index('idx_audit_time', table_name='audit_log')
    op.drop_index('idx_audit_chain', table_name='audit_log')
    op.drop_table('audit_log')
