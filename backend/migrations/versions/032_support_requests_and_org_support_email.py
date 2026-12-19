"""Add organizations.support_email and support_requests routing/delivery tracking columns

Revision ID: 032_support_requests_and_org_support_email
Revises: 031_ticket_ack_work_start_and_history
Create Date: 2026-12-18
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "032_support_requests_and_org_support_email"
down_revision: Union[str, tuple[str, ...], None] = "031_ticket_ack_work_start_and_history"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("organizations"):
        org_cols = {c["name"] for c in inspector.get_columns("organizations")}
        if "support_email" not in org_cols:
            op.add_column(
                "organizations",
                sa.Column("support_email", sa.String(length=255), nullable=True),
            )

    if inspector.has_table("support_requests"):
        sr_cols = {c["name"] for c in inspector.get_columns("support_requests")}
        sr_indexes = {idx["name"] for idx in inspector.get_indexes("support_requests")}
        sr_uniques = {uc.get("name") for uc in inspector.get_unique_constraints("support_requests") if uc.get("name")}

        def _add_col(name: str, col: sa.Column) -> None:
            if name not in sr_cols:
                op.add_column("support_requests", col)

        _add_col("reference_code", sa.Column("reference_code", sa.String(length=32), nullable=True))
        _add_col(
            "support_type",
            sa.Column("support_type", sa.String(length=32), nullable=False, server_default="technical"),
        )
        _add_col("recipient_email", sa.Column("recipient_email", sa.String(length=255), nullable=True))
        _add_col(
            "recipient_delivery_state",
            sa.Column("recipient_delivery_state", sa.String(length=32), nullable=False, server_default="queued"),
        )
        _add_col("recipient_message_id", sa.Column("recipient_message_id", sa.String(length=255), nullable=True))
        _add_col(
            "recipient_delivery_attempts",
            sa.Column("recipient_delivery_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )
        _add_col("recipient_last_error", sa.Column("recipient_last_error", sa.String(length=255), nullable=True))
        _add_col(
            "requester_delivery_state",
            sa.Column("requester_delivery_state", sa.String(length=32), nullable=False, server_default="queued"),
        )
        _add_col("requester_message_id", sa.Column("requester_message_id", sa.String(length=255), nullable=True))
        _add_col(
            "requester_delivery_attempts",
            sa.Column("requester_delivery_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        )
        _add_col("requester_last_error", sa.Column("requester_last_error", sa.String(length=255), nullable=True))
        _add_col("next_retry_at", sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True))
        _add_col("client_request_key", sa.Column("client_request_key", sa.String(length=64), nullable=True))
        _add_col("updated_at", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))

        if "ix_support_requests_reference_code" not in sr_indexes:
            op.create_index(
                "ix_support_requests_reference_code",
                "support_requests",
                ["reference_code"],
                unique=True,
            )
        if "ix_support_requests_next_retry_at" not in sr_indexes:
            op.create_index(
                "ix_support_requests_next_retry_at",
                "support_requests",
                ["next_retry_at"],
            )
        if (
            "uq_support_requests_user_client_key" not in sr_uniques
            and "uq_support_requests_user_client_key" not in sr_indexes
        ):
            op.create_index(
                "uq_support_requests_user_client_key",
                "support_requests",
                ["user_id", "client_request_key"],
                unique=True,
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name

    if inspector.has_table("support_requests"):
        sr_cols = {c["name"] for c in inspector.get_columns("support_requests")}
        sr_indexes = {idx["name"] for idx in inspector.get_indexes("support_requests")}
        sr_uniques = {uc.get("name") for uc in inspector.get_unique_constraints("support_requests") if uc.get("name")}

        if "uq_support_requests_user_client_key" in sr_uniques and dialect != "sqlite":
            op.drop_constraint("uq_support_requests_user_client_key", "support_requests", type_="unique")
        elif "uq_support_requests_user_client_key" in sr_indexes:
            op.drop_index("uq_support_requests_user_client_key", table_name="support_requests")

        if "ix_support_requests_next_retry_at" in sr_indexes:
            op.drop_index("ix_support_requests_next_retry_at", table_name="support_requests")
        if "ix_support_requests_reference_code" in sr_indexes:
            op.drop_index("ix_support_requests_reference_code", table_name="support_requests")

        drop_cols = [
            "updated_at",
            "client_request_key",
            "next_retry_at",
            "requester_last_error",
            "requester_delivery_attempts",
            "requester_message_id",
            "requester_delivery_state",
            "recipient_last_error",
            "recipient_delivery_attempts",
            "recipient_message_id",
            "recipient_delivery_state",
            "recipient_email",
            "support_type",
            "reference_code",
        ]
        existing_drop = [c for c in drop_cols if c in sr_cols]
        if existing_drop:
            if dialect == "postgresql":
                for col_name in existing_drop:
                    op.drop_column("support_requests", col_name)
            else:
                with op.batch_alter_table("support_requests") as batch_op:
                    for col_name in existing_drop:
                        batch_op.drop_column(col_name)

    if inspector.has_table("organizations"):
        org_cols = {c["name"] for c in inspector.get_columns("organizations")}
        if "support_email" in org_cols:
            if dialect == "postgresql":
                op.drop_column("organizations", "support_email")
            else:
                with op.batch_alter_table("organizations") as batch_op:
                    batch_op.drop_column("support_email")
