"""Structured per-customer session state for context resolution.

Revision ID: 0003_session_contexts
Revises: 0002_rag_vectors
"""
from alembic import op
import sqlalchemy as sa

revision = "0003_session_contexts"
down_revision = "0002_rag_vectors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "session_contexts",
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.customer_id"), primary_key=True),
        sa.Column("shop_id", sa.String(), sa.ForeignKey("shops.shop_id"), nullable=False, index=True),
        sa.Column("state", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("session_contexts")
