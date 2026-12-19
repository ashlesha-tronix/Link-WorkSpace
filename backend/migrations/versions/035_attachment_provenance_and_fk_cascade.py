"""Add attachment_scope provenance and ON DELETE CASCADE on comment FKs

Revision ID: 035_attachment_provenance_and_fk_cascade
Revises: 034_legal_policies_and_acceptances
Create Date: 2026-12-19 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "035_attachment_provenance_and_fk_cascade"
down_revision: Union[str, Sequence[str], None] = "034_legal_policies_and_acceptances"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_SQLITE_NAMING_CONVENTION = {
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
}


def _replace_comment_fks(ondelete: str) -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_fks = inspector.get_foreign_keys("ticket_attachments")
    target_cols = {
        "comment_id": ("ticket_comments", "fk_ticket_attachments_comment_id_ticket_comments"),
        "discussion_comment_id": (
            "discussion_comments",
            "fk_ticket_attachments_discussion_comment_id_discussion_comments",
        ),
    }

    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(
            "ticket_attachments",
            recreate="always",
            naming_convention=_SQLITE_NAMING_CONVENTION,
        ) as batch_op:
            for col, (ref_table, conv_name) in target_cols.items():
                matched_names = [
                    fk["name"]
                    for fk in existing_fks
                    if fk.get("constrained_columns") == [col] and fk.get("name")
                ]
                drop_names = matched_names if matched_names else [conv_name]
                for fk_name in drop_names:
                    try:
                        batch_op.drop_constraint(fk_name, type_="foreignkey")
                    except ValueError:
                        pass
                batch_op.create_foreign_key(
                    f"ticket_attachments_{col}_fkey",
                    ref_table,
                    [col],
                    ["id"],
                    ondelete=ondelete,
                )
        return

    for col, (ref_table, _conv_name) in target_cols.items():
        for fk in existing_fks:
            if fk.get("constrained_columns") == [col] and fk.get("name"):
                op.drop_constraint(fk["name"], "ticket_attachments", type_="foreignkey")
        op.create_foreign_key(
            f"ticket_attachments_{col}_fkey",
            "ticket_attachments",
            ref_table,
            [col],
            ["id"],
            ondelete=ondelete,
        )


def upgrade() -> None:
    op.add_column(
        "ticket_attachments",
        sa.Column(
            "attachment_scope",
            sa.String(length=40),
            nullable=True,
            server_default=sa.text("'legacy_unverified'"),
        ),
    )

    # Reliable provenance backfill based solely on intact database relationships.
    # Rows with ticket_id IS NOT NULL AND comment_id IS NULL (or dangling FKs) remain
    # in the fail-closed 'legacy_unverified' review state.
    op.execute(
        sa.text(
            """
            UPDATE ticket_attachments
            SET attachment_scope = CASE
                WHEN ticket_id IS NULL AND discussion_id IS NULL THEN 'pending_discussion'
                WHEN discussion_id IS NOT NULL AND ticket_id IS NULL AND discussion_comment_id IS NULL THEN 'discussion_post'
                WHEN discussion_id IS NOT NULL AND ticket_id IS NULL AND discussion_comment_id IS NOT NULL
                     AND EXISTS (
                         SELECT 1 FROM discussion_comments dc
                         WHERE dc.id = ticket_attachments.discussion_comment_id
                     ) THEN 'discussion_reply'
                WHEN ticket_id IS NOT NULL AND discussion_id IS NULL AND comment_id IS NOT NULL
                     AND EXISTS (
                         SELECT 1 FROM ticket_comments tc
                         WHERE tc.id = ticket_attachments.comment_id AND tc.is_internal = TRUE
                     ) THEN 'ticket_comment_internal'
                WHEN ticket_id IS NOT NULL AND discussion_id IS NULL AND comment_id IS NOT NULL
                     AND EXISTS (
                         SELECT 1 FROM ticket_comments tc
                         WHERE tc.id = ticket_attachments.comment_id AND tc.is_internal = FALSE
                     ) THEN 'ticket_comment_public'
                ELSE 'legacy_unverified'
            END
            """
        )
    )

    # Clean up any historically dangling comment FKs (already tagged 'legacy_unverified')
    # so creating ON DELETE CASCADE constraints cannot fail on orphaned references.
    op.execute(
        sa.text(
            """
            UPDATE ticket_attachments
            SET comment_id = NULL
            WHERE comment_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM ticket_comments tc WHERE tc.id = ticket_attachments.comment_id
              )
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE ticket_attachments
            SET discussion_comment_id = NULL
            WHERE discussion_comment_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM discussion_comments dc WHERE dc.id = ticket_attachments.discussion_comment_id
              )
            """
        )
    )

    # Set NOT NULL once backfilled.
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("ticket_attachments", recreate="always") as batch_op:
            batch_op.alter_column(
                "attachment_scope",
                existing_type=sa.String(length=40),
                nullable=False,
                existing_server_default=sa.text("'legacy_unverified'"),
            )
    else:
        op.alter_column(
            "ticket_attachments",
            "attachment_scope",
            existing_type=sa.String(length=40),
            nullable=False,
            existing_server_default=sa.text("'legacy_unverified'"),
        )

    op.create_index(
        "ix_ticket_attachments_scope",
        "ticket_attachments",
        ["attachment_scope"],
        unique=False,
    )

    _replace_comment_fks(ondelete="CASCADE")


def downgrade() -> None:
    _replace_comment_fks(ondelete="SET NULL")
    op.drop_index("ix_ticket_attachments_scope", table_name="ticket_attachments")
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("ticket_attachments", recreate="always") as batch_op:
            batch_op.drop_column("attachment_scope")
    else:
        op.drop_column("ticket_attachments", "attachment_scope")
