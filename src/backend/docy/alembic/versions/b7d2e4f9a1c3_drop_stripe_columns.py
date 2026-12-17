"""drop stripe columns from auth_user table

Revision ID: b7d2e4f9a1c3
Revises: a5f3c8d1e2b4
Create Date: 2026-11-03 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b7d2e4f9a1c3'
down_revision: Union[str, None] = 'a5f3c8d1e2b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('auth_user', schema=None) as batch_op:
        batch_op.drop_column('stripe_online')
        batch_op.drop_column('stripe_sandbox')


def downgrade() -> None:
    with op.batch_alter_table('auth_user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('stripe_online', sa.String(length=50), nullable=True))
        batch_op.add_column(sa.Column('stripe_sandbox', sa.String(length=50), nullable=True))
