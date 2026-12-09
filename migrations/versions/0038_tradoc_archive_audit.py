"""Add archived_at/archived_by audit columns to tradoc_items.

Revision ID: 0038_tradoc_archive_audit
Revises: 0037_warno_opord_issued_by
Create Date: 2026-12-09
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0038_tradoc_archive_audit"
down_revision: Union[str, None] = "0037_warno_opord_issued_by"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("tradoc_items", sa.Column("archived_at", sa.DateTime(), nullable=True))
    op.add_column("tradoc_items", sa.Column("archived_by", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("tradoc_items", "archived_by")
    op.drop_column("tradoc_items", "archived_at")
