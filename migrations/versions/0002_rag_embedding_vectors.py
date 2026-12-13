"""Persistent dense-RAG vectors keyed by model identity and chunk text hash.

Revision ID: 0002_rag_vectors
Revises: 0001_phase2
"""
from alembic import op
import sqlalchemy as sa

revision = "0002_rag_vectors"
down_revision = "0001_phase2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rag_embedding_vectors",
        sa.Column("model", sa.String(240), primary_key=True),
        sa.Column("text_hash", sa.String(64), primary_key=True),
        sa.Column("dimension", sa.Integer(), nullable=False),
        sa.Column("vector", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("rag_embedding_vectors")
