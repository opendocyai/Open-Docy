"""add api_key_hash column to api_key table

Revision ID: a5f3c8d1e2b4
Revises: 9c3e7a21f8b4
Create Date: 2026-11-03 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'a5f3c8d1e2b4'
down_revision: Union[str, None] = '9c3e7a21f8b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('api_key', schema=None) as batch_op:
        batch_op.add_column(sa.Column('api_key_hash', sa.String(length=64), nullable=True))
        batch_op.create_index('idx_api_key_hash', ['api_key_hash'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('api_key', schema=None) as batch_op:
        batch_op.drop_index('idx_api_key_hash')
        batch_op.drop_column('api_key_hash')
