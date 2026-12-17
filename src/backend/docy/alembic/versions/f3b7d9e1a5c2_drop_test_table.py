"""drop test table

Revision ID: f3b7d9e1a5c2
Revises: e4c8a1f6b3d0
Create Date: 2026-11-03 13:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
import docy
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f3b7d9e1a5c2'
down_revision: Union[str, None] = 'e4c8a1f6b3d0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_table('test')


def downgrade() -> None:
    op.create_table('test',
    sa.Column('content', sa.String(length=150), nullable=True),
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('is_delete', sa.Boolean(), nullable=True),
    sa.Column('created_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.Column('update_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id')
    )
