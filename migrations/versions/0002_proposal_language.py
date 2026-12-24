"""proposal language"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("proposals", sa.Column("language", sa.Text(), server_default="en", nullable=False))
    op.create_check_constraint(
        op.f("ck_proposals_language"), "proposals", "language IN ('en', 'hi', 'hinglish')"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_proposals_language"), "proposals", type_="check")
    op.drop_column("proposals", "language")
