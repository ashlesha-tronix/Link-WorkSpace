"""
Unified Central Files Library Service (ENH-003).

Aggregates authorized files across:
- Project files & external links (`project_files`)
- Task attachments (`task_attachments`)
- Ticket attachments, ticket comments/replies & ticket handoffs (`ticket_attachments`)
- Discussion post & reply attachments (`ticket_attachments`)

Uses SQL-level UNION ALL filtering, pagination, sorting, and aggregation so
no unlinked/orphaned/detached records, raw storage keys, or unauthorized
cross-tenant/restricted/internal-comment files can be listed or counted.
"""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException, status
from sqlalchemy import String, and_, case, cast, exists, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import (
    Discussion,
    DiscussionComment,
    Project,
    ProjectFile,
    ProjectMember,
    Task,
    TaskAttachment,
    Ticket,
    TicketAttachment,
    TicketComment,
    TicketHandoff,
    User,
)
from backend.app.services.membership_auth import get_user_org_role_sync, normalize_org_role
from backend.app.services.project_auth import (
    accessible_project_filter,
    is_restricted_project,
)
from backend.app.services.storage_service import (
    StorageError,
    build_binary_response,
    build_project_file_key,
    resolve_safe_inline_preview_media_type,
    storage_service,
    validate_object_key,
)
from backend.app.utils.address_builder import refresh_avatar_url

SOURCE_LABELS: Dict[str, str] = {
    "project_file": "Project File",
    "external_link": "External Link",
    "task_attachment": "Task Attachment",
    "ticket_attachment": "Ticket Attachment",
    "ticket_comment": "Ticket Comment",
    "ticket_handoff": "Ticket Handoff",
    "discussion_post": "Discussion Post",
    "discussion_reply": "Discussion Reply",
}

VALID_SOURCE_PREFIXES: Set[str] = set(SOURCE_LABELS.keys())
VALID_SOURCE_GROUPS: Set[str] = {"project_file", "task", "ticket", "discussion"}

_MEDIA_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".log")
_SCHEMA_EXTS = (".json", ".yaml", ".yml", ".pcap", ".sql")
_ARCHIVE_EXTS = (".zip", ".tar", ".gz", ".7z")
_DESIGN_EXTS = (".fig", ".sketch", ".xd")


def _format_bytes(num_bytes: int) -> str:
    if not num_bytes or num_bytes <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(num_bytes)
    idx = 0
    while size >= 1024 and idx < len(units) - 1:
        size /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(size)} B"
    return f"{size:.1f} {units[idx]}"


def parse_central_file_uid(uid: str) -> Tuple[str, str]:
    """Parse and validate a source-qualified identifier `<source_kind>:<raw_id>`."""
    raw = (uid or "").strip()
    if ":" not in raw:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file identifier")
    prefix, record_id = raw.split(":", 1)
    prefix = prefix.strip().lower()
    record_id = record_id.strip()
    if (
        prefix not in VALID_SOURCE_PREFIXES
        or not record_id
        or len(record_id) > 64
        or "/" in record_id
        or "\\" in record_id
        or ".." in record_id
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file identifier")
    return prefix, record_id


def _sql_category_from_name(name_col, stored_type_col=None):
    lowered = func.lower(func.coalesce(name_col, ""))
    ext_cat = case(
        (or_(*[lowered.like(f"%{ext}") for ext in _MEDIA_EXTS]), literal("media")),
        (or_(*[lowered.like(f"%{ext}") for ext in _SCHEMA_EXTS]), literal("schema")),
        (or_(*[lowered.like(f"%{ext}") for ext in _ARCHIVE_EXTS]), literal("archive")),
        (or_(*[lowered.like(f"%{ext}") for ext in _DESIGN_EXTS]), literal("design")),
        else_=literal("document"),
    )
    if stored_type_col is not None:
        norm_stored = func.lower(func.trim(func.coalesce(stored_type_col, "")))
        return case(
            (norm_stored.in_(("document", "design", "schema", "media", "archive")), norm_stored),
            else_=ext_cat,
        )
    return ext_cat


def _build_resource_path(resource_type: str, resource_id: Optional[str]) -> str:
    if not resource_id:
        return "/workspace/files"
    if resource_type == "project":
        return f"/workspace/projects/{resource_id}/files"
    if resource_type == "task":
        return f"/workspace/tasks?task_id={resource_id}"
    if resource_type == "ticket":
        return f"/workspace/tickets/{resource_id}"
    if resource_type == "discussion":
        return f"/workspace/discussions/{resource_id}"
    return "/workspace/files"


def _build_unified_subquery(current_user: User, org_id: str, org_role: str):
    """
    Build SQL UNION ALL subquery across all authorized Central Files sources for `current_user`.
    Strictly enforces org isolation, restricted project membership, internal ticket comment
    confidentiality, and excludes unlinked/detached/abandoned rows at SQL level.
    """
    is_org_owner = org_role == "owner"
    is_org_viewer = org_role == "viewer"
    project_clauses = accessible_project_filter(current_user, organization_id=org_id, allow_org_admin=False)

    # Branch 1: Project Files & External Links
    pf_url_lower = func.lower(func.trim(func.coalesce(ProjectFile.file_url, "")))
    pf_is_external = and_(
        or_(pf_url_lower.like("http://%"), pf_url_lower.like("https://%")),
        ~pf_url_lower.like("%/api/v1/files/%"),
        ~pf_url_lower.like("%/uploads/%"),
    )
    branch_project_files = (
        select(
            case((pf_is_external, literal("external_link")), else_=literal("project_file")).label("source_kind"),
            literal("project_file").label("source_group"),
            ProjectFile.id.label("raw_id"),
            ProjectFile.name.label("name"),
            _sql_category_from_name(ProjectFile.name, ProjectFile.file_type).label("file_type"),
            cast(None, String).label("mime_type"),
            func.coalesce(ProjectFile.size_bytes, 0).label("size_bytes"),
            func.coalesce(ProjectFile.is_pinned, False).label("is_pinned"),
            pf_is_external.label("is_external_link"),
            cast(case((pf_is_external, ProjectFile.file_url), else_=None), String).label("external_url"),
            ProjectFile.created_at.label("created_at"),
            ProjectFile.uploader_id.label("uploader_id"),
            Project.id.label("project_id"),
            Project.name.label("project_name"),
            Project.key.label("project_key"),
            literal("project").label("resource_type"),
            Project.id.label("resource_id"),
            Project.key.label("resource_ref"),
            Project.name.label("resource_title"),
            ProjectFile.linked_task_number.label("linked_task_number"),
            literal(False).label("is_internal"),
        )
        .select_from(ProjectFile)
        .join(Project, Project.id == ProjectFile.project_id)
        .where(*project_clauses)
    )

    # Branch 2: Task Attachments (includes tasks with nullable project_id scoped to org)
    branch_task_attachments = (
        select(
            literal("task_attachment").label("source_kind"),
            literal("task").label("source_group"),
            TaskAttachment.id.label("raw_id"),
            TaskAttachment.filename.label("name"),
            _sql_category_from_name(TaskAttachment.filename).label("file_type"),
            TaskAttachment.mime_type.label("mime_type"),
            func.coalesce(TaskAttachment.file_size, 0).label("size_bytes"),
            literal(False).label("is_pinned"),
            literal(False).label("is_external_link"),
            cast(None, String).label("external_url"),
            TaskAttachment.created_at.label("created_at"),
            TaskAttachment.uploader_id.label("uploader_id"),
            Task.project_id.label("project_id"),
            Project.name.label("project_name"),
            Project.key.label("project_key"),
            literal("task").label("resource_type"),
            Task.id.label("resource_id"),
            Task.task_number.label("resource_ref"),
            Task.title.label("resource_title"),
            Task.task_number.label("linked_task_number"),
            literal(False).label("is_internal"),
        )
        .select_from(TaskAttachment)
        .join(Task, Task.id == TaskAttachment.task_id)
        .outerjoin(Project, Project.id == Task.project_id)
        .where(
            Task.organization_id == org_id,
            or_(
                Task.project_id.is_(None),
                and_(Project.id.isnot(None), *project_clauses),
            ),
        )
    )

    # Branch 3: Ticket Attachments, Ticket Comment Attachments & Ticket Handoff Attachments
    # Parity with _evaluate_internal_comment_access in routes/tickets.py
    pm_is_viewer = and_(
        or_(Project.lead_id.is_(None), Project.lead_id != current_user.id),
        exists(
            select(ProjectMember.id).where(
                ProjectMember.project_id == Project.id,
                ProjectMember.user_id == current_user.id,
                func.lower(func.trim(ProjectMember.role)) == "viewer",
            )
        ),
    )
    pm_is_governance = exists(
        select(ProjectMember.id).where(
            ProjectMember.project_id == Project.id,
            ProjectMember.user_id == current_user.id,
            func.lower(func.trim(ProjectMember.role)).in_(("owner", "manager", "project_manager", "lead")),
        )
    )
    is_internal_governance = or_(
        Project.lead_id == current_user.id,
        literal(org_role in ("manager", "project_manager", "lead")),
        pm_is_governance,
    )
    not_blocked_reporter = or_(
        Ticket.reporter_id.is_(None),
        Ticket.reporter_id != current_user.id,
        Ticket.assignee_id == current_user.id,
        is_internal_governance,
    )

    if is_org_owner:
        internal_visibility_clause = literal(True)
    elif is_org_viewer:
        internal_visibility_clause = or_(
            and_(
                TicketAttachment.attachment_scope == "ticket_direct",
                TicketAttachment.comment_id.is_(None),
            ),
            and_(
                TicketAttachment.attachment_scope == "ticket_comment_public",
                TicketComment.is_internal.is_(False),
            ),
        )
    else:
        internal_visibility_clause = or_(
            and_(
                TicketAttachment.attachment_scope == "ticket_direct",
                TicketAttachment.comment_id.is_(None),
            ),
            and_(
                TicketAttachment.attachment_scope == "ticket_comment_public",
                TicketComment.is_internal.is_(False),
            ),
            and_(~pm_is_viewer, not_blocked_reporter),
        )

    handoff_exists = exists(
        select(TicketHandoff.id).where(
            TicketHandoff.ticket_id == TicketAttachment.ticket_id,
            TicketHandoff.from_user_id == TicketComment.author_id,
            TicketHandoff.message == TicketComment.content,
            TicketHandoff.created_at == TicketComment.created_at,
            TicketHandoff.kind.in_(("pass", "reassign")),
        )
    )
    ticket_att_name = func.coalesce(TicketAttachment.original_name, TicketAttachment.filename)

    branch_ticket_attachments = (
        select(
            case(
                (TicketAttachment.comment_id.is_(None), literal("ticket_attachment")),
                (and_(TicketComment.is_internal.is_(False), handoff_exists), literal("ticket_handoff")),
                else_=literal("ticket_comment"),
            ).label("source_kind"),
            literal("ticket").label("source_group"),
            TicketAttachment.id.label("raw_id"),
            ticket_att_name.label("name"),
            _sql_category_from_name(ticket_att_name).label("file_type"),
            TicketAttachment.content_type.label("mime_type"),
            func.coalesce(TicketAttachment.size_bytes, 0).label("size_bytes"),
            literal(False).label("is_pinned"),
            literal(False).label("is_external_link"),
            cast(None, String).label("external_url"),
            TicketAttachment.created_at.label("created_at"),
            TicketAttachment.uploader_id.label("uploader_id"),
            Project.id.label("project_id"),
            Project.name.label("project_name"),
            Project.key.label("project_key"),
            literal("ticket").label("resource_type"),
            Ticket.id.label("resource_id"),
            Ticket.ticket_number.label("resource_ref"),
            Ticket.title.label("resource_title"),
            Ticket.ticket_number.label("linked_task_number"),
            case(
                (and_(TicketAttachment.comment_id.isnot(None), TicketComment.is_internal.is_(True)), literal(True)),
                else_=literal(False),
            ).label("is_internal"),
        )
        .select_from(TicketAttachment)
        .join(Ticket, Ticket.id == TicketAttachment.ticket_id)
        .join(Project, Project.id == Ticket.project_id)
        .outerjoin(TicketComment, TicketComment.id == TicketAttachment.comment_id)
        .where(
            TicketAttachment.ticket_id.isnot(None),
            TicketAttachment.discussion_id.is_(None),
            TicketAttachment.attachment_scope.in_(
                ("ticket_direct", "ticket_comment_public", "ticket_comment_internal")
            ),
            or_(
                and_(
                    TicketAttachment.attachment_scope == "ticket_direct",
                    TicketAttachment.comment_id.is_(None),
                ),
                and_(
                    TicketAttachment.attachment_scope.in_(
                        ("ticket_comment_public", "ticket_comment_internal")
                    ),
                    TicketComment.id.isnot(None),
                ),
            ),
            *project_clauses,
            internal_visibility_clause,
        )
    )

    # Branch 4: Discussion Post & Reply Attachments (excludes abandoned unlinked composer rows)
    branch_discussion_attachments = (
        select(
            case(
                (TicketAttachment.discussion_comment_id.isnot(None), literal("discussion_reply")),
                else_=literal("discussion_post"),
            ).label("source_kind"),
            literal("discussion").label("source_group"),
            TicketAttachment.id.label("raw_id"),
            ticket_att_name.label("name"),
            _sql_category_from_name(ticket_att_name).label("file_type"),
            TicketAttachment.content_type.label("mime_type"),
            func.coalesce(TicketAttachment.size_bytes, 0).label("size_bytes"),
            literal(False).label("is_pinned"),
            literal(False).label("is_external_link"),
            cast(None, String).label("external_url"),
            TicketAttachment.created_at.label("created_at"),
            TicketAttachment.uploader_id.label("uploader_id"),
            Project.id.label("project_id"),
            Project.name.label("project_name"),
            Project.key.label("project_key"),
            literal("discussion").label("resource_type"),
            Discussion.id.label("resource_id"),
            Project.key.label("resource_ref"),
            Discussion.title.label("resource_title"),
            cast(None, String).label("linked_task_number"),
            literal(False).label("is_internal"),
        )
        .select_from(TicketAttachment)
        .join(Discussion, Discussion.id == TicketAttachment.discussion_id)
        .join(Project, Project.id == Discussion.project_id)
        .outerjoin(DiscussionComment, DiscussionComment.id == TicketAttachment.discussion_comment_id)
        .where(
            TicketAttachment.discussion_id.isnot(None),
            TicketAttachment.ticket_id.is_(None),
            TicketAttachment.attachment_scope.in_(("discussion_post", "discussion_reply")),
            or_(
                and_(
                    TicketAttachment.attachment_scope == "discussion_post",
                    TicketAttachment.discussion_comment_id.is_(None),
                ),
                and_(
                    TicketAttachment.attachment_scope == "discussion_reply",
                    DiscussionComment.id.isnot(None),
                ),
            ),
            *project_clauses,
        )
    )

    return union_all(
        branch_project_files,
        branch_task_attachments,
        branch_ticket_attachments,
        branch_discussion_attachments,
    ).subquery("central_files_union")


async def _resolve_project_filter_id(
    db: AsyncSession,
    current_user: User,
    org_id: str,
    project_id_or_key: Optional[str],
) -> Optional[str]:
    if not project_id_or_key or project_id_or_key.strip().lower() == "all":
        return None
    target = project_id_or_key.strip()
    pid = await db.scalar(
        select(Project.id).where(
            *accessible_project_filter(current_user, organization_id=org_id, allow_org_admin=False),
            or_(Project.id == target, Project.key == target),
        )
    )
    return pid or "__inaccessible_or_missing_project__"


def _empty_library_response(page: int, page_size: int) -> Dict[str, Any]:
    return {
        "items": [],
        "total": 0,
        "page": page,
        "page_size": page_size,
        "total_pages": 1,
        "stats": {
            "total_files": 0,
            "total_bytes": 0,
            "total_storage_formatted": "0 B",
            "pdf_count": 0,
            "images_count": 0,
            "external_link_count": 0,
            "by_source": {k: 0 for k in VALID_SOURCE_GROUPS},
            "stats_scope": "project",
        },
        "available_uploaders": [],
    }


async def _compute_project_scoped_stats(
    db: AsyncSession,
    subq,
    resolved_project_id: Optional[str],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    base_where = [subq.c.project_id == resolved_project_id] if resolved_project_id else []
    name_lower = func.lower(func.coalesce(subq.c.name, ""))
    is_pdf_expr = case((name_lower.like("%.pdf"), 1), else_=0)
    is_image_expr = case(
        (
            or_(
                name_lower.like("%.png"),
                name_lower.like("%.jpg"),
                name_lower.like("%.jpeg"),
                name_lower.like("%.webp"),
                name_lower.like("%.gif"),
                name_lower.like("%.svg"),
                name_lower.like("%.pcap"),
            ),
            1,
        ),
        else_=0,
    )
    is_ext_expr = case((subq.c.is_external_link.is_(True), 1), else_=0)

    agg_row = (
        await db.execute(
            select(
                func.count().label("total_files"),
                func.coalesce(func.sum(subq.c.size_bytes), 0).label("total_bytes"),
                func.coalesce(func.sum(is_pdf_expr), 0).label("pdf_count"),
                func.coalesce(func.sum(is_image_expr), 0).label("images_count"),
                func.coalesce(func.sum(is_ext_expr), 0).label("external_link_count"),
            )
            .select_from(subq)
            .where(*base_where)
        )
    ).first()

    src_rows = (
        await db.execute(
            select(subq.c.source_group, func.count().label("cnt"))
            .select_from(subq)
            .where(*base_where)
            .group_by(subq.c.source_group)
        )
    ).all()
    by_source = {k: 0 for k in VALID_SOURCE_GROUPS}
    for grp, cnt in src_rows:
        if grp in by_source:
            by_source[grp] = int(cnt or 0)

    total_files = int(agg_row.total_files or 0) if agg_row else 0
    total_bytes = int(agg_row.total_bytes or 0) if agg_row else 0
    stats_payload = {
        "total_files": total_files,
        "total_bytes": total_bytes,
        "total_storage_formatted": _format_bytes(total_bytes),
        "pdf_count": int(agg_row.pdf_count or 0) if agg_row else 0,
        "images_count": int(agg_row.images_count or 0) if agg_row else 0,
        "external_link_count": int(agg_row.external_link_count or 0) if agg_row else 0,
        "by_source": by_source,
        "stats_scope": "project" if resolved_project_id else "organization",
    }

    sort_name_expr = func.lower(func.coalesce(User.display_name, User.full_name, User.email)).label("sort_name")
    uploader_rows = (
        await db.execute(
            select(
                User.id,
                User.full_name,
                User.display_name,
                User.email,
                sort_name_expr,
            )
            .select_from(subq)
            .join(User, User.id == subq.c.uploader_id)
            .where(*base_where)
            .distinct()
            .order_by(sort_name_expr.asc())
        )
    ).all()

    available_uploaders = [
        {
            "id": uid,
            "full_name": (dname or fname or email or "Team Member"),
            "email": email,
        }
        for uid, fname, dname, email, _ in uploader_rows
    ]
    return stats_payload, available_uploaders


async def get_central_library_stats(
    db: AsyncSession,
    current_user: User,
    *,
    project_id: Optional[str] = None,
) -> Dict[str, Any]:
    org_id = current_user.organization_id
    org_role = normalize_org_role(get_user_org_role_sync(current_user, org_id)) if org_id else ""
    if not org_id or not org_role:
        return _empty_library_response(1, 25)["stats"]

    resolved_project_id = await _resolve_project_filter_id(db, current_user, org_id, project_id)
    if resolved_project_id == "__inaccessible_or_missing_project__":
        return _empty_library_response(1, 25)["stats"]

    subq = _build_unified_subquery(current_user, org_id, org_role)
    stats_payload, _ = await _compute_project_scoped_stats(db, subq, resolved_project_id)
    return stats_payload


async def list_central_library_files(
    db: AsyncSession,
    current_user: User,
    *,
    page: int = 1,
    page_size: int = 25,
    project_id: Optional[str] = None,
    source: Optional[str] = None,
    file_type: Optional[str] = None,
    uploader_id: Optional[str] = None,
    search: Optional[str] = None,
    sort_by: str = "recent",
) -> Dict[str, Any]:
    org_id = current_user.organization_id
    org_role = normalize_org_role(get_user_org_role_sync(current_user, org_id)) if org_id else ""
    if not org_id or not org_role:
        return _empty_library_response(page, page_size)

    resolved_project_id = await _resolve_project_filter_id(db, current_user, org_id, project_id)
    if resolved_project_id == "__inaccessible_or_missing_project__":
        return _empty_library_response(page, page_size)

    subq = _build_unified_subquery(current_user, org_id, org_role)
    stats_payload, available_uploaders = await _compute_project_scoped_stats(db, subq, resolved_project_id)

    filters = []
    if resolved_project_id:
        filters.append(subq.c.project_id == resolved_project_id)

    clean_source = (source or "").strip().lower()
    if clean_source and clean_source != "all":
        if clean_source in VALID_SOURCE_GROUPS:
            filters.append(subq.c.source_group == clean_source)
        elif clean_source in VALID_SOURCE_PREFIXES:
            filters.append(subq.c.source_kind == clean_source)
        else:
            filters.append(literal(False))

    clean_type = (file_type or "").strip().lower()
    if clean_type and clean_type != "all":
        filters.append(subq.c.file_type == clean_type)

    clean_uploader = (uploader_id or "").strip()
    if clean_uploader and clean_uploader.lower() != "all":
        filters.append(subq.c.uploader_id == clean_uploader)

    clean_search = (search or "").strip()
    if clean_search:
        term = f"%{clean_search}%"
        filters.append(
            or_(
                subq.c.name.ilike(term),
                subq.c.project_name.ilike(term),
                subq.c.project_key.ilike(term),
                subq.c.resource_ref.ilike(term),
                subq.c.resource_title.ilike(term),
                subq.c.linked_task_number.ilike(term),
                User.full_name.ilike(term),
                User.display_name.ilike(term),
                User.email.ilike(term),
            )
        )

    total = int(
        (
            await db.scalar(
                select(func.count())
                .select_from(subq)
                .outerjoin(User, User.id == subq.c.uploader_id)
                .where(*filters)
            )
        )
        or 0
    )

    total_pages = max(1, (total + page_size - 1) // page_size)
    safe_page = min(page, total_pages)
    offset = (safe_page - 1) * page_size

    sort_norm = (sort_by or "recent").strip().lower()
    if sort_norm == "newest":
        order_clauses = [subq.c.created_at.desc(), subq.c.raw_id.desc()]
    elif sort_norm == "oldest":
        order_clauses = [subq.c.created_at.asc(), subq.c.raw_id.asc()]
    elif sort_norm in ("alpha", "name_asc"):
        order_clauses = [func.lower(subq.c.name).asc(), subq.c.created_at.desc(), subq.c.raw_id.asc()]
    elif sort_norm == "name_desc":
        order_clauses = [func.lower(subq.c.name).desc(), subq.c.created_at.desc(), subq.c.raw_id.desc()]
    elif sort_norm in ("size", "size_desc"):
        order_clauses = [subq.c.size_bytes.desc(), subq.c.created_at.desc(), subq.c.raw_id.desc()]
    else:  # "recent" / "pinned"
        order_clauses = [subq.c.is_pinned.desc(), subq.c.created_at.desc(), subq.c.raw_id.desc()]

    rows = (
        await db.execute(
            select(
                subq,
                User.full_name.label("uploader_full_name"),
                User.display_name.label("uploader_display_name"),
                User.email.label("uploader_email"),
                User.avatar_url.label("uploader_avatar_url"),
                User.role.label("uploader_role"),
            )
            .select_from(subq)
            .outerjoin(User, User.id == subq.c.uploader_id)
            .where(*filters)
            .order_by(*order_clauses)
            .limit(page_size)
            .offset(offset)
        )
    ).all()

    # Batch-resolve project roles & ticket ack locks for paginated rows (<= page_size, 0 N+1 queries)
    page_project_ids = {r.project_id for r in rows if r.project_id}
    pm_roles_by_project: Dict[str, str] = {}
    project_meta: Dict[str, Tuple[Optional[str], bool]] = {}
    if page_project_ids:
        proj_rows = (
            await db.execute(
                select(Project.id, Project.lead_id, Project.visibility).where(Project.id.in_(page_project_ids))
            )
        ).all()
        for pid, lead_id, vis in proj_rows:
            project_meta[pid] = (lead_id, (vis or "organization").strip().lower() in ("restricted", "private"))

        pm_rows = (
            await db.execute(
                select(ProjectMember.project_id, ProjectMember.role).where(
                    ProjectMember.project_id.in_(page_project_ids),
                    ProjectMember.user_id == current_user.id,
                )
            )
        ).all()
        for pid, pm_role in pm_rows:
            if pm_role:
                pm_roles_by_project[pid] = pm_role.strip().lower()

    ticket_ids_on_page = {r.resource_id for r in rows if r.resource_type == "ticket" and r.resource_id}
    pending_ack_ticket_ids: Set[str] = set()
    if ticket_ids_on_page:
        t_rows = (
            await db.execute(
                select(Ticket.id, Ticket.assignee_id, Ticket.ack_status, Ticket.status).where(
                    Ticket.id.in_(ticket_ids_on_page)
                )
            )
        ).all()
        for tid, assignee_id, ack_st, st in t_rows:
            if (
                assignee_id == current_user.id
                and (ack_st or "").strip().lower() == "pending"
                and (st or "").strip().lower() not in ("resolved", "closed")
            ):
                pending_ack_ticket_ids.add(tid)

    items: List[Dict[str, Any]] = []
    for r in rows:
        uid = f"{r.source_kind}:{r.raw_id}"
        lead_id, _ = project_meta.get(r.project_id, (None, False)) if r.project_id else (None, False)
        is_proj_lead = bool(lead_id and lead_id == current_user.id)
        pm_role = pm_roles_by_project.get(r.project_id) if r.project_id else None
        is_eff_viewer = (
            (org_role == "viewer" and pm_role not in ("owner", "lead", "admin", "manager", "project_manager", "maintainer", "developer", "qa", "contributor", "member") and not is_proj_lead)
            or (pm_role == "viewer" and not is_proj_lead)
        )

        if is_eff_viewer:
            can_delete = False
        elif r.source_group == "project_file":
            can_delete = bool(
                org_role in ("owner", "admin")
                or is_proj_lead
                or pm_role in ("owner", "lead", "admin")
                or r.uploader_id == current_user.id
            )
        elif r.source_group == "ticket":
            can_delete = bool(
                (r.uploader_id == current_user.id or org_role in ("owner", "admin"))
                and r.resource_id not in pending_ack_ticket_ids
            )
        else:
            can_delete = bool(r.uploader_id == current_user.id or org_role in ("owner", "admin"))

        is_ext = bool(r.is_external_link)
        previewable = (not is_ext) and bool(resolve_safe_inline_preview_media_type(r.name))
        uploader_name = (r.uploader_display_name or r.uploader_full_name or r.uploader_email or "Team Member")
        items.append(
            {
                "id": uid,
                "uid": uid,
                "raw_id": r.raw_id,
                "source_kind": r.source_kind,
                "source_group": r.source_group,
                "source_label": SOURCE_LABELS.get(r.source_kind, "File"),
                "name": r.name,
                "file_type": r.file_type or "document",
                "mime_type": r.mime_type,
                "size_bytes": int(r.size_bytes or 0),
                "is_pinned": bool(r.is_pinned),
                "is_external_link": is_ext,
                "file_url": r.external_url if is_ext else f"/api/v1/files/library/{uid}/download",
                "preview_supported": previewable,
                "can_delete": can_delete,
                "is_internal": bool(r.is_internal),
                "created_at": r.created_at,
                "project_id": r.project_id,
                "project": (
                    {"id": r.project_id, "name": r.project_name, "key": r.project_key}
                    if r.project_id
                    else None
                ),
                "uploader_id": r.uploader_id,
                "uploader": {
                    "id": r.uploader_id,
                    "full_name": uploader_name,
                    "display_name": r.uploader_display_name or uploader_name,
                    "email": r.uploader_email,
                    "avatar_url": (
                        None
                        if (r.uploader_avatar_url and "dicebear.com" in r.uploader_avatar_url.lower())
                        else refresh_avatar_url(r.uploader_avatar_url)
                    ),
                    "role": r.uploader_role or "member",
                },
                "resource_type": r.resource_type,
                "resource_id": r.resource_id,
                "resource_ref": r.resource_ref,
                "resource_title": r.resource_title,
                "resource_path": _build_resource_path(r.resource_type, r.resource_id),
                "linked_task_number": r.linked_task_number,
            }
        )

    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "page_size": page_size,
        "total_pages": total_pages,
        "stats": stats_payload,
        "available_uploaders": available_uploaders,
    }


async def stream_central_library_file(
    uid: str,
    current_user: User,
    db: AsyncSession,
    *,
    inline: bool = False,
):
    """
    Serve preview or download for any authorized source-qualified Central File,
    reusing source-specific authorization and strict inline preview rules.
    """
    prefix, raw_id = parse_central_file_uid(uid)

    if prefix in ("project_file", "external_link"):
        from backend.app.routes.files import (
            _is_external_file_record,
            _resolve_stored_file_path,
            download_file,
            preview_file,
        )

        if inline:
            return await preview_file(file_id=raw_id, current_user=current_user, db=db)
        return await download_file(file_id=raw_id, current_user=current_user, db=db)

    if prefix == "task_attachment":
        from backend.app.routes.tasks import download_task_attachment, preview_task_attachment

        att = (
            await db.execute(select(TaskAttachment).where(TaskAttachment.id == raw_id))
        ).scalars().first()
        if not att:
            raise HTTPException(status_code=404, detail="File not found")
        if inline:
            return await preview_task_attachment(
                task_id=att.task_id, attachment_id=att.id, current_user=current_user, db=db
            )
        return await download_task_attachment(
            task_id=att.task_id, attachment_id=att.id, current_user=current_user, db=db
        )

    if prefix in ("ticket_attachment", "ticket_comment", "ticket_handoff"):
        from backend.app.routes.tickets import (
            _get_authorized_ticket,
            can_user_access_internal_comments,
            fetch_attachment_binary_response,
        )

        att = (
            await db.execute(select(TicketAttachment).where(TicketAttachment.id == raw_id))
        ).scalars().first()
        if (
            not att
            or not att.ticket_id
            or att.discussion_id is not None
            or att.attachment_scope not in ("ticket_direct", "ticket_comment_public", "ticket_comment_internal")
        ):
            raise HTTPException(status_code=404, detail="File not found")

        ticket = await _get_authorized_ticket(att.ticket_id, current_user, db, load_relations=False)
        if att.attachment_scope == "ticket_comment_internal":
            if not await can_user_access_internal_comments(db, current_user, ticket):
                raise HTTPException(status_code=404, detail="File not found")
        if att.comment_id:
            comment = (
                await db.execute(select(TicketComment).where(TicketComment.id == att.comment_id))
            ).scalars().first()
            if not comment:
                raise HTTPException(status_code=404, detail="File not found")
            if comment.is_internal and not await can_user_access_internal_comments(db, current_user, ticket):
                raise HTTPException(status_code=404, detail="File not found")

        if inline:
            att_name = att.original_name or att.filename
            media_type = resolve_safe_inline_preview_media_type(att_name)
            if not media_type:
                ext = Path(att_name or "").suffix.lower()
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "preview_not_supported",
                        "message": f"Inline preview is not supported for '{ext or 'this'}' files.",
                    },
                )
            return await fetch_attachment_binary_response(att, inline=True, media_type_override=media_type)
        return await fetch_attachment_binary_response(att, inline=False)

    if prefix in ("discussion_post", "discussion_reply"):
        from backend.app.routes.discussions import _resolve_and_verify_attachment
        from backend.app.routes.tickets import fetch_attachment_binary_response

        att_row = (
            await db.execute(select(TicketAttachment).where(TicketAttachment.id == raw_id))
        ).scalars().first()
        if (
            not att_row
            or not att_row.discussion_id
            or att_row.ticket_id is not None
            or att_row.attachment_scope not in ("discussion_post", "discussion_reply")
        ):
            raise HTTPException(status_code=404, detail="File not found")
        att = await _resolve_and_verify_attachment(
            att_row.id, current_user, db, discussion_id=att_row.discussion_id
        )
        if not att.discussion_id or att.ticket_id is not None:
            raise HTTPException(status_code=404, detail="File not found")
        if att.discussion_comment_id:
            disc_comm = (
                await db.execute(
                    select(DiscussionComment.id).where(DiscussionComment.id == att.discussion_comment_id)
                )
            ).scalar_one_or_none()
            if not disc_comm:
                raise HTTPException(status_code=404, detail="File not found")
        if inline:
            att_name = att.original_name or att.filename
            media_type = resolve_safe_inline_preview_media_type(att_name)
            if not media_type:
                ext = Path(att_name or "").suffix.lower()
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "preview_not_supported",
                        "message": f"Inline preview is not supported for '{ext or 'this'}' files.",
                    },
                )
            return await fetch_attachment_binary_response(att, inline=True, media_type_override=media_type)
        return await fetch_attachment_binary_response(att, inline=False)

    raise HTTPException(status_code=404, detail="File not found")


async def delete_central_library_file(
    uid: str,
    current_user: User,
    db: AsyncSession,
) -> Dict[str, Any]:
    """Delete an authorized Central File through its native source handler."""
    prefix, raw_id = parse_central_file_uid(uid)

    if prefix in ("project_file", "external_link"):
        from backend.app.routes.files import delete_project_file

        res = await delete_project_file(file_id=raw_id, current_user=current_user, db=db)
        return {"success": True, "id": uid, "message": res.get("message", "File deleted")}

    if prefix == "task_attachment":
        from backend.app.routes.tasks import delete_attachment as delete_task_attachment

        att = (
            await db.execute(select(TaskAttachment).where(TaskAttachment.id == raw_id))
        ).scalars().first()
        if not att:
            raise HTTPException(status_code=404, detail="File not found")
        await delete_task_attachment(
            task_id=att.task_id, attachment_id=att.id, current_user=current_user, db=db
        )
        return {"success": True, "id": uid, "message": f"Attachment '{att.filename}' deleted"}

    if prefix in ("ticket_attachment", "ticket_comment", "ticket_handoff"):
        from backend.app.routes.tickets import delete_ticket_attachment

        att = (
            await db.execute(select(TicketAttachment).where(TicketAttachment.id == raw_id))
        ).scalars().first()
        if (
            not att
            or not att.ticket_id
            or att.discussion_id is not None
            or att.attachment_scope not in ("ticket_direct", "ticket_comment_public", "ticket_comment_internal")
        ):
            raise HTTPException(status_code=404, detail="File not found")
        if att.comment_id:
            comment_exists = await db.scalar(
                select(TicketComment.id).where(TicketComment.id == att.comment_id)
            )
            if not comment_exists:
                raise HTTPException(status_code=404, detail="File not found")
        res = await delete_ticket_attachment(
            ticket_id=att.ticket_id, attachment_id=att.id, current_user=current_user, db=db
        )
        return {"success": True, "id": uid, "message": res.get("message", "Attachment deleted")}

    if prefix in ("discussion_post", "discussion_reply"):
        from backend.app.routes.discussions import delete_discussion_attachment

        att = (
            await db.execute(select(TicketAttachment).where(TicketAttachment.id == raw_id))
        ).scalars().first()
        if (
            not att
            or not att.discussion_id
            or att.ticket_id is not None
            or att.attachment_scope not in ("discussion_post", "discussion_reply")
        ):
            raise HTTPException(status_code=404, detail="File not found")
        if att.discussion_comment_id:
            disc_comm = await db.scalar(
                select(DiscussionComment.id).where(DiscussionComment.id == att.discussion_comment_id)
            )
            if not disc_comm:
                raise HTTPException(status_code=404, detail="File not found")
        res = await delete_discussion_attachment(
            attachment_id=att.id, discussion_id=att.discussion_id, current_user=current_user, db=db
        )
        return {"success": True, "id": uid, "message": res.get("message", "Attachment deleted")}

    raise HTTPException(status_code=404, detail="File not found")
