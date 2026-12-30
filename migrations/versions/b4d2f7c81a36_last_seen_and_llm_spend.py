"""snapshots.last_seen_at + llm_spend

* `snapshots.last_seen_at` lets a page that reverts to an earlier version make
  that version current again. Without it the superseded row stays newest and the
  source reports a change on every run.

* `llm_spend` holds model spend per UTC day, so the daily ceiling survives the
  end of a run.

Revision ID: b4d2f7c81a36
Revises: 9c3e5a71b204
Create Date: 2026-12-30

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import seraphs.db  # UtcDateTime

revision: str = 'b4d2f7c81a36'
down_revision: Union[str, Sequence[str], None] = '9c3e5a71b204'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('snapshots') as batch:
        batch.add_column(sa.Column('last_seen_at', seraphs.db.UtcDateTime(), nullable=True))
    op.create_table(
        'llm_spend',
        sa.Column('day', sa.String(10), primary_key=True),
        sa.Column('usd', sa.Float(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table('llm_spend')
    with op.batch_alter_table('snapshots') as batch:
        batch.drop_column('last_seen_at')
