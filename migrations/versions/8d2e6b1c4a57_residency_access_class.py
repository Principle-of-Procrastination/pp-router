"""Company residency and country; model access class and permitted countries."""

from alembic import op
import sqlalchemy as sa

revision = "8d2e6b1c4a57"
down_revision = "3f1a9c2d7e40"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("companies", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("residency", sa.String(), nullable=False, server_default="cn_only")
        )
        batch_op.add_column(sa.Column("country", sa.String(), nullable=False, server_default="CN"))
    with op.batch_alter_table("models", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("access_class", sa.String(), nullable=False, server_default="D")
        )
        batch_op.add_column(
            sa.Column(
                "permitted_countries",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'[\"*\"]'"),
            )
        )


def downgrade():
    with op.batch_alter_table("models", schema=None) as batch_op:
        batch_op.drop_column("permitted_countries")
        batch_op.drop_column("access_class")
    with op.batch_alter_table("companies", schema=None) as batch_op:
        batch_op.drop_column("country")
        batch_op.drop_column("residency")
