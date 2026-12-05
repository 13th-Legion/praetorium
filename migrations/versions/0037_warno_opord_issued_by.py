"""Track WARNO/OPORD issuers (add warno_issued_by, opord_issued_by to events).

Revision ID: 0037_warno_opord_issued_by
Revises: 0036_documents
Create Date: 2026-12-05
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0037_warno_opord_issued_by"
down_revision: Union[str, None] = "0036_documents"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("events", sa.Column("warno_issued_by", sa.String(64), nullable=True))
    op.add_column("events", sa.Column("opord_issued_by", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("events", "opord_issued_by")
    op.drop_column("events", "warno_issued_by")
