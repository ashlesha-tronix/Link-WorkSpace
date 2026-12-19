"""Add legal_policies, user_policy_acceptances, and oauth_login_states policy columns

Revision ID: 034_legal_policies_and_acceptances
Revises: 033_invitation_email_verification_provenance
Create Date: 2026-12-19
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "034_legal_policies_and_acceptances"
down_revision: Union[str, tuple[str, ...], None] = "033_invitation_email_verification_provenance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect = bind.dialect.name

    if inspector.has_table("oauth_login_states"):
        oauth_cols = {c["name"] for c in inspector.get_columns("oauth_login_states")}
        if "accepted_terms_policy_id" not in oauth_cols:
            op.add_column(
                "oauth_login_states",
                sa.Column("accepted_terms_policy_id", sa.String(length=36), nullable=True),
            )
        if "accepted_privacy_policy_id" not in oauth_cols:
            op.add_column(
                "oauth_login_states",
                sa.Column("accepted_privacy_policy_id", sa.String(length=36), nullable=True),
            )

    if not inspector.has_table("legal_policies"):
        op.create_table(
            "legal_policies",
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column("policy_type", sa.String(length=32), nullable=False),
            sa.Column("version", sa.String(length=32), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("effective_date", sa.Date(), nullable=False),
            sa.Column("company_name", sa.String(length=255), nullable=False),
            sa.Column("governing_law", sa.String(length=255), nullable=True),
            sa.Column("jurisdiction", sa.String(length=255), nullable=True),
            sa.Column("contact_email", sa.String(length=255), nullable=False),
            sa.Column("content_snapshot", sa.Text(), nullable=False),
            sa.Column("content_hash", sa.String(length=64), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("requires_reacceptance", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("approved_by", sa.String(length=255), nullable=False),
            sa.Column("approval_reference", sa.String(length=255), nullable=False),
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()") if dialect == "postgresql" else sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.UniqueConstraint("policy_type", "version", name="uq_legal_policies_type_version"),
            sa.CheckConstraint("policy_type IN ('terms', 'privacy')", name="ck_legal_policies_type"),
        )
        op.create_index("ix_legal_policies_type_active", "legal_policies", ["policy_type", "is_active"])
        op.create_index(
            "uq_legal_policies_active_type",
            "legal_policies",
            ["policy_type"],
            unique=True,
            postgresql_where=sa.text("is_active = true"),
            sqlite_where=sa.text("is_active = 1"),
        )

    if not inspector.has_table("user_policy_acceptances"):
        op.create_table(
            "user_policy_acceptances",
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column(
                "user_id",
                sa.String(length=36),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "policy_id",
                sa.String(length=36),
                sa.ForeignKey("legal_policies.id", ondelete="RESTRICT"),
                nullable=False,
            ),
            sa.Column("policy_type", sa.String(length=32), nullable=False),
            sa.Column("policy_version", sa.String(length=32), nullable=False),
            sa.Column("acceptance_source", sa.String(length=64), nullable=False),
            sa.Column(
                "accepted_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()") if dialect == "postgresql" else sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.UniqueConstraint("user_id", "policy_id", name="uq_user_policy_acceptances_user_policy"),
            sa.CheckConstraint("policy_type IN ('terms', 'privacy')", name="ck_user_policy_acceptances_type"),
        )
        op.create_index("ix_user_policy_acceptances_user_id", "user_policy_acceptances", ["user_id"])
        op.create_index("ix_user_policy_acceptances_policy_id", "user_policy_acceptances", ["policy_id"])
        op.create_index(
            "ix_user_policy_acceptances_user_type",
            "user_policy_acceptances",
            ["user_id", "policy_type"],
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("user_policy_acceptances"):
        idx_names = {idx["name"] for idx in inspector.get_indexes("user_policy_acceptances")}
        for idx_name in (
            "ix_user_policy_acceptances_user_type",
            "ix_user_policy_acceptances_policy_id",
            "ix_user_policy_acceptances_user_id",
        ):
            if idx_name in idx_names:
                op.drop_index(idx_name, table_name="user_policy_acceptances")
        op.drop_table("user_policy_acceptances")

    if inspector.has_table("legal_policies"):
        idx_names = {idx["name"] for idx in inspector.get_indexes("legal_policies")}
        for idx_name in ("uq_legal_policies_active_type", "ix_legal_policies_type_active"):
            if idx_name in idx_names:
                op.drop_index(idx_name, table_name="legal_policies")
        op.drop_table("legal_policies")

    if inspector.has_table("oauth_login_states"):
        oauth_cols = {c["name"] for c in inspector.get_columns("oauth_login_states")}
        if "accepted_privacy_policy_id" in oauth_cols:
            op.drop_column("oauth_login_states", "accepted_privacy_policy_id")
        if "accepted_terms_policy_id" in oauth_cols:
            op.drop_column("oauth_login_states", "accepted_terms_policy_id")
