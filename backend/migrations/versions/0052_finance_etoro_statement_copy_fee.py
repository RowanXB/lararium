"""eToro statements: Account Summary's "Copy Fee" label.

eToro's statements now list a "Copy Fee" figure in Account Summary, which Lararium flagged as
an unknown label. It is typed like the other figures: `copy_fee` (numeric, column B) and
`copy_fee_2` (text, column C), as etoro/fields.py names them (SUMMARY_KINDS).

Revision ID: 0052
Revises: 0051
Create Date: 2026-12-02
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0052"
down_revision: str | None = "0051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE finance.etoro_statements
          ADD COLUMN copy_fee numeric,
          ADD COLUMN copy_fee_2 text
        """
    )


def downgrade() -> None:
    op.execute("ALTER TABLE finance.etoro_statements DROP COLUMN copy_fee, DROP COLUMN copy_fee_2")
