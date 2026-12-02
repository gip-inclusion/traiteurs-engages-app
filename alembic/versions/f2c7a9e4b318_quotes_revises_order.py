from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "f2c7a9e4b318"
down_revision: Union[str, Sequence[str], None] = "e8b2d6f4a913"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "quotes",
        sa.Column("revises_order_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_quotes_revises_order_id",
        "quotes",
        "orders",
        ["revises_order_id"],
        ["id"],
    )
    op.create_index("ix_quotes_revises_order_id", "quotes", ["revises_order_id"])


def downgrade() -> None:
    op.drop_index("ix_quotes_revises_order_id", table_name="quotes")
    op.drop_constraint("fk_quotes_revises_order_id", "quotes", type_="foreignkey")
    op.drop_column("quotes", "revises_order_id")
