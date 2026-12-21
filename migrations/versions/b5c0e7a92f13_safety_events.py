"""Content-safety events (no prompt or answer text)."""

from alembic import op
import sqlalchemy as sa

revision = "b5c0e7a92f13"
down_revision = "8d2e6b1c4a57"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "safety_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("request_id", sa.String(), nullable=False),
        sa.Column("company_id", sa.String(), nullable=False),
        sa.Column("subject", sa.String(), nullable=False),
        sa.Column("direction", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=True),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("keyword_version", sa.String(), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(["company_id"], ["companies.id"]),
        sa.ForeignKeyConstraint(["request_id"], ["requests.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("company_applications", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("trust_end_user", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    with op.batch_alter_table("safety_events", schema=None) as batch_op:
        batch_op.create_index("ix_safety_events_request_id", ["request_id"], unique=False)
        batch_op.create_index(
            "ix_safety_events_subject_time", ["subject", "created_at"], unique=False
        )


def downgrade():
    op.drop_table("safety_events")
    with op.batch_alter_table("company_applications", schema=None) as batch_op:
        batch_op.drop_column("trust_end_user")
