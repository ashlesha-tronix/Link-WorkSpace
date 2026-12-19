"""
Tasks router — Enterprise Grade, Multi-Tenant Database Driven Implementation.
Enforces strict organization isolation, active JWT authentication, and real-time WebSocket broadcasting.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect, status
from sqlalchemy import select, func, desc, or_, and_, case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, noload, selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import settings
from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user
from backend.app.models import (
    Task, Project, User, ProjectActivity, TaskComment, TaskAttachment,
    TaskActivity, Ticket, TicketActivity, TicketComment, TicketAttachment,
    TicketHandoff, AuditLog, Membership, ProjectMember
)
from backend.app.enums import TaskStatus, TaskPriority, TaskType
from backend.app.core.websockets import ws_manager, authenticate_ws, revalidate_ws_membership, open_ws_db_session, ws_no_db
from backend.app.services.membership_auth import normalize_org_role
from backend.app.utils.db_errors import is_unique_constraint_violation
from backend.app.services.project_auth import (
    accessible_project_filter,
    broadcast_project_ws,
    CONTRIBUTOR_PROJECT_ROLES,
    ensure_project_write_access,
    get_accessible_project_ids,
    get_accessible_project_or_404,
    get_restricted_project_authorized_user_ids,
    is_effective_project_viewer,
    is_project_accessible,
    is_restricted_project,
)
from backend.app.routes.notifications import create_in_app_notifications, broadcast_notification_events
from backend.app.services.notification_emails import (
    EmailRecipient,
    dispatch_assignment_emails,
    resolve_authorized_email_recipients,
)
from backend.app.services.metrics import get_my_tasks_stats
from backend.app.services.storage_service import (
    StorageError,
    build_binary_response,
    build_task_attachment_key,
    is_valid_task_storage_key,
    raise_post_commit_cleanup_failure,
    read_upload_bytes,
    resolve_safe_inline_preview_media_type,
    sanitize_filename,
    storage_service,
    validate_object_key,
    validate_storage_configuration,
)
from backend.app.schemas import TicketRead
from backend.app.routes.tasks_schemas import (
    TaskCreate,
    TaskUpdate,
    TaskStatusChange,
    TaskRead,
    TaskListResponse,
    TaskCommentCreate,
    TaskCommentUpdate,
    TaskCommentRead,
    TaskAttachmentCreate,
    TaskAttachmentRead,
    TaskActivityRead,
    TaskActivityListResponse,
    LinkTicketRequest,
    ActorSchema,
    TaskPermissions,
    TaskTicketListResponse,
)

router = APIRouter()

ALLOWED_TASK_UPDATE_FIELDS = {
    "title", "description", "status", "priority", "task_type", "type",
    "story_points", "due_date", "project_id", "assignee_id",
    "assigned_to_id", "reporter_id", "assigner_id"
}

TASK_DETAIL_FIELDS = {
    "title", "description", "priority", "task_type", "type",
    "story_points", "due_date", "project_id", "assignee_id",
    "assigned_to_id", "reporter_id", "assigner_id"
}

TASK_STATUS_FIELDS = {"status"}


def _compute_task_permissions(
    t: Task,
    current_user: Optional[User],
    *,
    is_read_only_viewer: bool = False,
) -> TaskPermissions:
    if not current_user or is_read_only_viewer:
        return TaskPermissions(can_edit_details=False, can_change_status=False, can_delete=False)
    user_role = normalize_org_role(current_user.role)
    is_owner_or_admin = user_role in ("owner", "admin")
    is_creator = (current_user.id == t.reporter_id)
    is_assignee = (current_user.id == t.assignee_id)

    can_edit_details = is_owner_or_admin or is_creator
    can_change_status = is_owner_or_admin or is_creator or is_assignee
    can_delete = is_owner_or_admin or is_creator

    return TaskPermissions(
        can_edit_details=can_edit_details,
        can_change_status=can_change_status,
        can_delete=can_delete,
    )


def _sanitize_value(val: Optional[any], field_name: Optional[str] = None) -> Optional[str]:
    if val is None:
        return None
    val_str = str(val)
    if field_name and any(k in field_name.lower() for k in ("password", "token", "secret", "key", "auth")):
        return "[REDACTED]"
    if len(val_str) > 500:
        return val_str[:500]
    return val_str


def _get_actor_display_name(u: Optional[User]) -> str:
    if not u:
        return "Deleted user"
    return (u.display_name or u.full_name or "").strip() or "Deleted user"


def _build_actor_schema(u: Optional[User], fallback_id: Optional[str] = None) -> Optional[ActorSchema]:
    if not u:
        if fallback_id:
            return ActorSchema(
                id=fallback_id,
                full_name="Deleted user",
                display_name="Deleted user",
                avatar_url=None,
                role=None,
            )
        return None
    name = _get_actor_display_name(u)
    return ActorSchema(
        id=u.id,
        full_name=name,
        display_name=u.display_name or name,
        avatar_url=u.avatar_url,
        role=u.role,
    )


def _format_task_activity_summary(
    action: str,
    field_name: Optional[str],
    old_val: Optional[str],
    new_val: Optional[str],
    actor_name: str,
    meta: Optional[dict] = None,
) -> str:
    meta = meta or {}
    if action == "created":
        return f"{actor_name} created the task"
    elif action == "status_changed":
        return f"{actor_name} changed status from '{old_val or 'none'}' to '{new_val or 'none'}'"
    elif action == "assignee_changed":
        old_label = meta.get("old_assignee_name") or old_val or "Unassigned"
        new_label = meta.get("new_assignee_name") or new_val or "Unassigned"
        return f"{actor_name} changed assignee from '{old_label}' to '{new_label}'"
    elif action == "field_updated":
        field_display = (field_name or "field").replace("_", " ")
        return f"{actor_name} updated {field_display}"
    elif action == "comment_added":
        return f"{actor_name} added a comment"
    elif action == "comment_edited":
        return f"{actor_name} edited a comment"
    elif action == "comment_deleted":
        return f"{actor_name} deleted a comment"
    elif action == "attachment_added":
        fname = meta.get("filename") or new_val or "file"
        return f"{actor_name} attached {fname}"
    elif action == "attachment_removed":
        fname = meta.get("filename") or old_val or "file"
        return f"{actor_name} removed attachment {fname}"
    elif action == "ticket_linked":
        tnum = meta.get("ticket_number") or new_val or "ticket"
        return f"{actor_name} linked ticket {tnum}"
    elif action == "ticket_unlinked":
        tnum = meta.get("ticket_number") or old_val or "ticket"
        return f"{actor_name} unlinked ticket {tnum}"
    elif action == "task_deleted":
        return f"{actor_name} deleted the task"
    return f"{actor_name} performed {action.replace('_', ' ')}"


def _format_task_activity_read(act: TaskActivity, actor: Optional[User]) -> TaskActivityRead:
    actor_name = _get_actor_display_name(actor)
    old_display = act.old_value
    new_display = act.new_value
    if act.action == "assignee_changed":
        meta = act.meta or {}
        old_display = meta.get("old_assignee_name") or "Unassigned"
        new_display = meta.get("new_assignee_name") or "Unassigned"
    return TaskActivityRead(
        id=act.id,
        task_id=act.task_id,
        organization_id=act.organization_id,
        actor_id=act.actor_id,
        actor_name=actor_name,
        actor_avatar=actor.avatar_url if actor else None,
        action=act.action,
        field_name=act.field_name,
        old_value=old_display,
        new_value=new_display,
        summary=_format_task_activity_summary(
            act.action, act.field_name, old_display, new_display, actor_name, act.meta
        ),
        meta=act.meta,
        created_at=act.created_at,
    )


def _format_task_read(
    t: Task,
    current_user: Optional[User] = None,
    *,
    is_read_only_viewer: Optional[bool] = None,
    comment_count: Optional[int] = None,
    attachment_count: Optional[int] = None,
    tickets_count: Optional[int] = None,
    open_tickets_count: Optional[int] = None,
) -> TaskRead:
    assignee_actor = _build_actor_schema(getattr(t, "assignee", None), getattr(t, "assignee_id", None))
    reporter_actor = _build_actor_schema(getattr(t, "reporter", None), getattr(t, "reporter_id", None))
    if tickets_count is not None:
        t_count = tickets_count
        open_t_count = open_tickets_count or 0
    else:
        tickets_list = getattr(t, "tickets", None) or []
        t_count = len(tickets_list)
        open_t_count = sum(
            1 for tk in tickets_list
            if (getattr(tk, "status", None) or "").lower() not in ("closed", "resolved")
        )
    c_count = comment_count if comment_count is not None else (len(t.comments) if t.comments else 0)
    a_count = attachment_count if attachment_count is not None else (len(t.attachments) if t.attachments else 0)
    project_obj = getattr(t, "project", None)
    eff_viewer = (
        is_read_only_viewer
        if is_read_only_viewer is not None
        else (normalize_org_role(getattr(current_user, "role", None)) == "viewer" if current_user else False)
    )
    return TaskRead(
        id=t.id,
        task_number=t.task_number,
        title=t.title,
        description=t.description,
        status=t.status,
        priority=t.priority,
        task_type=getattr(t, "task_type", "feature") or "feature",
        story_points=t.story_points,
        due_date=t.due_date,
        project_id=t.project_id,
        project_name=project_obj.name if project_obj else None,
        project_key=project_obj.key if project_obj else None,
        assignee_id=t.assignee_id,
        assigned_to_id=t.assignee_id,
        reporter_id=t.reporter_id,
        assigner_id=t.reporter_id,
        organization_id=t.organization_id,
        created_at=t.created_at,
        updated_at=t.updated_at,
        comment_count=c_count,
        attachment_count=a_count,
        tickets_count=t_count,
        open_tickets_count=open_t_count,
        ticket_count=t_count,
        assignee=assignee_actor,
        reporter=reporter_actor,
        assigner=reporter_actor,
        permissions=_compute_task_permissions(t, current_user, is_read_only_viewer=eff_viewer),
    )


# ---------------------------------------------------------------------------
# Enum reference endpoint (public / meta for frontend dropdowns)
# ---------------------------------------------------------------------------

@router.get("/meta/enums", summary="Task enum values and display labels")
async def task_enums():
    return {
        "status": [{"value": e.value, "label": e.value.replace("_", " ").title()} for e in TaskStatus],
        "priority": [{"value": e.value, "label": e.value.capitalize()} for e in TaskPriority],
        "task_type": [{"value": e.value, "label": e.value.capitalize()} for e in TaskType],
    }


# ---------------------------------------------------------------------------
# Task List / Filter (Multi-Tenant Scoped)
# ---------------------------------------------------------------------------

async def _get_authorized_task(
    task_id: str,
    current_user: User,
    db: AsyncSession,
    *,
    options=None,
    require_write: bool = False,
) -> Task:
    stmt = (
        select(Task)
        .options(selectinload(Task.project), *(options or ()))
        .where(Task.id == task_id, Task.organization_id == current_user.organization_id)
    )
    res = await db.execute(stmt)
    task = res.scalars().first()
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if task.project_id and not await is_project_accessible(db, task.project, current_user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if require_write:
        await ensure_project_write_access(db, task.project, current_user, action_label="modify tasks")
    return task


@router.get("", response_model=TaskListResponse, summary="List tasks (paginated + filtered)")
@router.get("/", response_model=TaskListResponse, include_in_schema=False)
async def list_tasks(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    status: Optional[str] = Query(None),
    priority: Optional[str] = Query(None),
    task_type: Optional[str] = Query(None),
    project_id: Optional[str] = Query(None),
    assignee_id: Optional[str] = Query(None),
    assigned_to_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Return all workspace tasks matching criteria, strictly scoped to current user's organization and accessible projects.
    """
    target_assignee = assignee_id or assigned_to_id
    if target_assignee and target_assignee.lower() == "all":
        target_assignee = None

    accessible_project_ids = await get_accessible_project_ids(db, current_user, allow_org_admin=False)
    base_filter = [
        Task.organization_id == current_user.organization_id,
        or_(Task.project_id.is_(None), Task.project_id.in_(accessible_project_ids)),
    ]

    if project_id and project_id.lower() != "all":
        base_filter.append(Task.project_id == project_id)
    if status and status.lower() != "all":
        stat_val = status.lower()
        base_filter.append(
            func.lower(Task.status).in_([
                stat_val,
                stat_val.replace("to_do", "todo"),
                stat_val.replace("todo", "to_do"),
            ])
        )
    if priority and priority.lower() != "all":
        base_filter.append(func.lower(Task.priority) == priority.lower())
    if task_type and task_type.lower() != "all":
        base_filter.append(func.lower(Task.task_type) == task_type.lower())
    if target_assignee:
        base_filter.append(Task.assignee_id == target_assignee)
    if search:
        q = f"%{search.strip().lower()}%"
        base_filter.append(or_(func.lower(Task.title).like(q), func.lower(Task.task_number).like(q)))

    # Count total
    count_query = select(func.count(Task.id)).where(*base_filter)
    count_res = await db.execute(count_query)
    total = count_res.scalar() or 0

    # Paginate query with joinedload on many-to-one FKs and noload on collections
    # (counts computed via targeted GROUP BY aggregates so Task.tickets doesn't cascade-load Ticket relationships)
    query = (
        select(Task)
        .options(
            joinedload(Task.project),
            joinedload(Task.assignee),
            joinedload(Task.reporter),
            noload(Task.comments),
            noload(Task.attachments),
            noload(Task.tickets),
        )
        .where(*base_filter)
        .order_by(desc(Task.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    res = await db.execute(query)
    tasks = res.unique().scalars().all()

    task_ids = [t.id for t in tasks]
    comment_counts: dict[str, int] = {}
    attachment_counts: dict[str, int] = {}
    ticket_counts: dict[str, tuple[int, int]] = {}
    if task_ids:
        c_rows = (
            await db.execute(
                select(TaskComment.task_id, func.count(TaskComment.id))
                .where(TaskComment.task_id.in_(task_ids))
                .group_by(TaskComment.task_id)
            )
        ).all()
        comment_counts = {tid: int(cnt or 0) for tid, cnt in c_rows}

        a_rows = (
            await db.execute(
                select(TaskAttachment.task_id, func.count(TaskAttachment.id))
                .where(TaskAttachment.task_id.in_(task_ids))
                .group_by(TaskAttachment.task_id)
            )
        ).all()
        attachment_counts = {tid: int(cnt or 0) for tid, cnt in a_rows}

        tk_rows = (
            await db.execute(
                select(
                    Ticket.task_id,
                    func.count(Ticket.id),
                    func.coalesce(
                        func.sum(
                            case(
                                (~func.lower(Ticket.status).in_(["resolved", "closed"]), 1),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                )
                .where(Ticket.task_id.in_(task_ids))
                .group_by(Ticket.task_id)
            )
        ).all()
        ticket_counts = {
            tid: (int(total_cnt or 0), int(open_cnt or 0))
            for tid, total_cnt, open_cnt in tk_rows
        }

    eff_org_role = normalize_org_role(current_user.role)
    pm_roles_by_proj: dict[str, str] = {}
    if eff_org_role != "owner":
        task_proj_ids = list(
            {
                t.project_id
                for t in tasks
                if t.project_id and (not t.project or t.project.lead_id != current_user.id)
            }
        )
        if task_proj_ids:
            pm_res = await db.execute(
                select(ProjectMember.project_id, ProjectMember.role).where(
                    ProjectMember.project_id.in_(task_proj_ids),
                    ProjectMember.user_id == current_user.id,
                )
            )
            pm_roles_by_proj = {
                pid: (prole or "").strip().lower()
                for pid, prole in pm_res.all()
            }

    items = []
    for t in tasks:
        if eff_org_role == "owner":
            is_ro = False
        elif not t.project_id or not t.project:
            is_ro = eff_org_role == "viewer"
        elif t.project.lead_id == current_user.id:
            is_ro = False
        else:
            pm_r = pm_roles_by_proj.get(t.project_id)
            if pm_r == "viewer":
                is_ro = True
            elif eff_org_role == "viewer":
                is_ro = pm_r not in CONTRIBUTOR_PROJECT_ROLES
            else:
                is_ro = False
        t_cnt, open_t_cnt = ticket_counts.get(t.id, (0, 0))
        items.append(
            _format_task_read(
                t,
                current_user,
                is_read_only_viewer=is_ro,
                comment_count=comment_counts.get(t.id, 0),
                attachment_count=attachment_counts.get(t.id, 0),
                tickets_count=t_cnt,
                open_tickets_count=open_t_cnt,
            )
        )
    return TaskListResponse(items=items, total=total, page=page, page_size=page_size)


@router.get("/my", response_model=TaskListResponse, summary="My tasks (assigned to current user)")
async def list_my_tasks(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    status: Optional[str] = Query(None),
    priority: Optional[str] = Query(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Return tasks assigned to current authenticated user within their organization."""
    resp = await list_tasks(
        page=page,
        page_size=page_size,
        status=status,
        priority=priority,
        task_type=None,
        project_id=None,
        assignee_id=current_user.id,
        assigned_to_id=None,
        search=None,
        current_user=current_user,
        db=db,
    )
    accessible_project_ids = await get_accessible_project_ids(db, current_user, allow_org_admin=False)
    my_stats = await get_my_tasks_stats(
        db=db,
        user_id=current_user.id,
        organization_id=current_user.organization_id,
        accessible_project_ids=accessible_project_ids,
    )
    resp.stats = my_stats
    resp.todo_count = my_stats["todo"]
    resp.in_progress_count = my_stats["in_progress"]
    resp.done_count = my_stats["done"]
    if not status or status.lower() == "all":
        resp.total = my_stats["total"]
    return resp


# ---------------------------------------------------------------------------
# Single Task CRUD
# ---------------------------------------------------------------------------

@router.get("/{task_id}", response_model=TaskRead, summary="Get task by ID")
async def get_task(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Fetch single task by ID, scoped to user's organization and accessible projects."""
    t = await _get_authorized_task(
        task_id,
        current_user,
        db,
        options=(
            selectinload(Task.assignee),
            selectinload(Task.reporter),
            selectinload(Task.comments),
            selectinload(Task.attachments),
            selectinload(Task.tickets),
        ),
    )
    is_ro = await is_effective_project_viewer(db, t.project, current_user)
    return _format_task_read(t, current_user, is_read_only_viewer=is_ro)


@router.post("", response_model=TaskRead, status_code=status.HTTP_201_CREATED, summary="Create task")
@router.post("/", response_model=TaskRead, status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def create_task(
    payload: TaskCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new task scoped to current tenant and broadcast to real-time subscribers."""
    assignee_id = payload.assignee_id or payload.assigned_to_id
    assigner_id = payload.assigner_id or payload.reporter_id or current_user.id
    task_id = str(uuid4())

    # RBAC: Changing assigner from self requires elevated privilege (owner, admin, manager, lead)
    user_role = normalize_org_role(current_user.role)
    can_change_assigner = user_role in ("owner", "admin", "manager", "lead")
    if assigner_id != current_user.id and not can_change_assigner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only workspace leads, managers, or administrators can assign tasks on behalf of another user."
        )

    # Validate assigner belongs to organization
    if assigner_id != current_user.id:
        assigner_res = await db.execute(
            select(User)
            .outerjoin(Membership, Membership.user_id == User.id)
            .where(
                User.id == assigner_id,
                or_(
                    User.organization_id == current_user.organization_id,
                    and_(
                        Membership.organization_id == current_user.organization_id,
                        Membership.status == "active",
                    ),
                ),
            )
        )
        if not assigner_res.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Assigner does not belong to your organization"
            )

    # Validate project belongs to user's organization, restricted access, and write permission (non-Viewer)
    project = None
    if payload.project_id:
        project = await get_accessible_project_or_404(db, payload.project_id, current_user)
    await ensure_project_write_access(db, project, current_user, action_label="create tasks")

    # Validate assignee belongs to organization and project
    if assignee_id:
        if assignee_id != current_user.id:
            u_res = await db.execute(
                select(User)
                .outerjoin(Membership, Membership.user_id == User.id)
                .where(
                    User.id == assignee_id,
                    User.is_active.is_(True),
                    or_(
                        User.organization_id == current_user.organization_id,
                        and_(
                            Membership.organization_id == current_user.organization_id,
                            Membership.status == "active",
                        ),
                    ),
                )
            )
            if not u_res.scalars().first():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Assignee does not belong to your organization"
                )
        if project:
            pm_res = await db.execute(
                select(ProjectMember).where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == assignee_id,
                )
            )
            if not pm_res.scalars().first() and project.lead_id != assignee_id:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Assignee must be a member of the selected project"
                )

    # Generate sequential project-specific task number or org-level task number safely under concurrency
    prefix = project.key if project else "TASK"
    now = datetime.now(timezone.utc)
    new_task = None
    max_retries = 5

    for attempt in range(max_retries):
        try:
            async with db.begin_nested():
                # Task.task_number is globally unique across projects/organizations, so scan all
                # existing numbers sharing this prefix to skip past prior deletions & duplicate keys.
                num_q = select(Task.task_number).where(Task.task_number.like(f"{prefix}-%"))
                res_nums = await db.execute(num_q)
                max_num = 100
                prefix_dash = f"{prefix}-"
                for existing_num in res_nums.scalars().all():
                    if existing_num and existing_num.startswith(prefix_dash):
                        try:
                            val = int(existing_num[len(prefix_dash):])
                            if val > max_num:
                                max_num = val
                        except ValueError:
                            pass

                candidate_num = max_num + 1 + attempt
                while True:
                    candidate_str = f"{prefix}-{candidate_num}"
                    existing = await db.execute(select(Task.id).where(Task.task_number == candidate_str))
                    if not existing.scalar():
                        task_number = candidate_str
                        break
                    candidate_num += 1

                new_task = Task(
                    id=task_id,
                    task_number=task_number,
                    title=payload.title.strip(),
                    description=payload.description,
                    status=payload.status or "todo",
                    priority=payload.priority or "medium",
                    task_type=payload.task_type or "feature",
                    story_points=payload.story_points,
                    due_date=payload.due_date,
                    project_id=payload.project_id,
                    assignee_id=assignee_id,
                    reporter_id=assigner_id,
                    organization_id=current_user.organization_id,
                    created_at=now,
                    updated_at=now,
                )
                db.add(new_task)
                await db.flush()
                break
        except IntegrityError as exc:
            if is_unique_constraint_violation(
                exc,
                constraint_names=("tasks_task_number_key", "ix_tasks_task_number", "uq_tasks_task_number"),
                column_tokens=("tasks.task_number", "task_number"),
            ):
                if attempt == max_retries - 1:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Could not generate unique task number due to high concurrency. Please retry.",
                    )
                continue
            raise

    task_activity = TaskActivity(
        id=str(uuid4()),
        task_id=new_task.id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="created",
        field_name=None,
        old_value=None,
        new_value=_sanitize_value(new_task.title),
        meta={"task_number": new_task.task_number, "title": new_task.title},
        created_at=now,
    )
    db.add(task_activity)

    if project:
        activity = ProjectActivity(
            project_id=project.id,
            actor_id=current_user.id,
            action="task_created",
            category="tasks",
            target_type="task",
            target_id=new_task.id,
            target_title=new_task.title,
            details=f"Created task {new_task.task_number}",
            created_at=now,
        )
        db.add(activity)

    # Link related tickets in the same transaction if provided
    target_ticket_ids = []
    p_ticket_ids = getattr(payload, "ticket_ids", None)
    p_ticket_id = getattr(payload, "ticket_id", None)
    if p_ticket_ids:
        target_ticket_ids.extend([tid for tid in p_ticket_ids if tid])
    elif p_ticket_id:
        target_ticket_ids.append(p_ticket_id)

    target_ticket_ids = list(dict.fromkeys(target_ticket_ids))
    if target_ticket_ids:
        t_tickets_res = await db.execute(
            select(Ticket)
            .options(selectinload(Ticket.project))
            .where(Ticket.id.in_(target_ticket_ids))
        )
        t_tickets = t_tickets_res.scalars().all()
        found_ids = {t.id for t in t_tickets}
        missing = set(target_ticket_ids) - found_ids
        if missing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"One or more referenced tickets not found: {list(missing)}"
            )

        for tick in t_tickets:
            if not tick.project or tick.project.organization_id != current_user.organization_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Ticket {tick.ticket_number or tick.id} does not belong to your organization"
                )
            if new_task.project_id and tick.project_id and tick.project_id != new_task.project_id:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Ticket {tick.ticket_number or tick.id} belongs to a different project"
                )
            if not new_task.project_id and tick.project_id:
                new_task.project_id = tick.project_id

            tick.task_id = new_task.id

            act_link = TaskActivity(
                id=str(uuid4()),
                task_id=new_task.id,
                organization_id=current_user.organization_id,
                actor_id=current_user.id,
                action="ticket_linked",
                field_name="task_id",
                old_value=None,
                new_value=tick.ticket_number,
                meta={"ticket_id": tick.id, "ticket_number": tick.ticket_number, "ticket_title": tick.title},
                created_at=now,
            )
            db.add(act_link)

            tick_act = TicketActivity(
                ticket_id=tick.id,
                actor_id=current_user.id,
                action="task_linked",
                old_value=None,
                new_value=new_task.task_number,
                created_at=now,
            )
            db.add(tick_act)

    assign_ws_events = []
    assign_email_recipients: List[EmailRecipient] = []
    actor_name = _get_actor_display_name(current_user)
    if assignee_id and assignee_id != current_user.id:
        can_notify_assignee = True
        if project and is_restricted_project(project):
            authorized_ids = await get_restricted_project_authorized_user_ids(db, project)
            can_notify_assignee = assignee_id in authorized_ids
        if can_notify_assignee:
            assign_ws_events = create_in_app_notifications(
                db,
                organization_id=current_user.organization_id,
                recipient_ids=[assignee_id],
                notif_type="task_assigned",
                title="New Task Assigned to You",
                body=f"{actor_name} assigned task {new_task.task_number} ({new_task.title}) to you",
                actor_id=current_user.id,
                target_id=new_task.id,
                target_type="task",
                target_route=f"/workspace/tasks?task_id={new_task.id}",
            )
            assign_email_recipients = await resolve_authorized_email_recipients(
                db,
                organization_id=current_user.organization_id,
                recipient_ids=[assignee_id],
                event_key="task_assigned",
                notif_type="task_assigned",
                project=project,
                exclude_user_id=current_user.id,
            )

    await db.commit()
    if assign_ws_events:
        await broadcast_notification_events(assign_ws_events)
    if assign_email_recipients:
        await dispatch_assignment_emails(
            assign_email_recipients,
            entity_type="task",
            item_number=new_task.task_number,
            title=new_task.title,
            project_name=project.name if project else "Workspace",
            actor_name=actor_name,
            event_heading="New Task Assigned to You",
            summary_text=f"{actor_name} assigned task {new_task.task_number} ({new_task.title}) to you.",
            target_route=f"/workspace/tasks?task_id={new_task.id}",
            action_label="Open Task",
            priority_or_severity=new_task.priority,
            ack_required=False,
            due_label=new_task.due_date.isoformat() if new_task.due_date else None,
            event_tag="task_assigned",
        )

    # Re-fetch with relationships loaded
    res = await db.execute(
        select(Task)
        .options(
            selectinload(Task.project),
            selectinload(Task.assignee),
            selectinload(Task.reporter),
            selectinload(Task.comments),
            selectinload(Task.attachments),
            selectinload(Task.tickets),
        )
        .where(Task.id == task_id)
    )
    saved_task = res.scalars().first()
    is_ro = await is_effective_project_viewer(db, saved_task.project, current_user)
    task_read = _format_task_read(saved_task, current_user, is_read_only_viewer=is_ro)

    # Real-time broadcast scoped cleanly for restricted projects
    await broadcast_project_ws(
        db,
        saved_task.project,
        current_user.organization_id,
        payload={"event": "task_created", "task": task_read.model_dump(mode="json")},
    )
    act_read = _format_task_activity_read(task_activity, current_user)
    await broadcast_project_ws(
        db,
        saved_task.project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )

    return task_read


@router.patch("/{task_id}", response_model=TaskRead, summary="Update task")
@router.put("/{task_id}", response_model=TaskRead, summary="Update task (PUT)")
async def update_task(
    task_id: str,
    payload: TaskUpdate,
    request: Request,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Update task fields with strict server-side RBAC and field-level permission checks."""
    raw_keys = set()
    try:
        raw_body = await request.json()
        if isinstance(raw_body, dict):
            raw_keys = set(raw_body.keys())
    except Exception:
        raw_keys = set()

    provided_fields = raw_keys if raw_keys else payload.model_fields_set

    # Check for unknown or forbidden fields (e.g. organization_id or arbitrary keys)
    unknown_fields = provided_fields - ALLOWED_TASK_UPDATE_FIELDS
    if unknown_fields:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "task_edit_forbidden",
                "message": f"Unknown or forbidden field(s): {', '.join(sorted(unknown_fields))}"
            }
        )

    t = await _get_authorized_task(
        task_id,
        current_user,
        db,
        options=(
            selectinload(Task.assignee),
            selectinload(Task.reporter),
            selectinload(Task.comments),
            selectinload(Task.attachments),
            selectinload(Task.tickets),
        ),
        require_write=True,
    )

    user_role = normalize_org_role(current_user.role)
    is_admin_or_owner = user_role in ("owner", "admin")
    is_creator = (current_user.id == t.reporter_id)
    is_assignee = (current_user.id == t.assignee_id)

    can_edit_details = is_creator or is_admin_or_owner
    can_change_status = is_creator or is_admin_or_owner or is_assignee

    # Field-level permission enforcement
    has_detail_changes = bool(provided_fields & TASK_DETAIL_FIELDS)
    has_status_changes = bool(provided_fields & TASK_STATUS_FIELDS)

    if has_detail_changes and not can_edit_details:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "task_edit_forbidden",
                "message": "Only the task creator, organization owner, or administrators can edit task details."
            }
        )

    if has_status_changes and not can_change_status:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "task_edit_forbidden",
                "message": "Only the task assignee, creator, organization owner, or administrators can change task status."
            }
        )

    now = datetime.now(timezone.utc)

    old_title = t.title
    old_description = t.description
    old_status = t.status
    old_priority = t.priority
    old_task_type = t.task_type
    old_story_points = t.story_points
    old_due_date = t.due_date
    old_project_id = t.project_id
    old_assignee_id = t.assignee_id
    old_reporter_id = t.reporter_id

    activities_to_broadcast: List[TaskActivity] = []

    def _log_field_activity(
        action: str,
        field_name: Optional[str],
        old_val: Optional[str],
        new_val: Optional[str],
        meta: Optional[dict] = None,
    ):
        act = TaskActivity(
            id=str(uuid4()),
            task_id=t.id,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action=action,
            field_name=field_name,
            old_value=_sanitize_value(old_val, field_name),
            new_value=_sanitize_value(new_val, field_name),
            meta=meta,
            created_at=now,
        )
        db.add(act)
        activities_to_broadcast.append(act)

    if payload.title is not None and "title" in provided_fields:
        new_title = payload.title.strip()
        if new_title != old_title:
            t.title = new_title
            _log_field_activity("field_updated", "title", old_title, new_title)

    if payload.description is not None and "description" in provided_fields:
        if payload.description != old_description:
            t.description = payload.description
            _log_field_activity("field_updated", "description", old_description, payload.description)

    if payload.status is not None and "status" in provided_fields:
        new_status = payload.status.lower().replace("to_do", "todo")
        if new_status != old_status:
            t.status = new_status
            _log_field_activity("status_changed", "status", old_status, new_status)
            if t.project_id:
                activity = ProjectActivity(
                    project_id=t.project_id,
                    actor_id=current_user.id,
                    action="task_status_changed",
                    category="tasks",
                    target_type="task",
                    target_id=t.id,
                    target_title=t.title,
                    details=f"Status changed from {old_status} to {t.status}",
                    created_at=now,
                )
                db.add(activity)

    if payload.priority is not None and "priority" in provided_fields:
        if payload.priority != old_priority:
            t.priority = payload.priority
            _log_field_activity("field_updated", "priority", old_priority, payload.priority)

    if (payload.task_type is not None or payload.type is not None) and bool(provided_fields & {"task_type", "type"}):
        new_type = payload.task_type or payload.type
        if new_type != old_task_type:
            t.task_type = new_type
            _log_field_activity("field_updated", "task_type", old_task_type, new_type)

    if "story_points" in provided_fields:
        if payload.story_points != old_story_points:
            t.story_points = payload.story_points
            _log_field_activity(
                "field_updated",
                "story_points",
                str(old_story_points) if old_story_points is not None else None,
                str(payload.story_points) if payload.story_points is not None else None,
            )

    if "due_date" in provided_fields:
        if payload.due_date != old_due_date:
            t.due_date = payload.due_date
            _log_field_activity(
                "field_updated",
                "due_date",
                old_due_date.isoformat() if old_due_date else None,
                payload.due_date.isoformat() if payload.due_date else None,
            )

    effective_project = t.project
    if payload.project_id is not None and "project_id" in provided_fields:
        effective_project = await get_accessible_project_or_404(
            db,
            payload.project_id,
            current_user,
            allow_org_admin=False,
        )
        if effective_project.id != old_project_id:
            if is_restricted_project(effective_project) and t.assignee_id:
                pm_check = await db.execute(
                    select(ProjectMember.id).where(
                        ProjectMember.project_id == effective_project.id,
                        ProjectMember.user_id == t.assignee_id,
                    )
                )
                if not pm_check.scalars().first() and effective_project.lead_id != t.assignee_id:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Current assignee must be a member of the destination restricted project",
                    )
            t.project_id = effective_project.id
            _log_field_activity("field_updated", "project_id", old_project_id, effective_project.id)

    target_assigner = payload.assigner_id or payload.reporter_id
    if target_assigner is not None and bool(provided_fields & {"assigner_id", "reporter_id"}):
        can_change_assigner = is_admin_or_owner or user_role in ("manager", "lead")
        if target_assigner != current_user.id and not can_change_assigner:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Only workspace leads, managers, or administrators can assign tasks on behalf of another user."
            )
        if target_assigner != current_user.id:
            assigner_res = await db.execute(
                select(User)
                .outerjoin(Membership, Membership.user_id == User.id)
                .where(
                    User.id == target_assigner,
                    or_(
                        User.organization_id == current_user.organization_id,
                        and_(
                            Membership.organization_id == current_user.organization_id,
                            Membership.status == "active",
                        ),
                    ),
                )
            )
            if not assigner_res.scalars().first():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Assigner does not belong to your organization"
                )
        if target_assigner != old_reporter_id:
            t.reporter_id = target_assigner
            _log_field_activity("field_updated", "reporter_id", old_reporter_id, target_assigner)

    reassign_ws_events = []
    reassign_email_recipients: List[EmailRecipient] = []
    reassign_actor_name = _get_actor_display_name(current_user)
    if bool(provided_fields & {"assignee_id", "assigned_to_id"}):
        target_assignee = payload.assignee_id or payload.assigned_to_id
        new_assignee_user = None
        if target_assignee:
            if target_assignee != current_user.id:
                u_res = await db.execute(
                    select(User)
                    .outerjoin(Membership, Membership.user_id == User.id)
                    .where(
                        User.id == target_assignee,
                        User.is_active.is_(True),
                        or_(
                            User.organization_id == current_user.organization_id,
                            and_(
                                Membership.organization_id == current_user.organization_id,
                                Membership.status == "active",
                            ),
                        ),
                    )
                )
                new_assignee_user = u_res.scalars().first()
                if not new_assignee_user:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Assignee does not belong to your organization"
                    )
            else:
                new_assignee_user = current_user
            if effective_project and is_restricted_project(effective_project):
                pm_check = await db.execute(
                    select(ProjectMember.id).where(
                        ProjectMember.project_id == effective_project.id,
                        ProjectMember.user_id == target_assignee,
                    )
                )
                if not pm_check.scalars().first() and effective_project.lead_id != target_assignee:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="Assignee must be a member of the selected restricted project",
                    )

        if target_assignee != old_assignee_id:
            old_assignee_obj = t.assignee
            t.assignee_id = target_assignee
            old_name = _get_actor_display_name(old_assignee_obj) if old_assignee_obj else "Unassigned"
            new_name = _get_actor_display_name(new_assignee_user) if new_assignee_user else "Unassigned"
            _log_field_activity(
                "assignee_changed",
                "assignee_id",
                old_assignee_id,
                target_assignee,
                meta={"old_assignee_name": old_name, "new_assignee_name": new_name}
            )
            if target_assignee and target_assignee != current_user.id:
                can_notify_assignee = True
                if t.project and is_restricted_project(t.project):
                    authorized_ids = await get_restricted_project_authorized_user_ids(db, t.project)
                    can_notify_assignee = target_assignee in authorized_ids
                if can_notify_assignee:
                    actor_name = _get_actor_display_name(current_user)
                    reassign_ws_events = create_in_app_notifications(
                        db,
                        organization_id=current_user.organization_id,
                        recipient_ids=[target_assignee],
                        notif_type="task_assigned",
                        title="Task Assigned to You",
                        body=f"{actor_name} assigned task {t.task_number} ({t.title}) to you",
                        actor_id=current_user.id,
                        target_id=t.id,
                        target_type="task",
                        target_route=f"/workspace/tasks?task_id={t.id}",
                    )
                    reassign_email_recipients = await resolve_authorized_email_recipients(
                        db,
                        organization_id=current_user.organization_id,
                        recipient_ids=[target_assignee],
                        event_key="task_assigned",
                        notif_type="task_assigned",
                        project=effective_project,
                        exclude_user_id=current_user.id,
                    )

    t.updated_at = now
    await db.commit()
    if reassign_ws_events:
        await broadcast_notification_events(reassign_ws_events)
    if reassign_email_recipients:
        await dispatch_assignment_emails(
            reassign_email_recipients,
            entity_type="task",
            item_number=t.task_number,
            title=t.title,
            project_name=effective_project.name if effective_project else "Workspace",
            actor_name=reassign_actor_name,
            event_heading="Task Assigned to You",
            summary_text=f"{reassign_actor_name} assigned task {t.task_number} ({t.title}) to you.",
            target_route=f"/workspace/tasks?task_id={t.id}",
            action_label="Open Task",
            priority_or_severity=t.priority,
            ack_required=False,
            due_label=t.due_date.isoformat() if t.due_date else None,
            event_tag="task_assigned",
        )

    # Re-fetch with relationships loaded
    refetch = await db.execute(
        select(Task)
        .options(
            selectinload(Task.project),
            selectinload(Task.assignee),
            selectinload(Task.reporter),
            selectinload(Task.comments),
            selectinload(Task.attachments),
            selectinload(Task.tickets),
        )
        .where(Task.id == task_id)
    )
    updated_task = refetch.scalars().first()
    is_ro = await is_effective_project_viewer(db, updated_task.project, current_user)
    task_read = _format_task_read(updated_task, current_user, is_read_only_viewer=is_ro)

    await broadcast_project_ws(
        db,
        updated_task.project,
        current_user.organization_id,
        payload={"event": "task_updated", "task": task_read.model_dump(mode="json")},
    )
    for act in activities_to_broadcast:
        act_read = _format_task_activity_read(act, current_user)
        await broadcast_project_ws(
            db,
            updated_task.project,
            current_user.organization_id,
            payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
        )
    return task_read


@router.patch("/{task_id}/status", response_model=TaskRead, summary="Change task status")
@router.put("/{task_id}/status", response_model=TaskRead, summary="Change task status (PUT)")
async def change_task_status(
    task_id: str,
    payload: TaskStatusChange,
    request: Request,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Change status of a task and broadcast event."""
    try:
        raw_body = await request.json()
        if isinstance(raw_body, dict):
            extra_keys = set(raw_body.keys()) - {"status"}
            if extra_keys:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "task_edit_forbidden",
                        "message": f"Only status field is permitted on this endpoint. Disallowed: {', '.join(sorted(extra_keys))}"
                    }
                )
    except HTTPException:
        raise
    except Exception:
        pass

    t = await _get_authorized_task(task_id, current_user, db, require_write=True)

    user_role = normalize_org_role(current_user.role)
    is_admin_or_owner = user_role in ("owner", "admin")
    is_creator = (current_user.id == t.reporter_id)
    is_assignee = (current_user.id == t.assignee_id)

    if not (is_creator or is_admin_or_owner or is_assignee):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "task_edit_forbidden",
                "message": "Only the task assignee, creator, organization owner, or administrators can change task status."
            }
        )

    res = await update_task(task_id, TaskUpdate(status=payload.status), request=request, current_user=current_user, db=db)
    await broadcast_project_ws(
        db,
        t.project,
        current_user.organization_id,
        payload={"event": "task_status_changed", "task_id": task_id, "status": payload.status},
    )
    return res


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete task")
async def delete_task(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete task and broadcast deletion event (restricted to creator, owner, or admin)."""
    t = await _get_authorized_task(task_id, current_user, db, require_write=True)

    user_role = normalize_org_role(current_user.role)
    is_admin_or_owner = user_role in ("owner", "admin")
    is_creator = (current_user.id == t.reporter_id)

    if not (is_creator or is_admin_or_owner):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "task_edit_forbidden",
                "message": "Only the task creator, organization owner, or administrators can delete tasks."
            }
        )

    # Deleting a task keeps its tickets (task_id becomes null) and logs it
    now_utc = datetime.now(timezone.utc)
    t_ticks = await db.execute(select(Ticket).where(Ticket.task_id == t.id))
    linked_tickets = t_ticks.scalars().all()
    for tk in linked_tickets:
        tk.task_id = None
        act = TicketActivity(
            ticket_id=tk.id,
            actor_id=current_user.id,
            action="task_unlinked",
            old_value=t.task_number,
            new_value=None,
            created_at=now_utc,
        )
        db.add(act)

    if t.project_id:
        activity = ProjectActivity(
            project_id=t.project_id,
            actor_id=current_user.id,
            action="task_deleted",
            category="tasks",
            target_type="task",
            target_id=t.id,
            target_title=t.title,
            details=f"Deleted task {t.task_number}",
            created_at=datetime.now(timezone.utc),
        )
        db.add(activity)
    else:
        audit = AuditLog(
            organization_id=t.organization_id,
            actor_id=current_user.id,
            action="task_deleted",
            details=f"Deleted task {t.task_number}: {t.title}",
            created_at=datetime.now(timezone.utc),
        )
        db.add(audit)

    precomputed_recipients = (
        await get_restricted_project_authorized_user_ids(db, t.project, include_admins=False)
        if t.project and is_restricted_project(t.project)
        else None
    )

    await db.delete(t)
    await db.commit()

    await broadcast_project_ws(
        db,
        None,
        current_user.organization_id,
        payload={"event": "task_deleted", "task_id": task_id},
        precomputed_user_ids=precomputed_recipients,
    )


# ---------------------------------------------------------------------------
# Comments (Scoped to Organization)
# ---------------------------------------------------------------------------

def _build_comment_read(c: TaskComment) -> TaskCommentRead:
    author = getattr(c, "author", None)
    author_name = "Deleted user"
    author_avatar = None
    author_role = None
    author_actor = None
    if author:
        author_name = (author.display_name or author.full_name or "").strip() or "Deleted user"
        author_avatar = author.avatar_url
        author_role = author.role
        author_actor = ActorSchema(
            id=author.id,
            full_name=author_name,
            display_name=author.display_name or author_name,
            avatar_url=author.avatar_url,
            role=author.role,
        )
    elif c.author_id:
        author_name = "Deleted user"
        author_actor = ActorSchema(
            id=c.author_id,
            full_name="Deleted user",
            display_name="Deleted user",
            avatar_url=None,
            role=None,
        )
    return TaskCommentRead(
        id=c.id,
        body=c.body,
        task_id=c.task_id,
        author_id=c.author_id,
        author_name=author_name,
        author_avatar=author_avatar,
        author_role=author_role,
        author=author_actor,
        created_at=c.created_at,
        updated_at=c.updated_at,
    )


@router.get("/{task_id}/comments", response_model=List[TaskCommentRead], summary="List task comments")
async def list_comments(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """List comments for a task in user's organization."""
    await _get_authorized_task(task_id, current_user, db)

    res = await db.execute(
        select(TaskComment)
        .options(selectinload(TaskComment.author))
        .where(TaskComment.task_id == task_id)
        .order_by(TaskComment.created_at.asc())
    )
    comments = res.scalars().all()
    return [_build_comment_read(c) for c in comments]


@router.post("/{task_id}/comments", response_model=TaskCommentRead, status_code=status.HTTP_201_CREATED, summary="Add comment")
async def add_comment(
    task_id: str,
    payload: TaskCommentCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Add a new comment to a task."""
    task = await _get_authorized_task(task_id, current_user, db, require_write=True)

    cid = str(uuid4())
    now = datetime.now(timezone.utc)
    c_obj = TaskComment(
        id=cid,
        task_id=task_id,
        author_id=current_user.id,
        body=payload.body,
        created_at=now,
    )
    db.add(c_obj)

    # Activity recorded in the same transaction
    act = TaskActivity(
        id=str(uuid4()),
        task_id=task_id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="comment_added",
        field_name=None,
        old_value=None,
        new_value=_sanitize_value(payload.body),
        meta={"comment_id": cid, "snippet": _sanitize_value(payload.body[:100])},
        created_at=now,
    )
    db.add(act)
    await db.commit()

    c_res = await db.execute(
        select(TaskComment).options(selectinload(TaskComment.author)).where(TaskComment.id == cid)
    )
    saved_comment = c_res.scalars().first()
    comment_read = _build_comment_read(saved_comment)

    await broadcast_project_ws(
        db,
        task.project,
        current_user.organization_id,
        payload={"event": "comment_added", "task_id": task_id, "comment": comment_read.model_dump(mode="json")},
    )
    act_read = _format_task_activity_read(act, current_user)
    await broadcast_project_ws(
        db,
        task.project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )
    return comment_read


@router.patch("/{task_id}/comments/{comment_id}", response_model=TaskCommentRead, summary="Edit comment")
@router.put("/{task_id}/comments/{comment_id}", response_model=TaskCommentRead, summary="Edit comment (PUT)")
async def update_comment(
    task_id: str,
    comment_id: str,
    payload: TaskCommentUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Edit comment body."""
    task = await _get_authorized_task(task_id, current_user, db, require_write=True)

    c_res = await db.execute(
        select(TaskComment).options(selectinload(TaskComment.author)).where(TaskComment.id == comment_id, TaskComment.task_id == task_id)
    )
    comment = c_res.scalars().first()
    if not comment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")

    user_role = (current_user.role or "").lower().strip()
    is_admin_or_owner = user_role in ("owner", "admin")
    is_author = (current_user.id == comment.author_id)
    if not (is_author or is_admin_or_owner):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot edit another user's comment")

    old_body = comment.body
    now = datetime.now(timezone.utc)
    comment.body = payload.body
    comment.updated_at = now

    act = TaskActivity(
        id=str(uuid4()),
        task_id=task_id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="comment_edited",
        field_name=None,
        old_value=_sanitize_value(old_body),
        new_value=_sanitize_value(payload.body),
        meta={"comment_id": comment_id, "snippet": _sanitize_value(payload.body[:100])},
        created_at=now,
    )
    db.add(act)
    await db.commit()

    comment_read = _build_comment_read(comment)
    await broadcast_project_ws(
        db,
        task.project,
        current_user.organization_id,
        payload={"event": "comment_updated", "task_id": task_id, "comment": comment_read.model_dump(mode="json")},
    )
    act_read = _format_task_activity_read(act, current_user)
    await broadcast_project_ws(
        db,
        task.project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )
    return comment_read


@router.delete("/{task_id}/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete comment")
async def delete_comment(
    task_id: str,
    comment_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a task comment."""
    task = await _get_authorized_task(task_id, current_user, db, require_write=True)

    c_res = await db.execute(
        select(TaskComment).where(TaskComment.id == comment_id, TaskComment.task_id == task_id)
    )
    comment = c_res.scalars().first()
    if not comment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Comment not found")

    user_role = (current_user.role or "").lower().strip()
    is_admin_or_owner = user_role in ("owner", "admin")
    is_author = (current_user.id == comment.author_id)
    if not (is_author or is_admin_or_owner):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot delete another user's comment")

    now = datetime.now(timezone.utc)
    act = TaskActivity(
        id=str(uuid4()),
        task_id=task_id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="comment_deleted",
        field_name=None,
        old_value=_sanitize_value(comment.body),
        new_value=None,
        meta={"comment_id": comment_id},
        created_at=now,
    )
    db.add(act)
    await db.delete(comment)
    await db.commit()

    await broadcast_project_ws(
        db,
        task.project,
        current_user.organization_id,
        payload={"event": "comment_deleted", "task_id": task_id, "comment_id": comment_id},
    )
    act_read = _format_task_activity_read(act, current_user)
    await broadcast_project_ws(
        db,
        task.project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )


# ---------------------------------------------------------------------------
# Attachments (Scoped to Organization)
# ---------------------------------------------------------------------------

def _format_task_attachment_read(a: TaskAttachment) -> TaskAttachmentRead:
    return TaskAttachmentRead(
        id=a.id,
        filename=a.filename,
        file_size=a.file_size,
        mime_type=a.mime_type,
        storage_key=a.storage_key,
        file_url=f"/api/v1/tasks/{a.task_id}/attachments/{a.id}/download",
        uploader_id=a.uploader_id,
        task_id=a.task_id,
        created_at=a.created_at,
    )


def _resolve_task_attachment_legacy_path(att: TaskAttachment) -> Optional[str]:
    try:
        clean_key = validate_object_key(att.storage_key)
    except StorageError:
        return None
    base_dir = os.path.abspath(settings.UPLOAD_DIR or "./uploads")
    candidate = os.path.abspath(os.path.join(base_dir, clean_key))
    if candidate.startswith(base_dir):
        return candidate
    return None


@router.get("/{task_id}/attachments", response_model=List[TaskAttachmentRead], summary="List task attachments")
async def list_attachments(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """List file attachment metadata for a task."""
    await _get_authorized_task(task_id, current_user, db)

    res = await db.execute(
        select(TaskAttachment).where(TaskAttachment.task_id == task_id).order_by(TaskAttachment.created_at.asc())
    )
    attachments = res.scalars().all()
    return [_format_task_attachment_read(a) for a in attachments]


@router.post("/{task_id}/attachments/upload", response_model=TaskAttachmentRead, status_code=status.HTTP_201_CREATED, summary="Upload task attachment")
async def upload_task_attachment(
    task_id: str,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Secure multipart binary upload for a task attachment stored via configured object storage."""
    from backend.app.routes.tickets import check_upload_rate_limit, validate_file_content

    check_upload_rate_limit(current_user.id)
    task = await _get_authorized_task(task_id, current_user, db, require_write=True)

    safe_name = sanitize_filename(file.filename, default="attachment.bin")
    ext = Path(safe_name).suffix.lower()
    allowed_exts = set(getattr(settings, "ATTACHMENT_ALLOWED_EXTENSIONS", [
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".txt", ".log", ".csv", ".json"
    ]))
    if ext not in allowed_exts:
        await file.close()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": f"File extension '{ext}' is not permitted."},
        )

    max_size = getattr(settings, "ATTACHMENT_MAX_FILE_SIZE_BYTES", 10 * 1024 * 1024)
    full_content = await read_upload_bytes(file, max_size)
    detected_mime = validate_file_content(full_content, ext)

    aid = str(uuid4())
    org_id = task.organization_id or (task.project.organization_id if task.project else current_user.organization_id)
    project_id = task.project_id or "workspace"
    object_key = build_task_attachment_key(org_id, project_id, task.id, aid, safe_name)

    try:
        await storage_service.put_bytes(
            object_key,
            full_content,
            content_type=detected_mime,
            metadata={"org_id": org_id, "task_id": task.id},
        )
    except StorageError as exc:
        raise exc.to_http_exception() from exc

    now = datetime.now(timezone.utc)
    a_obj = TaskAttachment(
        id=aid,
        filename=safe_name,
        file_size=len(full_content),
        mime_type=detected_mime,
        storage_key=object_key,
        task_id=task.id,
        uploader_id=current_user.id,
        created_at=now,
    )
    db.add(a_obj)

    act = TaskActivity(
        id=str(uuid4()),
        task_id=task.id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="attachment_added",
        field_name=None,
        old_value=None,
        new_value=_sanitize_value(safe_name),
        meta={"attachment_id": aid, "filename": safe_name, "file_size": len(full_content)},
        created_at=now,
    )
    db.add(act)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        try:
            await storage_service.delete(object_key)
        except Exception:
            pass
        raise

    att_read = _format_task_attachment_read(a_obj)
    act_read = _format_task_activity_read(act, current_user)
    await broadcast_project_ws(
        db,
        task.project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )
    return att_read


@router.get("/{task_id}/attachments/{attachment_id}/download", summary="Download task attachment")
async def download_task_attachment(
    task_id: str,
    attachment_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Stream task attachment bytes with attachment disposition after verifying task/project authorization."""
    await _get_authorized_task(task_id, current_user, db)
    res = await db.execute(
        select(TaskAttachment).where(TaskAttachment.id == attachment_id, TaskAttachment.task_id == task_id)
    )
    attachment = res.scalars().first()
    if not attachment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")

    try:
        clean_key = validate_object_key(attachment.storage_key)
        obj = await storage_service.get_bytes(
            clean_key,
            legacy_local_path=_resolve_task_attachment_legacy_path(attachment),
            default_content_type=attachment.mime_type or "application/octet-stream",
        )
    except StorageError as exc:
        if exc.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "not_found", "message": "Attachment file not found in storage"},
            ) from exc
        raise exc.to_http_exception() from exc

    return build_binary_response(obj, filename=attachment.filename, inline=False)


@router.get("/{task_id}/attachments/{attachment_id}/preview", summary="Preview task attachment")
async def preview_task_attachment(
    task_id: str,
    attachment_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Stream task attachment bytes inline when previewable after verifying task/project authorization."""
    await _get_authorized_task(task_id, current_user, db)
    res = await db.execute(
        select(TaskAttachment).where(TaskAttachment.id == attachment_id, TaskAttachment.task_id == task_id)
    )
    attachment = res.scalars().first()
    if not attachment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")

    media_type = resolve_safe_inline_preview_media_type(attachment.filename)
    if not media_type:
        ext = Path(attachment.filename or "").suffix.lower()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "preview_not_supported",
                "message": f"Inline preview is not supported for '{ext or 'this'}' files.",
            },
        )

    try:
        clean_key = validate_object_key(attachment.storage_key)
        obj = await storage_service.get_bytes(
            clean_key,
            legacy_local_path=_resolve_task_attachment_legacy_path(attachment),
            default_content_type=media_type,
        )
    except StorageError as exc:
        if exc.status_code == 404:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "not_found", "message": "Attachment file not found in storage"},
            ) from exc
        raise exc.to_http_exception() from exc

    return build_binary_response(
        obj,
        filename=attachment.filename,
        inline=True,
        media_type_override=media_type,
    )


@router.post("/{task_id}/attachments", response_model=TaskAttachmentRead, status_code=status.HTTP_201_CREATED, summary="Register attachment metadata")
async def register_attachment(
    task_id: str,
    payload: TaskAttachmentCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Register attachment metadata after upload."""
    task = await _get_authorized_task(task_id, current_user, db, require_write=True)

    safe_filename = sanitize_filename(payload.filename, default="attachment.bin")
    try:
        clean_key = validate_object_key(payload.storage_key)
    except StorageError as exc:
        raise exc.to_http_exception() from exc
    task_org_id = task.organization_id or (task.project.organization_id if task.project else current_user.organization_id)
    if not is_valid_task_storage_key(clean_key, task_org_id, task.id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_storage_key",
                "message": "Storage key must belong to the target task and active organization.",
            },
        )
    if payload.file_size < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File size cannot be negative")

    aid = str(uuid4())
    now = datetime.now(timezone.utc)
    a_obj = TaskAttachment(
        id=aid,
        filename=safe_filename,
        file_size=payload.file_size,
        mime_type=payload.mime_type,
        storage_key=clean_key,
        task_id=task_id,
        uploader_id=current_user.id,
        created_at=now,
    )
    db.add(a_obj)

    # Activity recorded in the same transaction
    act = TaskActivity(
        id=str(uuid4()),
        task_id=task_id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="attachment_added",
        field_name=None,
        old_value=None,
        new_value=_sanitize_value(safe_filename),
        meta={"attachment_id": aid, "filename": safe_filename, "file_size": payload.file_size},
        created_at=now,
    )
    db.add(act)
    await db.commit()

    att_read = _format_task_attachment_read(a_obj)
    act_read = _format_task_activity_read(act, current_user)
    await broadcast_project_ws(
        db,
        task.project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )
    return att_read


@router.delete("/{task_id}/attachments/{attachment_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete attachment")
async def delete_attachment(
    task_id: str,
    attachment_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a task attachment and its stored object."""
    task = await _get_authorized_task(task_id, current_user, db, require_write=True)

    a_res = await db.execute(
        select(TaskAttachment).where(TaskAttachment.id == attachment_id, TaskAttachment.task_id == task_id)
    )
    attachment = a_res.scalars().first()
    if not attachment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")

    user_role = (current_user.role or "").lower().strip()
    is_admin_or_owner = user_role in ("owner", "admin")
    is_uploader = (current_user.id == attachment.uploader_id)
    is_creator = (current_user.id == task.reporter_id)
    if not (is_uploader or is_creator or is_admin_or_owner):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot delete this attachment")

    try:
        clean_key = validate_object_key(attachment.storage_key)
    except StorageError:
        clean_key = None
    legacy_path = _resolve_task_attachment_legacy_path(attachment) if clean_key else None

    if clean_key:
        try:
            validate_storage_configuration()
        except StorageError as exc:
            raise exc.to_http_exception() from exc

    now = datetime.now(timezone.utc)
    task_project = task.project
    act = TaskActivity(
        id=str(uuid4()),
        task_id=task_id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="attachment_removed",
        field_name=None,
        old_value=_sanitize_value(attachment.filename),
        new_value=None,
        meta={"attachment_id": attachment_id, "filename": attachment.filename},
        created_at=now,
    )
    db.add(act)
    await db.delete(attachment)
    await db.commit()

    act_read = _format_task_activity_read(act, current_user)
    await broadcast_project_ws(
        db,
        task_project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )

    if clean_key:
        try:
            await storage_service.delete(clean_key, legacy_local_path=legacy_path)
        except StorageError as exc:
            raise_post_commit_cleanup_failure("Task attachment", attachment_id, exc)


# ---------------------------------------------------------------------------
# Ticket Linking (Task 1 & Task 3)
# ---------------------------------------------------------------------------

@router.post("/{task_id}/tickets", summary="Link ticket to task")
@router.post("/{task_id}/tickets/{ticket_id}", summary="Link ticket to task by path ID")
async def link_ticket(
    task_id: str,
    ticket_id: Optional[str] = None,
    payload: Optional[LinkTicketRequest] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Link an organization ticket to this task."""
    target_ticket_id = ticket_id or (payload.ticket_id if payload else None)
    if not target_ticket_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="ticket_id is required")

    task = await _get_authorized_task(task_id, current_user, db, require_write=True)

    tick_res = await db.execute(
        select(Ticket)
        .options(selectinload(Ticket.project))
        .where(Ticket.id == target_ticket_id)
    )
    ticket = tick_res.scalars().first()
    if not ticket or not await is_project_accessible(db, ticket.project, current_user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Ticket not found")
    await ensure_project_write_access(db, ticket.project, current_user, action_label="link tickets to tasks")

    # If task has a project, ticket must belong to the same project
    if task.project_id and ticket.project_id and ticket.project_id != task.project_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Ticket must belong to the same project as the task"
        )
    if not task.project_id and ticket.project_id:
        task.project_id = ticket.project_id

    # If already linked to this task, return early
    if ticket.task_id == task.id:
        return {"status": "ok", "message": "Ticket already linked to this task", "task_id": task.id, "ticket_id": ticket.id}

    ticket.task_id = task.id
    now = datetime.now(timezone.utc)
    act = TaskActivity(
        id=str(uuid4()),
        task_id=task.id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="ticket_linked",
        field_name="task_id",
        old_value=None,
        new_value=ticket.ticket_number,
        meta={"ticket_id": ticket.id, "ticket_number": ticket.ticket_number, "ticket_title": ticket.title},
        created_at=now,
    )
    db.add(act)

    # Record TicketActivity on the linked ticket
    t_act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="task_linked",
        old_value=None,
        new_value=task.task_number,
        created_at=now,
    )
    db.add(t_act)
    await db.commit()

    act_read = _format_task_activity_read(act, current_user)
    await broadcast_project_ws(
        db,
        task.project or ticket.project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )
    return {"status": "linked", "task_id": task.id, "ticket_id": ticket.id, "ticket_number": ticket.ticket_number}


@router.get("/{task_id}/tickets", response_model=TaskTicketListResponse, summary="Get tickets linked to task")
async def get_task_tickets(
    task_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=50),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get paginated tickets linked to this task, organization and restricted-project scoped.
    """
    await _get_authorized_task(task_id, current_user, db)
    accessible_project_ids = await get_accessible_project_ids(db, current_user, allow_org_admin=False)

    count_res = await db.execute(
        select(func.count(Ticket.id))
        .join(Ticket.project)
        .where(
            Ticket.task_id == task_id,
            Project.organization_id == current_user.organization_id,
            Ticket.project_id.in_(accessible_project_ids),
        )
    )
    total = count_res.scalar() or 0

    stmt = (
        select(Ticket)
        .options(
            joinedload(Ticket.assignee),
            joinedload(Ticket.reporter),
            joinedload(Ticket.assigner),
            joinedload(Ticket.project).joinedload(Project.sla_policy),
            joinedload(Ticket.task).joinedload(Task.assignee),
            joinedload(Ticket.task).joinedload(Task.project),
            noload(Ticket.comments),
            noload(Ticket.attachments),
            noload(Ticket.activities),
            noload(Ticket.handoffs),
        )
        .join(Ticket.project)
        .where(
            Ticket.task_id == task_id,
            Project.organization_id == current_user.organization_id,
            Ticket.project_id.in_(accessible_project_ids),
        )
        .order_by(desc(Ticket.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    res = await db.execute(stmt)
    tickets = res.unique().scalars().all()

    items = [TicketRead.model_validate(tk) for tk in tickets]
    return TaskTicketListResponse(items=items, total=total, page=page, page_size=page_size)


@router.delete("/{task_id}/tickets/{ticket_id}", summary="Unlink ticket from task")
async def unlink_ticket(
    task_id: str,
    ticket_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Unlink a ticket from this task."""
    task = await _get_authorized_task(task_id, current_user, db, require_write=True)

    tick_res = await db.execute(
        select(Ticket)
        .options(selectinload(Ticket.project))
        .where(Ticket.id == ticket_id)
    )
    ticket = tick_res.scalars().first()
    if not ticket or ticket.task_id != task.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Linked ticket not found")

    ticket.task_id = None
    now = datetime.now(timezone.utc)
    act = TaskActivity(
        id=str(uuid4()),
        task_id=task.id,
        organization_id=current_user.organization_id,
        actor_id=current_user.id,
        action="ticket_unlinked",
        field_name="task_id",
        old_value=ticket.ticket_number,
        new_value=None,
        meta={"ticket_id": ticket.id, "ticket_number": ticket.ticket_number, "ticket_title": ticket.title},
        created_at=now,
    )
    db.add(act)

    t_act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="task_unlinked",
        old_value=task.task_number,
        new_value=None,
        created_at=now,
    )
    db.add(t_act)
    await db.commit()

    act_read = _format_task_activity_read(act, current_user)
    await broadcast_project_ws(
        db,
        task.project or ticket.project,
        current_user.organization_id,
        payload={"event": "task_activity", "activity": act_read.model_dump(mode="json")},
    )
    return {"status": "unlinked", "task_id": task.id, "ticket_id": ticket.id}


# ---------------------------------------------------------------------------
# Task Activity Log (Task 3)
# ---------------------------------------------------------------------------

@router.get("/{task_id}/activity", response_model=TaskActivityListResponse, summary="Get task activity log")
async def get_task_activity(
    task_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=50),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get paginated task activity log, newest first, max page size 50.
    Scoped to current user's organization and only visible to authorized viewers.
    """
    await _get_authorized_task(task_id, current_user, db)

    count_res = await db.execute(
        select(func.count(TaskActivity.id)).where(
            TaskActivity.task_id == task_id,
            TaskActivity.organization_id == current_user.organization_id,
        )
    )
    total = count_res.scalar() or 0

    stmt = (
        select(TaskActivity)
        .options(selectinload(TaskActivity.actor))
        .where(
            TaskActivity.task_id == task_id,
            TaskActivity.organization_id == current_user.organization_id,
        )
        .order_by(desc(TaskActivity.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    res = await db.execute(stmt)
    activities = res.scalars().all()

    items = [_format_task_activity_read(act, act.actor) for act in activities]
    return TaskActivityListResponse(items=items, total=total, page=page, page_size=page_size)


# ---------------------------------------------------------------------------
# WebSocket Endpoint (Authenticated and Scoped)
# ---------------------------------------------------------------------------

@router.websocket("/ws")
@router.websocket("/ws/{workspace_id}")
async def tasks_ws(
    websocket: WebSocket,
    workspace_id: Optional[str] = None,
    db: Optional[AsyncSession] = Depends(ws_no_db),
):
    """
    Authenticated real-time task event stream scoped to user's organization workspace.
    """
    async with open_ws_db_session(websocket, db) as auth_db:
        user = await authenticate_ws(websocket, None, auth_db, required_workspace_id=workspace_id)
        if not user:
            return
        user_id = user.id
        target_ws = user.organization_id or workspace_id

    await ws_manager.connect(websocket, target_ws, user_id=user_id)
    try:
        while True:
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=45.0)
            except asyncio.TimeoutError:
                if not await revalidate_ws_membership(
                    websocket, user_id, target_ws, db, min_interval_seconds=45
                ):
                    break
                continue
            if not await revalidate_ws_membership(websocket, user_id, target_ws, db):
                break
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        ws_manager.disconnect(websocket, target_ws, user_id=user_id)
