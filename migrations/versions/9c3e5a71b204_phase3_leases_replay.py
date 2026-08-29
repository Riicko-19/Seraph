"""dead_letters replay context + work_items uniqueness

Two changes, both needed before Phase 3's machinery is correct:

* `dead_letters` gains `source_id`, `fault` and `replayed_at`. Replay needs to
  know WHAT to re-run; `payload_ref` held a URL for ingest failures and a
  snapshot id for extraction failures, so it identified neither reliably.

* `work_items` gains `UNIQUE(run_id, source_id, stage)`. `checkpoint()` and
  `claim()` are read-modify-write; with a second worker both reads miss and
  both insert, and the stage runs twice. NULL run_ids stay distinct under
  SQLite's unique semantics, which is what lets a replayed item coexist with
  the finished run's row.

Revision ID: 9c3e5a71b204
Revises: 7b1c4d9e2f30
Create Date: 2026-08-29

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '9c3e5a71b204'
down_revision: Union[str, Sequence[str], None] = '7b1c4d9e2f30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('dead_letters') as batch:
        batch.add_column(sa.Column('source_id', sa.String(64), nullable=True))
        batch.add_column(sa.Column('fault', sa.String(16), nullable=True))
        batch.add_column(sa.Column('replayed_at', sa.DateTime(), nullable=True))
        batch.create_index('ix_dead_letters_source_id', ['source_id'])

    with op.batch_alter_table('work_items') as batch:
        batch.create_unique_constraint(
            'uq_work_items_run_source_stage', ['run_id', 'source_id', 'stage']
        )


def downgrade() -> None:
    with op.batch_alter_table('work_items') as batch:
        batch.drop_constraint('uq_work_items_run_source_stage', type_='unique')

    with op.batch_alter_table('dead_letters') as batch:
        batch.drop_index('ix_dead_letters_source_id')
        batch.drop_column('replayed_at')
        batch.drop_column('fault')
        batch.drop_column('source_id')
