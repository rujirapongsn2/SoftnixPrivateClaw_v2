"""usage_records turn timings: setup, connector sync, model, tools, confirmation

duration_ms says how long the agent loop took, not why, and leaves out the wait
before the loop starts. Existing rows read 0, meaning "not measured".

Revision ID: a4d7c1e9b2f6
Revises: e6b3d9f1a7c4
Create Date: 2026-12-25 09:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a4d7c1e9b2f6'
down_revision: Union[str, None] = 'e6b3d9f1a7c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = ('setup_ms', 'connector_sync_ms', 'model_ms', 'tool_ms', 'confirm_ms')


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(
            'usage_records',
            sa.Column(name, sa.Integer(), nullable=False, server_default='0'),
        )


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column('usage_records', name)
