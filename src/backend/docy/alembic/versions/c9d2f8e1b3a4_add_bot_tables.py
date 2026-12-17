"""add bot tables (bot_session / bot_message / bot_message_log)

Revision ID: c9d2f8e1b3a4
Revises: 7adfb250a1bb
Create Date: 2026-09-03 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
import docy

# revision identifiers, used by Alembic.
revision: str = 'c9d2f8e1b3a4'
down_revision: Union[str, None] = '7adfb250a1bb'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # bot_session: aligned with the old revision 68abd82162d8 (+c3535b5976fa space_id;
    # the later session_type/attachments/agent_id have no old migration and follow the
    # old model definition)
    op.create_table('bot_session',
    sa.Column('session', sa.String(length=256), nullable=True, comment='Token after user login'),
    sa.Column('title', sa.String(length=64), nullable=True, comment='Title'),
    sa.Column('status', sa.Integer(), nullable=True, comment='Status'),
    sa.Column('user_id', sa.String(length=64), nullable=True),
    sa.Column('last_use_time', docy.core.fields.UTCDateTime(), nullable=True, comment='Last used time'),
    sa.Column('space_id', sa.String(length=64), nullable=True, comment='Workspace id'),
    sa.Column('session_type', sa.String(length=64), nullable=True, comment='Session type'),
    sa.Column('attachments', sa.JSON(), nullable=True, comment='Cumulative attachment list of the session [{name, key, uploaded_this_turn}]'),
    sa.Column('agent_id', sa.String(length=64), nullable=True, comment='Associated agent id'),
    sa.Column('delete_at', sa.DateTime(), nullable=True),
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('is_delete', sa.Boolean(), nullable=True),
    sa.Column('created_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.Column('update_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['auth_user.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id')
    )
    op.create_table('bot_message',
    sa.Column('content', sa.Text(length=1024), nullable=True, comment='User question message'),
    sa.Column('response', sa.Text(length=1024), nullable=True, comment='Response message'),
    sa.Column('user_id', sa.String(length=64), nullable=True),
    sa.Column('query_time', docy.core.fields.UTCDateTime(), nullable=True, comment='Query time'),
    sa.Column('timespent', sa.Integer(), nullable=True, comment='Time spent'),
    sa.Column('respond_time', docy.core.fields.UTCDateTime(), nullable=True, comment='Response time'),
    sa.Column('session_id', sa.String(length=64), nullable=True),
    sa.Column('bot_org_json', sa.JSON(), nullable=True),
    sa.Column('attachments', sa.JSON(), nullable=True, comment='Files sent with this message [{name, key}]'),
    sa.Column('is_valid', sa.Boolean(), nullable=True),
    sa.Column('run_id', sa.String(length=128), nullable=True),
    sa.Column('like', sa.Boolean(), nullable=True),
    sa.Column('feedback', sa.Text(length=1024), nullable=True),
    sa.Column('is_harmful', sa.Boolean(), nullable=True),
    sa.Column('is_true', sa.Boolean(), nullable=True),
    sa.Column('is_helpful', sa.Boolean(), nullable=True),
    sa.Column('is_progress', sa.Boolean(), server_default=sa.text('true'), nullable=True),
    sa.Column('delete_at', sa.DateTime(), nullable=True),
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('is_delete', sa.Boolean(), nullable=True),
    sa.Column('created_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.Column('update_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.ForeignKeyConstraint(['session_id'], ['bot_session.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id')
    )
    op.create_table('bot_message_log',
    sa.Column('content', sa.Text(), nullable=True, comment='Input message content'),
    sa.Column('response', sa.Text(), nullable=True, comment='Returned message content'),
    sa.Column('user_id', sa.String(length=64), nullable=True),
    sa.Column('space_id', sa.String(length=64), nullable=True),
    sa.Column('timespent', sa.Integer(), nullable=True, comment='Time spent (s)'),
    sa.Column('respond_time', docy.core.fields.UTCDateTime(), nullable=True, comment='Response time'),
    sa.Column('message_id', sa.String(length=64), nullable=False, comment='message id'),
    sa.Column('session_id', sa.String(length=64), nullable=False, comment='session id'),
    sa.Column('kind', sa.String(length=64), nullable=True, comment='Message kind'),
    sa.Column('extra', sa.JSON(), nullable=True),
    sa.Column('delete_at', sa.DateTime(), nullable=True),
    sa.Column('id', sa.String(length=64), nullable=False),
    sa.Column('is_delete', sa.Boolean(), nullable=True),
    sa.Column('created_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.Column('update_at', docy.core.fields.UTCDateTime(), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id')
    )


def downgrade() -> None:
    op.drop_table('bot_message_log')
    op.drop_table('bot_message')
    op.drop_table('bot_session')
