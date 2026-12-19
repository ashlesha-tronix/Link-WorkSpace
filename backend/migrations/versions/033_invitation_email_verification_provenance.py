"""Add invitation delivery provenance columns for safe email verification on acceptance

Revision ID: 033_invitation_email_verification_provenance
Revises: 032_support_requests_and_org_support_email
Create Date: 2026-12-18
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "033_invitation_email_verification_provenance"
down_revision: Union[str, tuple[str, ...], None] = "032_support_requests_and_org_support_email"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("user_invitations"):
        inv_cols = {c["name"] for c in inspector.get_columns("user_invitations")}
        if "delivery_channel" not in inv_cols:
            op.add_column(
                "user_invitations",
                sa.Column("delivery_channel", sa.String(length=32), nullable=True),
            )
        if "verifies_email_on_accept" not in inv_cols:
            op.add_column(
                "user_invitations",
                sa.Column(
                    "verifies_email_on_accept",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.text("false"),
                ),
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("user_invitations"):
        inv_cols = {c["name"] for c in inspector.get_columns("user_invitations")}
        if "verifies_email_on_accept" in inv_cols:
            op.drop_column("user_invitations", "verifies_email_on_accept")
        if "delivery_channel" in inv_cols:
            op.drop_column("user_invitations", "delivery_channel")
