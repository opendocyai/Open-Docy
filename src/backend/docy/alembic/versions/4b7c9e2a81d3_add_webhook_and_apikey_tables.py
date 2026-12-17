"""add webhook and apikey tables

Revision ID: 4b7c9e2a81d3
Revises: f5a21ced2bd3
Create Date: 2026-08-31 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import docy


# revision identifiers, used by Alembic.
revision: str = '4b7c9e2a81d3'
down_revision: Union[str, None] = '2ff237b34465'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # webhooks: aligned with the old revision 1dc2b7a17ee7 (+8373d333a808 adds description)
    op.create_table('webhooks',
    sa.Column('endpoint', sa.String(length=300), nullable=False, comment='Endpoint registered by the user for task status/result push.'),
    sa.Column('signature', sa.String(length=500), nullable=False, comment='Random verification signature generated when creating the webhook'),
    sa.Column('creator', sa.String(length=64), nullable=False, comment='ID of the user who created the webhook'),
    sa.Column('status', sa.Enum('active', 'inactive', name='webhookstatus'), nullable=False, comment='Whether enabled'),
    sa.Column('max_retries', sa.Integer(), nullable=False, comment='Max retry count'),
    sa.Column('last_triggered_at', docy.core.fields.UTCDateTime(), nullable=True),
    sa.Column('description', sa.String(length=500), nullable=True, comment='Webhook description'),
    sa.Column('delete_at', sa.DateTime(), nullable=True),
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('is_delete', sa.Boolean(), nullable=True),
    sa.Column('created_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.Column('update_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id')
    )
    op.create_index('idx_webhooks_creator', 'webhooks', ['creator'], unique=False)
    op.create_index('idx_webhooks_endpoint', 'webhooks', ['endpoint'], unique=False)
    op.create_index('idx_webhooks_status', 'webhooks', ['status'], unique=False)

    # api_key: aligned with the old revision a290d3b7348b
    op.create_table('api_key',
    sa.Column('name', sa.String(length=100), nullable=True),
    sa.Column('last_used_at', docy.core.fields.UTCDateTime(), nullable=True),
    sa.Column('total_uses', sa.Integer(), nullable=True),
    sa.Column('is_active', sa.Boolean(), nullable=True),
    sa.Column('api_key', sa.String(length=200), nullable=True),
    sa.Column('user_id', sa.String(length=64), nullable=True),
    sa.Column('delete_at', sa.DateTime(), nullable=True),
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('is_delete', sa.Boolean(), nullable=True),
    sa.Column('created_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.Column('update_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id')
    )
    op.create_index(op.f('ix_api_key_api_key'), 'api_key', ['api_key'], unique=True)


def downgrade() -> None:
    op.drop_index(op.f('ix_api_key_api_key'), table_name='api_key')
    op.drop_table('api_key')
    op.drop_index('idx_webhooks_status', table_name='webhooks')
    op.drop_index('idx_webhooks_endpoint', table_name='webhooks')
    op.drop_index('idx_webhooks_creator', table_name='webhooks')
    op.drop_table('webhooks')
