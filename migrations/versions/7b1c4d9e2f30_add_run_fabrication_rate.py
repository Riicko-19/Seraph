"""add runs.fabrication_rate

Phase 2 measures how often the extraction stage cites a quote that is not in
the source. `verify_evidence()` drops those rows; without a per-run number the
drop is invisible, and an extraction layer whose citation quality is silently
degrading looks identical to one that is working.

Revision ID: 7b1c4d9e2f30
Revises: 02cb4308f14a
Create Date: 2026-08-29

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '7b1c4d9e2f30'
down_revision: Union[str, Sequence[str], None] = '02cb4308f14a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('runs') as batch:
        batch.add_column(sa.Column('fabrication_rate', sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('runs') as batch:
        batch.drop_column('fabrication_rate')
