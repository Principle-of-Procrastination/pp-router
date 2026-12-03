"""Public model aliases and per-grant alias access."""

from alembic import op
import sqlalchemy as sa

revision = "3f1a9c2d7e40"
down_revision = "c7218f4b0ad6"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "aliases",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("deployments", sa.JSON(), nullable=False),
        sa.Column("identity_prompt", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("company_applications", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "allowed_aliases", sa.JSON(), nullable=False, server_default=sa.text("'[]'")
            )
        )
        batch_op.add_column(
            sa.Column(
                "expose_raw_models", sa.Boolean(), nullable=False, server_default=sa.true()
            )
        )


def downgrade():
    with op.batch_alter_table("company_applications", schema=None) as batch_op:
        batch_op.drop_column("expose_raw_models")
        batch_op.drop_column("allowed_aliases")
    op.drop_table("aliases")
