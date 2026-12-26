"""Short-lived, caller-scoped Gemini function call signatures."""

from alembic import op
import sqlalchemy as sa

revision = "f4013c293e9b"
down_revision = "b5c0e7a92f13"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "gemini_tool_signatures",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
    )
    op.create_index(
        "ix_gemini_tool_signatures_expires_at", "gemini_tool_signatures", ["expires_at"]
    )
    op.execute("UPDATE models SET tools = TRUE WHERE id='gemini-4-neon' AND provider='gemini'")


def downgrade():
    op.execute("UPDATE models SET tools = FALSE WHERE id='gemini-4-neon' AND provider='gemini'")
    op.drop_table("gemini_tool_signatures")
