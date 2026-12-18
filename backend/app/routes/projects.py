import json
import re
import uuid
from typing import List, Optional, Dict, Any
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select, or_, and_, desc, func, delete, case, exists
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload, joinedload, noload
from sqlalchemy.ext.asyncio import AsyncSession
from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user, get_current_user_id, require_roles
from backend.app.core.websockets import ws_manager
from backend.app.utils.db_errors import is_unique_constraint_violation
from backend.app.utils.email_validation import normalize_email_for_lookup
from backend.app.services.membership_auth import (
    get_user_org_role_sync,
    normalize_org_role,
    resolve_user_membership_context,
)
from backend.app.services.project_auth import (
    RESTRICTED_PROJECT_VISIBILITIES,
    accessible_project_filter,
    broadcast_project_ws,
    ensure_project_write_access,
    get_accessible_project_or_404,
    get_restricted_project_authorized_user_ids,
    has_project_role_or_org_role,
    is_effective_project_viewer,
    is_project_accessible,
    is_restricted_project,
    normalize_project_visibility,
)
from backend.app.services.sla import (
    _parse_sla_config_dict,
    parse_and_validate_sla_thresholds,
    resolve_effective_sla_policy,
)
from backend.app.models import (
    AuditLog,
    Membership,
    Project,
    ProjectMember,
    ProjectInvitation,
    ProjectSLAPolicy,
    Task,
    Ticket,
    User,
    Organization,
    Discussion,
    ProjectFile,
    ProjectActivity,
    ProjectMilestone,
    ProjectSprint,
    WorkspaceSetting,
)
from backend.app.schemas import (
    ProjectCreate,
    ProjectUpdate,
    ProjectRead,
    ProjectSLAPolicyRead,
    ProjectSLAPolicyUpdate,
    ProjectMetrics,
    ProjectMemberCreate,
    ProjectMemberUpdate,
    ProjectMemberRead,
    ProjectInvitationRead,
    ProjectOverviewSummary,
    ProjectSprintRead,
    ProjectMilestoneCreate,
    ProjectMilestoneUpdate,
    ProjectMilestoneRead,
    ProjectTimelineResponse,
    TimelineTaskRead,
    TaskRead,
    TicketRead,
    ProjectActivityRead,
    UserRead,
)

router = APIRouter()


def generate_key_from_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9\s]", "", name).strip()
    words = cleaned.split()
    if len(words) == 1:
        return words[0][:6].upper()
    letters = [w[0] for w in words]
    if len(letters) < 4:
        first_word = words[0][: 4 - len(letters) + 1]
        return (first_word + "".join(w[0] for w in words[1:])).upper()[:6]
    return "".join(letters)[:6].upper()


def check_project_lead_or_org_admin(project: Project, current_user: User):
    """
    RBAC rule: only the project lead, an organization admin, or owner
    can invite, change roles, or remove members. Returns 403 for everyone else.
    """
    is_org_admin_or_owner = (current_user.role or "").lower() in ("owner", "admin")
    is_project_lead = project.lead_id == current_user.id
    if not (is_org_admin_or_owner or is_project_lead):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only the project lead, an organization admin, or owner can manage project members."
        )


async def calculate_project_metrics(project_id: str, db: AsyncSession, organization_id: Optional[str] = None) -> ProjectMetrics:
    task_filter = [Task.project_id == project_id]
    ticket_filter = [Ticket.project_id == project_id]
    disc_filter = [Discussion.project_id == project_id]
    file_filter = [ProjectFile.project_id == project_id]

    if organization_id:
        task_filter.append(Task.organization_id == organization_id)

    metrics_stmt = select(
        select(func.count(Task.id)).where(*task_filter).scalar_subquery().label("total_tasks"),
        select(func.count(Task.id)).where(
            *task_filter,
            func.lower(Task.status).in_(["done", "completed", "resolved"])
        ).scalar_subquery().label("completed_tasks"),
        select(func.count(Ticket.id)).where(
            *ticket_filter,
            ~func.lower(Ticket.status).in_(["closed", "resolved"])
        ).scalar_subquery().label("open_tickets"),
        select(func.count(Ticket.id)).where(
            *ticket_filter,
            func.lower(Ticket.severity) == "blocker",
            func.lower(Ticket.status) != "closed"
        ).scalar_subquery().label("blocker_tickets"),
        select(func.count(Ticket.id)).where(
            *ticket_filter,
            func.lower(Ticket.severity) == "critical",
            func.lower(Ticket.status) != "closed"
        ).scalar_subquery().label("critical_tickets"),
        select(func.count(Discussion.id)).where(*disc_filter).scalar_subquery().label("total_discussions"),
        select(func.count(ProjectFile.id)).where(*file_filter).scalar_subquery().label("total_files"),
    )
    row = (await db.execute(metrics_stmt)).one()

    def _to_int(val):
        try:
            return int(val)
        except (TypeError, ValueError):
            return 0

    total_tasks = _to_int(getattr(row, "total_tasks", 0))
    completed_tasks = _to_int(getattr(row, "completed_tasks", 0))
    sprint_progress = round((completed_tasks / total_tasks * 100)) if total_tasks > 0 else 0
    open_tickets = _to_int(getattr(row, "open_tickets", 0))
    blocker_tickets = _to_int(getattr(row, "blocker_tickets", 0))
    critical_tickets = _to_int(getattr(row, "critical_tickets", 0))
    total_discussions = _to_int(getattr(row, "total_discussions", 0))
    total_files = _to_int(getattr(row, "total_files", 0))

    attention_severity = None
    attention_text = None
    if blocker_tickets > 0:
        attention_severity = "blocker"
        attention_text = f"{blocker_tickets} Blocker"
    elif critical_tickets > 0:
        attention_severity = "critical"
        attention_text = f"{critical_tickets} Critical"

    return ProjectMetrics(
        total_tasks=total_tasks,
        completed_tasks=completed_tasks,
        open_tickets=open_tickets,
        blocker_tickets=blocker_tickets,
        critical_tickets=critical_tickets,
        sprint_progress=sprint_progress,
        total_discussions=total_discussions,
        total_files=total_files,
        attention_severity=attention_severity,
        attention_text=attention_text,
    )


@router.get("", response_model=List[ProjectRead])
@router.get("/", response_model=List[ProjectRead], include_in_schema=False)
async def list_projects(
    search: Optional[str] = Query(None, description="Search term for title, description, key"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by status (all, active, planning, on_hold, completed, archived)"),
    lead_id: Optional[str] = Query(None, description="Filter by project lead user ID"),
    scope: Optional[str] = Query(None, description="Filter by visibility scope (organization, restricted)"),
    sort: Optional[str] = Query("updated_at", description="Sort order: updated_at, name, created_at, progress"),
    include_archived: bool = Query(False, description="Whether to include archived projects"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    List all projects in the caller's organization.
    Guarantees strict tenant isolation and batches metrics computation (no N+1).
    """
    query = select(Project).options(
        selectinload(Project.lead),
        selectinload(Project.members).selectinload(ProjectMember.user),
        selectinload(Project.invitations).selectinload(ProjectInvitation.invited_by),
    ).where(*accessible_project_filter(current_user, allow_org_admin=False))

    if not include_archived and (not status_filter or status_filter.lower() != "archived"):
        query = query.where(Project.is_archived.is_(False))

    if search:
        search_term = f"%{search.strip()}%"
        query = query.where(
            or_(
                Project.name.ilike(search_term),
                Project.key.ilike(search_term),
                Project.description.ilike(search_term),
            )
        )

    if status_filter and status_filter.lower() != "all":
        query = query.where(Project.status == status_filter.lower())

    if lead_id and lead_id.lower() != "all":
        query = query.where(Project.lead_id == lead_id)

    if scope and scope.lower() != "all":
        normalized_scope = normalize_project_visibility(scope)
        if normalized_scope == "restricted":
            query = query.where(
                func.lower(func.trim(Project.visibility)).in_(RESTRICTED_PROJECT_VISIBILITIES)
            )
        elif normalized_scope == "organization":
            query = query.where(
                or_(
                    Project.visibility.is_(None),
                    func.lower(func.trim(Project.visibility)).notin_(RESTRICTED_PROJECT_VISIBILITIES),
                )
            )
        else:
            query = query.where(func.lower(func.trim(Project.visibility)) == normalized_scope)

    if sort == "name":
        query = query.order_by(Project.name.asc())
    elif sort == "created_at":
        query = query.order_by(Project.created_at.desc())
    else:
        query = query.order_by(desc(Project.updated_at))

    result = await db.execute(query)
    projects = result.scalars().all()

    if not projects:
        return []

    project_ids = [p.id for p in projects]

    # Batch compute task and ticket metrics in SQL (avoids loading full ORM graphs & Ticket selectin relationships)
    task_stats_res = await db.execute(
        select(
            Task.project_id,
            func.count(Task.id).label("total_tasks"),
            func.coalesce(
                func.sum(
                    case(
                        (func.lower(Task.status).in_(["done", "completed", "resolved"]), 1),
                        else_=0,
                    )
                ),
                0,
            ).label("completed_tasks"),
        )
        .where(
            Task.project_id.in_(project_ids),
            Task.organization_id == current_user.organization_id,
        )
        .group_by(Task.project_id)
    )
    task_stats_by_proj = {
        row.project_id: (int(row.total_tasks or 0), int(row.completed_tasks or 0))
        for row in task_stats_res.all()
    }

    ticket_stats_res = await db.execute(
        select(
            Ticket.project_id,
            func.coalesce(
                func.sum(
                    case(
                        (~func.lower(Ticket.status).in_(["closed", "resolved"]), 1),
                        else_=0,
                    )
                ),
                0,
            ).label("open_tickets"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                func.lower(Ticket.severity) == "blocker",
                                func.lower(Ticket.status) != "closed",
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("blocker_tickets"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            and_(
                                func.lower(Ticket.severity) == "critical",
                                func.lower(Ticket.status) != "closed",
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("critical_tickets"),
        )
        .where(Ticket.project_id.in_(project_ids))
        .group_by(Ticket.project_id)
    )
    ticket_stats_by_proj = {
        row.project_id: (
            int(row.open_tickets or 0),
            int(row.blocker_tickets or 0),
            int(row.critical_tickets or 0),
        )
        for row in ticket_stats_res.all()
    }

    response_list = []
    for proj in projects:
        total_tasks, completed_tasks = task_stats_by_proj.get(proj.id, (0, 0))
        sprint_progress = round((completed_tasks / total_tasks * 100)) if total_tasks > 0 else 0

        open_tickets, blocker_tickets, critical_tickets = ticket_stats_by_proj.get(proj.id, (0, 0, 0))

        attention_severity = None
        attention_text = None
        if blocker_tickets > 0:
            attention_severity = "blocker"
            attention_text = f"{blocker_tickets} Blocker"
        elif critical_tickets > 0:
            attention_severity = "critical"
            attention_text = f"{critical_tickets} Critical"

        metrics = ProjectMetrics(
            total_tasks=total_tasks,
            completed_tasks=completed_tasks,
            open_tickets=open_tickets,
            blocker_tickets=blocker_tickets,
            critical_tickets=critical_tickets,
            sprint_progress=sprint_progress,
            attention_severity=attention_severity,
            attention_text=attention_text,
        )

        proj_dict = ProjectRead.model_validate(proj)
        proj_dict.metrics = metrics
        response_list.append(proj_dict)

    if sort == "progress":
        response_list.sort(key=lambda p: (p.metrics.sprint_progress if p.metrics else 0), reverse=True)

    return response_list


@router.post("", response_model=ProjectRead, status_code=status.HTTP_201_CREATED)
@router.post("/", response_model=ProjectRead, status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def create_project(
    project_in: ProjectCreate,
    current_user: User = Depends(require_roles(["owner", "admin", "manager", "lead"])),
    db: AsyncSession = Depends(get_db)
):
    """Create a new project workspace bound strictly to caller's organization."""
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(status_code=400, detail="User must belong to an organization to create projects")

    raw_key = (project_in.key or "").strip()
    if raw_key:
        key = raw_key.upper()
        if len(key) > 20:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "invalid_project_key", "message": "Project key must be at most 20 characters."},
            )
        dup_key = (
            await db.execute(
                select(Project.id)
                .where(
                    Project.organization_id == org_id,
                    func.lower(Project.key) == key.lower(),
                )
                .limit(1)
            )
        ).first()
        if dup_key:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "duplicate_project_key",
                    "message": f"A project with key '{key}' already exists in this organization.",
                },
            )
    else:
        base_key = (generate_key_from_name(project_in.name) or "PROJ")[:20]
        existing_keys = {
            (k or "").lower()
            for k in (
                await db.execute(
                    select(Project.key).where(
                        Project.organization_id == org_id,
                        func.lower(Project.key).like(f"{base_key.lower()}%"),
                    )
                )
            ).scalars().all()
        }
        key = base_key
        if key.lower() in existing_keys:
            suffix_num = 2
            while True:
                suffix = str(suffix_num)
                candidate = f"{base_key[: max(1, 20 - len(suffix))]}{suffix}"
                if candidate.lower() not in existing_keys:
                    key = candidate
                    break
                suffix_num += 1

    lead_id = project_in.lead_id or current_user.id
    now = datetime.now(timezone.utc)

    new_project = Project(
        name=project_in.name,
        key=key,
        description=project_in.description,
        status=project_in.status or "active",
        icon=project_in.icon or "rocket_launch",
        color=project_in.color or "bg-btn-primary",
        visibility=normalize_project_visibility(project_in.visibility, strict=True),
        sla_tier=project_in.sla_tier or "Standard SaaS Tier 1",
        lead_id=lead_id,
        start_date=project_in.start_date,
        target_date=project_in.target_date,
        organization_id=org_id,
        is_archived=False,
        created_at=now,
        updated_at=now,
    )
    db.add(new_project)
    await db.flush()

    # Add lead as Owner project member
    owner_member = ProjectMember(
        project_id=new_project.id,
        user_id=lead_id,
        role="owner",
        access_scope="Full Control",
        created_at=now,
    )
    db.add(owner_member)

    # Add other contributors if specified (deduplicated to respect uq_project_members_project_user)
    seen_member_ids = {lead_id}
    if project_in.contributor_ids:
        for user_id in project_in.contributor_ids:
            if user_id and user_id not in seen_member_ids:
                seen_member_ids.add(user_id)
                member = ProjectMember(
                    project_id=new_project.id,
                    user_id=user_id,
                    role="developer",
                    access_scope="Full Repository Write Access",
                    created_at=now,
                )
                db.add(member)

    # BUG-010: Automatically include the project creator as an active project member if not already allocated
    if current_user.id not in seen_member_ids:
        seen_member_ids.add(current_user.id)
        creator_org_role = normalize_org_role(get_user_org_role_sync(current_user, org_id))
        creator_proj_role = "admin" if creator_org_role in ("owner", "admin") else "developer"
        creator_scope = (
            "Admin / Governance Access"
            if creator_proj_role == "admin"
            else "Full Repository Write Access"
        )
        db.add(
            ProjectMember(
                project_id=new_project.id,
                user_id=current_user.id,
                role=creator_proj_role,
                access_scope=creator_scope,
                created_at=now,
            )
        )

    await db.commit()

    query = (
        select(Project)
        .options(
            selectinload(Project.lead),
            selectinload(Project.members).selectinload(ProjectMember.user),
            selectinload(Project.invitations).selectinload(ProjectInvitation.invited_by),
        )
        .where(Project.id == new_project.id)
    )
    res = await db.execute(query)
    saved_project = res.scalars().first()

    metrics = await calculate_project_metrics(saved_project.id, db, current_user.organization_id)
    out = ProjectRead.model_validate(saved_project)
    out.metrics = metrics
    await broadcast_project_ws(
        db,
        saved_project,
        org_id,
        payload={"event": "project_created", "project_id": saved_project.id},
    )
    return out


@router.get("/{project_id}", response_model=ProjectRead)
async def get_project(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Get project details, metrics, and members within caller's organization."""
    query = (
        select(Project)
        .options(
            selectinload(Project.lead),
            selectinload(Project.members).selectinload(ProjectMember.user),
            selectinload(Project.invitations).selectinload(ProjectInvitation.invited_by),
        )
        .where(
            or_(Project.id == project_id, Project.key == project_id),
            Project.organization_id == current_user.organization_id
        )
    )
    res = await db.execute(query)
    project = res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user, allow_org_admin=False):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project with ID '{project_id}' not found",
        )

    metrics = await calculate_project_metrics(project.id, db, current_user.organization_id)
    out = ProjectRead.model_validate(project)
    out.metrics = metrics
    return out


@router.get("/{project_id}/activity", response_model=List[ProjectActivityRead])
async def get_project_activity(
    project_id: str,
    category: Optional[str] = Query(None),
    actor_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Screen 45: Get activity events for a specific project."""
    proj_res = await db.execute(
        select(Project).where(
            or_(Project.id == project_id, Project.key == project_id),
            Project.organization_id == current_user.organization_id
        )
    )
    project = proj_res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user, allow_org_admin=False):
        raise HTTPException(status_code=404, detail="Project not found")

    query = (
        select(ProjectActivity)
        .options(selectinload(ProjectActivity.actor))
        .where(ProjectActivity.project_id == project.id)
    )
    if category and category.lower() != "all":
        query = query.where(ProjectActivity.category == category)
    if actor_id and actor_id.lower() != "all":
        query = query.where(ProjectActivity.actor_id == actor_id)
    if search:
        s = f"%{search.strip()}%"
        query = query.where(or_(ProjectActivity.details.ilike(s), ProjectActivity.target_title.ilike(s)))

    query = query.order_by(desc(ProjectActivity.created_at))
    res = await db.execute(query)
    return res.scalars().all()


async def _get_scoped_project(
    project_id: str,
    org_id: str,
    db: AsyncSession,
    current_user: Optional[User] = None,
) -> Project:
    query = (
        select(Project)
        .options(
            joinedload(Project.lead),
            selectinload(Project.members).joinedload(ProjectMember.user),
        )
        .where(
            or_(Project.id == project_id, Project.key == project_id),
            Project.organization_id == org_id
        )
    )
    res = await db.execute(query)
    project = res.scalars().first()
    if not project or (
        current_user is not None
        and not await is_project_accessible(db, project, current_user, allow_org_admin=False)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project with ID '{project_id}' not found",
        )
    if "invitations" not in project.__dict__:
        project.__dict__["invitations"] = []
    return project


async def fetch_burndown(project_id: str, db: AsyncSession) -> Optional[Dict[str, Any]]:
    try:
        sprints_res = await db.execute(
            select(ProjectSprint)
            .where(ProjectSprint.project_id == project_id, ProjectSprint.status == "active")
            .order_by(desc(ProjectSprint.created_at))
            .limit(1)
        )
        active_sprint = sprints_res.scalars().first()
        if active_sprint:
            now = datetime.now(timezone.utc)
            days_rem = (active_sprint.end_date - now).days if active_sprint.end_date else None
            return {
                "sprint_name": active_sprint.name,
                "progress_pct": round(active_sprint.completed_points / active_sprint.target_points * 100) if active_sprint.target_points > 0 else 0,
                "total_story_points": active_sprint.target_points,
                "completed_points": active_sprint.completed_points,
                "days_remaining": max(0, days_rem) if days_rem is not None else 0,
                "has_data": True,
            }
    except Exception:
        pass
    return None


async def fetch_milestones(project_id: str, db: AsyncSession) -> List[Dict[str, Any]]:
    try:
        ms_res = await db.execute(
            select(ProjectMilestone)
            .options(joinedload(ProjectMilestone.owner))
            .where(ProjectMilestone.project_id == project_id)
            .order_by(ProjectMilestone.due_date.asc().nulls_last())
        )
        now = datetime.now(timezone.utc)
        milestones = []
        for m in ms_res.scalars().all():
            m_status = m.status or "planned"
            if m.due_date and m.due_date < now and (m.progress_pct or 0) < 100 and m_status == "on_track":
                m_status = "overdue"
            milestones.append({
                "id": m.id,
                "title": m.title,
                "progress_pct": m.progress_pct or 0,
                "status": m_status,
                "owner": m.owner.full_name if m.owner else "Unassigned",
                "owner_avatar": m.owner.avatar_url if m.owner else None,
                "due_date": m.due_date.strftime("%b %d, %Y") if m.due_date else None,
            })
        return milestones
    except Exception:
        return []


async def fetch_workload(project_id: str, org_id: str, members: List[ProjectMember], db: AsyncSession) -> List[Dict[str, Any]]:
    workload_res = await db.execute(
        select(
            Task.assignee_id,
            func.count(Task.id).label("total"),
            func.count(case((~func.lower(Task.status).in_(["done", "completed", "resolved"]), 1))).label("active"),
        )
        .where(Task.project_id == project_id, Task.organization_id == org_id)
        .group_by(Task.assignee_id)
    )
    workload_stats = {row[0]: (row[1], row[2]) for row in workload_res.all()}

    workload = []
    for mem in members:
        u = mem.user
        if not u:
            continue
        tot_count, active_count = workload_stats.get(u.id, (0, 0))
        workload.append({
            "user_id": u.id,
            "name": u.full_name,
            "role": u.title or mem.role,
            "avatar_url": u.avatar_url,
            "active_tasks_count": active_count,
            "capacity_pct": min(100, tot_count * 22),
            "status": "optimal" if tot_count <= 4 else "overloaded",
        })
    return workload


async def fetch_urgent_tickets(project_id: str, db: AsyncSession) -> List[TicketRead]:
    tkt_res = await db.execute(
        select(Ticket)
        .options(
            joinedload(Ticket.assignee),
            joinedload(Ticket.reporter),
            noload(Ticket.comments),
            noload(Ticket.attachments),
            noload(Ticket.activities),
        )
        .where(
            Ticket.project_id == project_id,
            Ticket.status.in_(["open", "wip", "on_hold"])
        )
        .order_by(
            desc(Ticket.severity == "blocker"),
            desc(Ticket.severity == "critical"),
            desc(Ticket.created_at)
        )
        .limit(5)
    )
    return [TicketRead.model_validate(t) for t in tkt_res.scalars().all()]


async def fetch_recent_activity(project_id: str, db: AsyncSession) -> List[ProjectActivityRead]:
    act_res = await db.execute(
        select(ProjectActivity)
        .options(joinedload(ProjectActivity.actor))
        .where(ProjectActivity.project_id == project_id)
        .order_by(desc(ProjectActivity.created_at))
        .limit(10)
    )
    return [ProjectActivityRead.model_validate(a) for a in act_res.scalars().all()]


@router.get("/{project_id}/overview", response_model=ProjectOverviewSummary)
async def get_project_overview(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Aggregate real-time metrics, burndown, milestones, workload, and alerts for Screen 40."""
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)

    metrics = await calculate_project_metrics(project.id, db, current_user.organization_id)
    proj_read = ProjectRead.model_validate(project)
    proj_read.metrics = metrics

    burndown = await fetch_burndown(project.id, db)
    milestones = await fetch_milestones(project.id, db)
    workload = await fetch_workload(project.id, current_user.organization_id, project.members, db)
    urgent_tickets = await fetch_urgent_tickets(project.id, db)
    recent_activity = await fetch_recent_activity(project.id, db)

    return ProjectOverviewSummary(
        project=proj_read,
        burndown=burndown,
        milestones=milestones,
        team_workload=workload,
        urgent_tickets=urgent_tickets,
        recent_activity=recent_activity,
    )


@router.get("/{project_id}/overview/burndown")
async def get_overview_burndown(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)
    return await fetch_burndown(project.id, db)


@router.get("/{project_id}/overview/milestones")
async def get_overview_milestones(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)
    return await fetch_milestones(project.id, db)


@router.get("/{project_id}/overview/workload")
async def get_overview_workload(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)
    return await fetch_workload(project.id, current_user.organization_id, project.members, db)


@router.get("/{project_id}/overview/urgent-tickets", response_model=List[TicketRead])
async def get_overview_urgent_tickets(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)
    return await fetch_urgent_tickets(project.id, db)


@router.get("/{project_id}/overview/activity", response_model=List[ProjectActivityRead])
async def get_overview_activity(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)
    return await fetch_recent_activity(project.id, db)


def _compute_milestone_status(m: ProjectMilestone, now: datetime) -> str:
    raw_status = (m.status or "planned").strip().lower()
    pct = int(m.progress_pct or 0)
    if pct >= 100 or raw_status == "completed":
        return "completed"
    due = m.due_date
    if due is not None:
        due_utc = due if due.tzinfo is not None else due.replace(tzinfo=timezone.utc)
        if due_utc < now and raw_status in ("planned", "on_track", "in_progress"):
            return "overdue"
    return raw_status


@router.get("/{project_id}/timeline", response_model=ProjectTimelineResponse)
async def get_project_timeline(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Authorized project timeline feed combining persisted sprints, milestones, tasks, and tickets.
    Strictly enforces organization isolation and restricted-project access.
    """
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)
    metrics = await calculate_project_metrics(project.id, db, current_user.organization_id)
    proj_read = ProjectRead.model_validate(project)
    proj_read.metrics = metrics
    can_write = not await is_effective_project_viewer(db, project, current_user)
    now = datetime.now(timezone.utc)

    sprints_res = await db.execute(
        select(ProjectSprint)
        .where(ProjectSprint.project_id == project.id)
        .order_by(ProjectSprint.start_date.asc().nulls_last(), ProjectSprint.created_at.asc())
    )
    sprints_out = []
    for sp in sprints_res.scalars().all():
        target_pts = int(sp.target_points or 0)
        comp_pts = int(sp.completed_points or 0)
        pct = round((comp_pts / target_pts) * 100) if target_pts > 0 else (100 if (sp.status or "").lower() == "completed" else 0)
        sprints_out.append(
            ProjectSprintRead(
                id=sp.id,
                project_id=sp.project_id,
                name=sp.name,
                status=sp.status or "active",
                start_date=sp.start_date,
                end_date=sp.end_date,
                target_points=target_pts,
                completed_points=comp_pts,
                progress_pct=max(0, min(100, pct)),
                created_at=sp.created_at,
            )
        )

    ms_res = await db.execute(
        select(ProjectMilestone)
        .options(selectinload(ProjectMilestone.owner))
        .where(ProjectMilestone.project_id == project.id)
        .order_by(ProjectMilestone.due_date.asc().nulls_last(), ProjectMilestone.created_at.asc())
    )
    milestones_out = []
    for m in ms_res.scalars().all():
        milestones_out.append(
            ProjectMilestoneRead(
                id=m.id,
                project_id=m.project_id,
                title=m.title,
                description=m.description,
                status=_compute_milestone_status(m, now),
                progress_pct=max(0, min(100, int(m.progress_pct or 0))),
                due_date=m.due_date,
                owner_id=m.owner_id,
                owner=UserRead.model_validate(m.owner) if m.owner else None,
                created_at=m.created_at,
            )
        )

    tasks_res = await db.execute(
        select(Task)
        .options(
            selectinload(Task.assignee),
            selectinload(Task.reporter),
            selectinload(Task.tickets),
        )
        .where(Task.project_id == project.id, Task.organization_id == current_user.organization_id)
        .order_by(Task.due_date.asc().nulls_last(), Task.created_at.asc())
    )
    tasks_out = []
    for t in tasks_res.scalars().all():
        tkt_list = getattr(t, "tickets", None) or []
        open_tkts = sum(1 for tk in tkt_list if (getattr(tk, "status", None) or "").lower() not in ("closed", "resolved"))
        tasks_out.append(
            TimelineTaskRead(
                id=t.id,
                task_number=t.task_number,
                title=t.title,
                description=t.description,
                status=(t.status or "todo").lower().replace("to_do", "todo"),
                priority=(t.priority or "medium").lower(),
                task_type=(getattr(t, "task_type", None) or "feature").lower(),
                story_points=t.story_points,
                due_date=t.due_date,
                project_id=t.project_id,
                assignee_id=t.assignee_id,
                reporter_id=t.reporter_id,
                created_at=t.created_at,
                updated_at=t.updated_at,
                assignee=UserRead.model_validate(t.assignee) if t.assignee else None,
                reporter=UserRead.model_validate(t.reporter) if t.reporter else None,
                tickets_count=len(tkt_list),
                open_tickets_count=open_tkts,
            )
        )

    tickets_res = await db.execute(
        select(Ticket)
        .options(
            selectinload(Ticket.assignee),
            selectinload(Ticket.reporter),
            noload(Ticket.comments),
            noload(Ticket.attachments),
            noload(Ticket.activities),
            noload(Ticket.handoffs),
        )
        .where(Ticket.project_id == project.id)
        .order_by(Ticket.deadline.asc().nulls_last(), Ticket.created_at.asc())
    )
    tickets_out = [TicketRead.model_validate(tk) for tk in tickets_res.scalars().all()]

    return ProjectTimelineResponse(
        project=proj_read,
        can_write=can_write,
        sprints=sprints_out,
        milestones=milestones_out,
        tasks=tasks_out,
        tickets=tickets_out,
    )


ALLOWED_MILESTONE_STATUSES = {"planned", "on_track", "at_risk", "completed", "overdue"}


@router.post("/{project_id}/milestones", response_model=ProjectMilestoneRead, status_code=status.HTTP_201_CREATED)
async def create_project_milestone(
    project_id: str,
    milestone_in: ProjectMilestoneCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Create a persisted project milestone. Restricted to authorized non-viewer project writers."""
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)
    await ensure_project_write_access(db, project, current_user, action_label="create project milestones")

    owner_id = milestone_in.owner_id
    if owner_id:
        owner_res = await db.execute(
            select(User).where(User.id == owner_id, User.organization_id == project.organization_id)
        )
        if not owner_res.scalars().first():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Milestone owner must belong to the project organization.")

    ms_status = (milestone_in.status or "planned").strip().lower()
    if ms_status not in ALLOWED_MILESTONE_STATUSES:
        ms_status = "planned"

    now = datetime.now(timezone.utc)
    ms = ProjectMilestone(
        project_id=project.id,
        title=milestone_in.title.strip(),
        description=milestone_in.description.strip() if milestone_in.description else None,
        status=ms_status,
        progress_pct=100 if ms_status == "completed" else max(0, min(100, int(milestone_in.progress_pct or 0))),
        due_date=milestone_in.due_date,
        owner_id=owner_id or current_user.id,
        created_at=now,
    )
    db.add(ms)
    await db.flush()

    db.add(
        ProjectActivity(
            project_id=project.id,
            actor_id=current_user.id,
            action="milestone_created",
            category="tasks",
            target_type="milestone",
            target_id=ms.id,
            target_title=ms.title,
            details=f"Created milestone '{ms.title}'",
            created_at=now,
        )
    )
    await db.commit()

    res = await db.execute(
        select(ProjectMilestone).options(selectinload(ProjectMilestone.owner)).where(ProjectMilestone.id == ms.id)
    )
    created = res.scalars().first()
    return ProjectMilestoneRead(
        id=created.id,
        project_id=created.project_id,
        title=created.title,
        description=created.description,
        status=_compute_milestone_status(created, now),
        progress_pct=created.progress_pct or 0,
        due_date=created.due_date,
        owner_id=created.owner_id,
        owner=UserRead.model_validate(created.owner) if created.owner else None,
        created_at=created.created_at,
    )


@router.patch("/{project_id}/milestones/{milestone_id}", response_model=ProjectMilestoneRead)
async def update_project_milestone(
    project_id: str,
    milestone_id: str,
    milestone_in: ProjectMilestoneUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Update a persisted project milestone. Restricted to authorized non-viewer project writers."""
    project = await _get_scoped_project(project_id, current_user.organization_id, db, current_user=current_user)
    await ensure_project_write_access(db, project, current_user, action_label="update project milestones")

    res = await db.execute(
        select(ProjectMilestone)
        .options(selectinload(ProjectMilestone.owner))
        .where(ProjectMilestone.id == milestone_id, ProjectMilestone.project_id == project.id)
    )
    ms = res.scalars().first()
    if not ms:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Milestone not found")

    if milestone_in.title is not None:
        cleaned = milestone_in.title.strip()
        if not cleaned:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Milestone title cannot be empty")
        ms.title = cleaned
    if milestone_in.description is not None:
        ms.description = milestone_in.description.strip() or None
    if milestone_in.due_date is not None:
        ms.due_date = milestone_in.due_date
    if milestone_in.progress_pct is not None:
        ms.progress_pct = max(0, min(100, int(milestone_in.progress_pct)))
    if milestone_in.status is not None:
        cleaned_status = milestone_in.status.strip().lower()
        if cleaned_status in ALLOWED_MILESTONE_STATUSES:
            ms.status = cleaned_status
            if cleaned_status == "completed" and milestone_in.progress_pct is None:
                ms.progress_pct = 100
    if milestone_in.owner_id is not None:
        if milestone_in.owner_id == "":
            ms.owner_id = None
        else:
            owner_res = await db.execute(
                select(User).where(User.id == milestone_in.owner_id, User.organization_id == project.organization_id)
            )
            if not owner_res.scalars().first():
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Milestone owner must belong to the project organization.")
            ms.owner_id = milestone_in.owner_id

    now = datetime.now(timezone.utc)
    await db.commit()
    res_out = await db.execute(
        select(ProjectMilestone).options(selectinload(ProjectMilestone.owner)).where(ProjectMilestone.id == ms.id)
    )
    updated = res_out.scalars().first()
    return ProjectMilestoneRead(
        id=updated.id,
        project_id=updated.project_id,
        title=updated.title,
        description=updated.description,
        status=_compute_milestone_status(updated, now),
        progress_pct=updated.progress_pct or 0,
        due_date=updated.due_date,
        owner_id=updated.owner_id,
        owner=UserRead.model_validate(updated.owner) if updated.owner else None,
        created_at=updated.created_at,
    )


@router.patch("/{project_id}", response_model=ProjectRead)
async def update_project(
    project_id: str,
    project_update: ProjectUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Update project details within caller's organization."""
    query = (
        select(Project)
        .options(
            selectinload(Project.lead),
            selectinload(Project.members).selectinload(ProjectMember.user),
            selectinload(Project.invitations).selectinload(ProjectInvitation.invited_by),
        )
        .where(
            or_(Project.id == project_id, Project.key == project_id),
            Project.organization_id == current_user.organization_id
        )
    )
    res = await db.execute(query)
    project = res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project with ID '{project_id}' not found",
        )

    # RBAC: Only project lead, authorized org admin/owner, or project owner/lead can edit settings (not Viewers)
    can_manage = await has_project_role_or_org_role(
        db,
        project,
        current_user,
        allowed_org_roles={"owner", "admin"},
        allowed_project_roles={"owner", "lead"},
    )
    if not can_manage:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the project lead, organization admin, or owner can edit project settings.",
        )

    update_data = project_update.model_dump(exclude_unset=True)
    contributor_ids = update_data.pop("contributor_ids", None)
    visibility_changed = "visibility" in update_data and update_data.get("visibility") != project.visibility

    if "key" in update_data:
        raw_new_key = (update_data.get("key") or "").strip()
        if not raw_new_key:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "invalid_project_key", "message": "Project key cannot be empty."},
            )
        new_key = raw_new_key.upper()
        if len(new_key) > 20:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "invalid_project_key", "message": "Project key must be at most 20 characters."},
            )
        if new_key.lower() != (project.key or "").lower():
            dup_key = (
                await db.execute(
                    select(Project.id)
                    .where(
                        Project.organization_id == project.organization_id,
                        func.lower(Project.key) == new_key.lower(),
                        Project.id != project.id,
                    )
                    .limit(1)
                )
            ).first()
            if dup_key:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "duplicate_project_key",
                        "message": f"A project with key '{new_key}' already exists in this organization.",
                    },
                )
        update_data["key"] = new_key

    for field, val in update_data.items():
        setattr(project, field, val)

    project.updated_at = datetime.now(timezone.utc)

    removed_member_uids = set()
    if contributor_ids is not None:
        existing_members = {m.user_id: m for m in project.members}
        new_ids = set(contributor_ids)
        if project.lead_id:
            new_ids.add(project.lead_id)

        for uid, mem in list(existing_members.items()):
            if uid not in new_ids and mem.role != "owner":
                removed_member_uids.add(uid)
                await db.delete(mem)

        for uid in new_ids:
            if uid not in existing_members:
                role = "owner" if uid == project.lead_id else "developer"
                new_mem = ProjectMember(
                    project_id=project.id,
                    user_id=uid,
                    role=role,
                    access_scope="Full Control" if role == "owner" else "Full Repository Write Access",
                    created_at=datetime.now(timezone.utc),
                )
                db.add(new_mem)

    await db.commit()

    if visibility_changed or removed_member_uids:
        pending_uid_res = await db.execute(
            select(Ticket.assignee_id).where(
                Ticket.project_id == project.id,
                Ticket.assignee_id.isnot(None),
                func.lower(Ticket.ack_status) == "pending",
            )
        )
        ack_sync_uids = set(removed_member_uids)
        for uid in pending_uid_res.scalars().all():
            if uid:
                ack_sync_uids.add(uid)
        if ack_sync_uids and project.organization_id:
            await ws_manager.broadcast_to_users(
                project.organization_id,
                ack_sync_uids,
                "mandatory_ack_sync",
                {
                    "action": "project_access_updated",
                    "project_id": project.id,
                    "organization_id": project.organization_id,
                },
            )
        if project.organization_id:
            # Broadcast empty payload org-wide so users gaining/losing visibility refresh without leaking project metadata
            await ws_manager.broadcast(
                project.organization_id,
                "project_access_changed",
                {},
            )

    res = await db.execute(query)
    updated_project = res.scalars().first()
    metrics = await calculate_project_metrics(updated_project.id, db, current_user.organization_id)
    out = ProjectRead.model_validate(updated_project)
    out.metrics = metrics
    await broadcast_project_ws(
        db,
        updated_project,
        current_user.organization_id,
        payload={"event": "project_updated", "project_id": updated_project.id},
    )
    return out


@router.post("/{project_id}/archive", response_model=ProjectRead)
async def archive_project(
    project_id: str,
    current_user: User = Depends(require_roles(["owner", "admin", "lead", "manager"])),
    db: AsyncSession = Depends(get_db)
):
    """Archive a project non-destructively. Requires manager/admin/owner role and authorized project access."""
    query = (
        select(Project)
        .options(
            selectinload(Project.lead),
            selectinload(Project.members).selectinload(ProjectMember.user),
            selectinload(Project.invitations).selectinload(ProjectInvitation.invited_by),
        )
        .where(
            or_(Project.id == project_id, Project.key == project_id),
            Project.organization_id == current_user.organization_id
        )
    )
    res = await db.execute(query)
    project = res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    await ensure_project_write_access(db, project, current_user, action_label="archive projects")

    project.is_archived = True
    project.status = "archived"
    project.updated_at = datetime.now(timezone.utc)
    await db.commit()

    res = await db.execute(query)
    updated_project = res.scalars().first()
    metrics = await calculate_project_metrics(updated_project.id, db, current_user.organization_id)
    out = ProjectRead.model_validate(updated_project)
    out.metrics = metrics
    await broadcast_project_ws(
        db,
        updated_project,
        current_user.organization_id,
        payload={"event": "project_updated", "project_id": updated_project.id},
    )
    return out


@router.post("/{project_id}/unarchive", response_model=ProjectRead)
async def unarchive_project(
    project_id: str,
    current_user: User = Depends(require_roles(["owner", "admin", "lead", "manager"])),
    db: AsyncSession = Depends(get_db)
):
    """Restore an archived project to active status."""
    query = (
        select(Project)
        .options(
            selectinload(Project.lead),
            selectinload(Project.members).selectinload(ProjectMember.user),
            selectinload(Project.invitations).selectinload(ProjectInvitation.invited_by),
        )
        .where(
            or_(Project.id == project_id, Project.key == project_id),
            Project.organization_id == current_user.organization_id
        )
    )
    res = await db.execute(query)
    project = res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    await ensure_project_write_access(db, project, current_user, action_label="restore projects")

    project.is_archived = False
    project.status = "active"
    project.updated_at = datetime.now(timezone.utc)
    await db.commit()

    res = await db.execute(query)
    updated_project = res.scalars().first()
    metrics = await calculate_project_metrics(updated_project.id, db, current_user.organization_id)
    out = ProjectRead.model_validate(updated_project)
    out.metrics = metrics
    await broadcast_project_ws(
        db,
        updated_project,
        current_user.organization_id,
        payload={"event": "project_updated", "project_id": updated_project.id},
    )
    return out


@router.delete("/{project_id}", status_code=status.HTTP_200_OK)
async def delete_project(
    project_id: str,
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
):
    """Permanently delete a project. Enforces Owner/Admin RBAC and restricted project authorization."""
    res = await db.execute(
        select(Project).where(
            Project.id == project_id,
            Project.organization_id == current_user.organization_id
        )
    )
    project = res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project with ID '{project_id}' not found",
        )
    await ensure_project_write_access(db, project, current_user, action_label="delete projects")

    precomputed_recipients = (
        await get_restricted_project_authorized_user_ids(db, project)
        if is_restricted_project(project)
        else None
    )

    await db.delete(project)
    await db.commit()

    await broadcast_project_ws(
        db,
        None,
        current_user.organization_id,
        payload={"event": "project_deleted", "project_id": project_id},
        precomputed_user_ids=precomputed_recipients,
    )

    return {
        "success": True,
        "message": f"Project '{project.name}' successfully deleted",
        "id": project_id,
    }


@router.get("/{project_id}/members")
async def get_project_members(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Get roster of project members and pending invitations within organization."""
    # Ensure project belongs to current organization
    p_check = await db.execute(
        select(Project)
        .options(selectinload(Project.lead))
        .where(
            Project.id == project_id,
            Project.organization_id == current_user.organization_id
        )
    )
    project = p_check.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user, allow_org_admin=False):
        raise HTTPException(status_code=404, detail="Project not found")

    members_res = await db.execute(
        select(ProjectMember)
        .options(selectinload(ProjectMember.user))
        .where(ProjectMember.project_id == project_id)
        .order_by(ProjectMember.created_at)
    )
    members = list(members_res.scalars().all())

    # Guarantee single source of truth: if project has a lead who is not yet in project_members, insert as owner
    if project.lead_id and not any(m.user_id == project.lead_id for m in members):
        lead_mem = ProjectMember(
            project_id=project.id,
            user_id=project.lead_id,
            role="owner",
            access_scope="Full Control",
            created_at=project.created_at or datetime.now(timezone.utc),
        )
        db.add(lead_mem)
        await db.commit()
        members_res = await db.execute(
            select(ProjectMember)
            .options(selectinload(ProjectMember.user))
            .where(ProjectMember.project_id == project_id)
            .order_by(ProjectMember.created_at)
        )
        members = list(members_res.scalars().all())

    invites_res = await db.execute(
        select(ProjectInvitation)
        .options(selectinload(ProjectInvitation.invited_by))
        .where(ProjectInvitation.project_id == project_id)
        .order_by(ProjectInvitation.created_at.desc())
    )
    invitations = invites_res.scalars().all()

    return {
        "members": [ProjectMemberRead.model_validate(m) for m in members],
        "invitations": [ProjectInvitationRead.model_validate(i) for i in invitations],
    }


@router.post("/{project_id}/members", status_code=status.HTTP_201_CREATED)
async def add_project_member(
    project_id: str,
    member_in: ProjectMemberCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Add a member or create an invitation by email to project.
    Scoped strictly to caller's organization.
    Only project lead, org admin, or owner can invite members (403 for others).
    """
    project = await get_accessible_project_or_404(db, project_id, current_user)
    if not await has_project_role_or_org_role(
        db,
        project,
        current_user,
        allowed_org_roles={"owner", "admin"},
        allowed_project_roles={"owner", "lead"},
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only the project lead, an organization admin, or owner can manage project members.",
        )

    target_user = None
    active_org_mem_clause = exists(
        select(Membership.id).where(
            Membership.user_id == User.id,
            Membership.organization_id == current_user.organization_id,
            Membership.status == "active",
        )
    )
    if member_in.user_id:
        u_res = await db.execute(
            select(User).where(
                User.id == member_in.user_id,
                User.is_active.is_(True),
                or_(
                    active_org_mem_clause,
                    and_(
                        User.organization_id == current_user.organization_id,
                        ~exists(
                            select(Membership.id).where(
                                Membership.user_id == User.id,
                                Membership.organization_id == current_user.organization_id,
                            )
                        ),
                    ),
                ),
            )
        )
        target_user = u_res.scalars().first()
        if not target_user:
            raise HTTPException(status_code=404, detail="User not found in organization")
    elif member_in.email:
        email_clean = normalize_email_for_lookup(str(member_in.email))
        u_res = await db.execute(
            select(User).where(
                func.lower(User.email) == email_clean,
                User.is_active.is_(True),
                or_(
                    active_org_mem_clause,
                    and_(
                        User.organization_id == current_user.organization_id,
                        ~exists(
                            select(Membership.id).where(
                                Membership.user_id == User.id,
                                Membership.organization_id == current_user.organization_id,
                            )
                        ),
                    ),
                ),
            )
        )
        matched_users = u_res.scalars().all()
        if len(matched_users) > 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Multiple legacy account records share this normalized email.",
            )
        target_user = matched_users[0] if matched_users else None

    now = datetime.now(timezone.utc)
    normalized_role = (member_in.role or "developer").lower()

    if target_user:
        m_res = await db.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == target_user.id
            )
        )
        existing = m_res.scalars().first()
        if existing:
            if (existing.role == "owner" or existing.user_id == project.lead_id) and normalized_role != "owner":
                raise HTTPException(status_code=400, detail="Cannot demote the project owner or lead.")
            existing.role = normalized_role
            if member_in.access_scope:
                existing.access_scope = member_in.access_scope
            await db.commit()
            if project.organization_id and target_user.id:
                await ws_manager.broadcast_to_users(
                    project.organization_id,
                    {target_user.id},
                    "project_access_changed",
                    {"action": "project_member_updated", "project_id": project_id},
                )
            return ProjectMemberRead.model_validate(existing)

        new_member = ProjectMember(
            project_id=project_id,
            user_id=target_user.id,
            role=normalized_role,
            access_scope=member_in.access_scope or "Full Repository Write Access",
            created_at=now,
        )
        db.add(new_member)
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if is_unique_constraint_violation(
                exc,
                constraint_names=("uq_project_members_project_user",),
                column_tokens=("project_members.project_id", "project_members.user_id"),
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="User is already a member of this project.",
                )
            raise

        res = await db.execute(
            select(ProjectMember)
            .options(selectinload(ProjectMember.user))
            .where(ProjectMember.id == new_member.id)
        )
        if project.organization_id and target_user.id:
            await ws_manager.broadcast_to_users(
                project.organization_id,
                {target_user.id},
                "project_access_changed",
                {"action": "project_member_added", "project_id": project_id},
            )
        return ProjectMemberRead.model_validate(res.scalars().first())

    elif member_in.email:
        email_clean = normalize_email_for_lookup(str(member_in.email))
        dup_proj_inv = await db.execute(
            select(ProjectInvitation).where(
                ProjectInvitation.project_id == project_id,
                func.lower(ProjectInvitation.email) == email_clean,
                ProjectInvitation.status == "pending",
            )
        )
        if dup_proj_inv.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A pending project invitation for this email already exists.",
            )
        inv = ProjectInvitation(
            project_id=project_id,
            email=email_clean,
            role=normalized_role,
            invited_by_id=current_user.id,
            status="pending",
            created_at=now,
        )
        db.add(inv)
        await db.commit()

        res = await db.execute(
            select(ProjectInvitation)
            .options(selectinload(ProjectInvitation.invited_by))
            .where(ProjectInvitation.id == inv.id)
        )
        return ProjectInvitationRead.model_validate(res.scalars().first())

    raise HTTPException(status_code=400, detail="Must provide user_id or email")


@router.patch("/{project_id}/members/{member_id}", response_model=ProjectMemberRead)
async def update_project_member(
    project_id: str,
    member_id: str,
    member_update: ProjectMemberUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Update role or access permissions of an assigned project member.
    Enforces project lead, org admin, or owner RBAC (403 for others).
    Project owner/lead cannot be demoted.
    """
    project = await get_accessible_project_or_404(db, project_id, current_user)
    if not await has_project_role_or_org_role(
        db,
        project,
        current_user,
        allowed_org_roles={"owner", "admin"},
        allowed_project_roles={"owner", "lead"},
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only the project lead, an organization admin, or owner can manage project members.",
        )

    res = await db.execute(
        select(ProjectMember)
        .options(selectinload(ProjectMember.user))
        .where(ProjectMember.id == member_id, ProjectMember.project_id == project_id)
    )
    member = res.scalars().first()
    if not member:
        raise HTTPException(status_code=404, detail="Project member not found")

    is_owner_or_lead = member.role == "owner" or member.user_id == project.lead_id
    if is_owner_or_lead and member_update.role and member_update.role.lower() != "owner":
        raise HTTPException(
            status_code=400,
            detail="Cannot demote project owner directly. Transfer ownership first."
        )

    if member_update.role:
        member.role = member_update.role.lower()
    if member_update.access_scope:
        member.access_scope = member_update.access_scope

    await db.commit()
    if project.organization_id and member.user_id:
        await ws_manager.broadcast_to_users(
            project.organization_id,
            {member.user_id},
            "mandatory_ack_sync",
            {
                "action": "project_member_updated",
                "project_id": project_id,
                "organization_id": project.organization_id,
            },
        )
        await ws_manager.broadcast_to_users(
            project.organization_id,
            {member.user_id},
            "project_access_changed",
            {"action": "project_member_updated", "project_id": project_id},
        )
    return ProjectMemberRead.model_validate(member)


@router.delete("/{project_id}/members/{member_id}")
async def remove_project_member(
    project_id: str,
    member_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Remove a collaborator from a project.
    Enforces project lead, org admin, or owner RBAC (403 for others).
    Project owner/lead cannot be removed.
    """
    project = await get_accessible_project_or_404(db, project_id, current_user)
    if not await has_project_role_or_org_role(
        db,
        project,
        current_user,
        allowed_org_roles={"owner", "admin"},
        allowed_project_roles={"owner", "lead"},
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only the project lead, an organization admin, or owner can manage project members.",
        )

    res = await db.execute(
        select(ProjectMember).where(ProjectMember.id == member_id, ProjectMember.project_id == project_id)
    )
    member = res.scalars().first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")

    if member.role == "owner" or member.user_id == project.lead_id:
        raise HTTPException(status_code=400, detail="Cannot remove the project owner")

    removed_user_id = member.user_id
    await db.delete(member)
    await db.commit()

    if project.organization_id and removed_user_id:
        await ws_manager.broadcast_to_users(
            project.organization_id,
            {removed_user_id},
            "mandatory_ack_sync",
            {
                "action": "project_member_removed",
                "project_id": project_id,
                "organization_id": project.organization_id,
            },
        )
        await ws_manager.broadcast_to_users(
            project.organization_id,
            {removed_user_id},
            "project_access_changed",
            {"action": "project_member_removed", "project_id": project_id},
        )

    return {"success": True, "message": "Member removed from project", "id": member_id}


@router.post("/{project_id}/invitations/{invitation_id}/resend")
async def resend_invitation(
    project_id: str,
    invitation_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Standalone project invitations do not yet have tokenized email acceptance links.
    Report this unsupported workflow honestly rather than simulating email delivery.
    """
    project = await get_accessible_project_or_404(db, project_id, current_user)
    if not await has_project_role_or_org_role(
        db,
        project,
        current_user,
        allowed_org_roles={"owner", "admin"},
        allowed_project_roles={"owner", "lead"},
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only the project lead, an organization admin, or owner can manage project members.",
        )

    res = await db.execute(
        select(ProjectInvitation).where(
            ProjectInvitation.id == invitation_id,
            ProjectInvitation.project_id == project_id
        )
    )
    inv = res.scalars().first()
    if not inv:
        raise HTTPException(status_code=404, detail="Invitation not found")

    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail={
            "code": "unsupported_project_invitation_workflow",
            "message": "Standalone project invitation email delivery is not supported because project invitations do not have tokenized acceptance links. Invite external users via Workspace Member Invitations with project access allocation instead.",
        },
    )


@router.delete("/{project_id}/invitations/{invitation_id}")
async def revoke_invitation(
    project_id: str,
    invitation_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Revoke a pending project invitation. Enforces project lead / org admin RBAC."""
    project = await get_accessible_project_or_404(db, project_id, current_user)
    if not await has_project_role_or_org_role(
        db,
        project,
        current_user,
        allowed_org_roles={"owner", "admin"},
        allowed_project_roles={"owner", "lead"},
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Only the project lead, an organization admin, or owner can manage project members.",
        )

    res = await db.execute(
        select(ProjectInvitation).where(
            ProjectInvitation.id == invitation_id,
            ProjectInvitation.project_id == project_id
        )
    )
    inv = res.scalars().first()
    if not inv:
        raise HTTPException(status_code=404, detail="Invitation not found")

    await db.delete(inv)
    await db.commit()
    return {"success": True, "message": f"Invitation revoked for {inv.email}", "id": invitation_id}


def _policy_to_dict(policy) -> Dict[str, Any]:
    return {
        "configured": policy.configured,
        "policy_source": policy.policy_source,
        "working_schedule": policy.working_schedule,
        "timezone": policy.timezone_name,
        "holidays": policy.raw_holidays,
        "pause_on_hold": policy.pause_on_hold,
        "targets": policy.targets,
        "thresholds": {
            "warning_consumed_pct": policy.warning_consumed_pct,
            "urgent_consumed_pct": policy.urgent_consumed_pct,
            "breach_consumed_pct": 100,
            "is_default": policy.warning_threshold_is_default,
        },
    }


def _to_target_minutes(val: Any, unit: Any) -> Optional[int]:
    try:
        num = int(val)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    u = str(unit or "minutes").strip().lower()
    if u == "hours":
        return num * 60
    if u == "days":
        return num * 1440
    return num


@router.get("/{project_id}/sla-policy", response_model=ProjectSLAPolicyRead)
async def get_project_sla_policy(
    project_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve effective and project-specific SLA configuration for an authorized project."""
    auth_ctx = await resolve_user_membership_context(current_user, db=db)
    if not auth_ctx.authorized or not auth_ctx.organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active organization membership required.",
        )

    proj_res = await db.execute(
        select(Project)
        .execution_options(populate_existing=True)
        .options(selectinload(Project.sla_policy))
        .where(
            or_(Project.id == project_id, Project.key == project_id),
            Project.organization_id == auth_ctx.organization_id,
        )
    )
    project = proj_res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user, allow_org_admin=False):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    ws_res = await db.execute(
        select(WorkspaceSetting).where(WorkspaceSetting.organization_id == auth_ctx.organization_id)
    )
    ws_setting = ws_res.scalars().first()

    ws_policy = resolve_effective_sla_policy(
        sla_config=ws_setting.sla_config if ws_setting else None,
        workspace_setting=ws_setting,
        project=project,
        policy_source_override="workspace",
    )
    eff_policy = resolve_effective_sla_policy(
        sla_config=None,
        workspace_setting=ws_setting,
        project=project,
        project_sla_policy=project.sla_policy,
    )
    proj_cfg_dict = _parse_sla_config_dict(project.sla_policy.sla_config) if project.sla_policy else None
    org_role = normalize_org_role(get_user_org_role_sync(current_user, auth_ctx.organization_id))
    can_manage = org_role in ("owner", "admin")

    return ProjectSLAPolicyRead(
        project_id=project.id,
        organization_id=project.organization_id,
        sla_policy_mode=(project.sla_policy_mode or "inherit_workspace"),
        effective_policy_source=eff_policy.policy_source,
        has_custom_policy=bool(project.sla_policy is not None),
        can_manage=can_manage,
        project_policy=proj_cfg_dict,
        workspace_policy=_policy_to_dict(ws_policy),
        effective_policy=_policy_to_dict(eff_policy),
        updated_at=project.sla_policy.updated_at if project.sla_policy else None,
        updated_by_id=project.sla_policy.updated_by_id if project.sla_policy else None,
    )


@router.put("/{project_id}/sla-policy", response_model=ProjectSLAPolicyRead)
@router.patch("/{project_id}/sla-policy", response_model=ProjectSLAPolicyRead)
async def update_project_sla_policy(
    project_id: str,
    payload: ProjectSLAPolicyUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Configure project SLA policy mode ('inherit_workspace' or 'project_specific').
    Restricted strictly to Organization Owner and authorized Administrator within project scope.
    Does not alter deadlines or policy snapshots of existing tickets.
    """
    auth_ctx = await resolve_user_membership_context(current_user, db=db)
    if not auth_ctx.authorized or not auth_ctx.organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Active organization membership required.",
        )

    proj_res = await db.execute(
        select(Project)
        .execution_options(populate_existing=True)
        .options(selectinload(Project.sla_policy))
        .where(
            or_(Project.id == project_id, Project.key == project_id),
            Project.organization_id == auth_ctx.organization_id,
        )
    )
    project = proj_res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user, allow_org_admin=False):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    org_role = normalize_org_role(get_user_org_role_sync(current_user, auth_ctx.organization_id))
    if org_role not in ("owner", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only Organization Owners and authorized Administrators can configure project SLA policies.",
        )

    mode = (payload.sla_policy_mode or "").strip().lower()
    if mode not in ("inherit_workspace", "project_specific"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="sla_policy_mode must be 'inherit_workspace' or 'project_specific'.",
        )

    ws_res = await db.execute(
        select(WorkspaceSetting).where(WorkspaceSetting.organization_id == auth_ctx.organization_id)
    )
    ws_setting = ws_res.scalars().first()
    now = datetime.now(timezone.utc)

    if mode == "project_specific":
        existing_cfg = _parse_sla_config_dict(project.sla_policy.sla_config) if project.sla_policy else {}
        ws_fallback = _parse_sla_config_dict(ws_setting.sla_config if ws_setting else None)

        tz_val = (
            payload.timezone
            or existing_cfg.get("timezone")
            or ws_fallback.get("timezone")
            or (ws_setting.timezone if ws_setting else None)
            or "UTC"
        )
        tz_clean = str(tz_val).strip()
        try:
            ZoneInfo(tz_clean)
        except (ZoneInfoNotFoundError, Exception):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid IANA timezone '{tz_clean}'.",
            )

        schedule_val = (
            payload.working_schedule
            or existing_cfg.get("working_schedule")
            or ws_fallback.get("working_schedule")
            or (ws_setting.working_schedule if ws_setting else None)
            or "24x7 Continuous Tier-1 Operations"
        )
        pause_val = (
            payload.pause_on_hold
            if payload.pause_on_hold is not None
            else (
                existing_cfg["pause_on_hold"]
                if "pause_on_hold" in existing_cfg
                else (ws_setting.pause_on_hold if ws_setting else True)
            )
        )
        holidays_val = (
            payload.holidays
            if payload.holidays is not None
            else (existing_cfg.get("holidays") or ws_fallback.get("holidays") or [])
        )
        targets_raw = (
            payload.targets
            if payload.targets is not None
            else (existing_cfg.get("targets") or ws_fallback.get("targets") or {})
        )
        if not isinstance(targets_raw, dict) or not targets_raw:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Project-specific SLA policy requires severity targets.",
            )

        normalized_targets: Dict[str, Any] = {}
        for sev in ("blocker", "critical", "major", "minor"):
            t_obj = targets_raw.get(sev)
            if not isinstance(t_obj, dict):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Missing SLA target configuration for severity '{sev}'.",
                )
            resp_m = _to_target_minutes(t_obj.get("response_value"), t_obj.get("response_unit")) or (
                int(t_obj["response_minutes"]) if t_obj.get("response_minutes") else None
            )
            res_m = _to_target_minutes(t_obj.get("resolution_value"), t_obj.get("resolution_unit")) or (
                int(t_obj["resolution_minutes"]) if t_obj.get("resolution_minutes") else None
            )
            if not resp_m or resp_m <= 0 or not res_m or res_m <= 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Response and resolution targets for '{sev}' must be positive.",
                )
            if resp_m > res_m:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"'{sev}': Response target cannot exceed resolution target.",
                )
            normalized_targets[sev] = {
                "response_value": t_obj.get("response_value", resp_m),
                "response_unit": t_obj.get("response_unit", "minutes"),
                "response_minutes": resp_m,
                "resolution_value": t_obj.get("resolution_value", res_m),
                "resolution_unit": t_obj.get("resolution_unit", "minutes"),
                "resolution_minutes": res_m,
            }

        raw_thresh = payload.thresholds if payload.thresholds is not None else existing_cfg.get("thresholds")
        try:
            warn_c, urg_c, is_def_t = parse_and_validate_sla_thresholds(raw_thresh, strict=True)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            )

        cfg_obj = {
            "configured": True,
            "policy_source": "project",
            "timezone": tz_clean,
            "working_schedule": str(schedule_val).strip(),
            "pause_on_hold": bool(pause_val),
            "holidays": holidays_val,
            "targets": normalized_targets,
            "thresholds": {
                "warning_consumed_pct": warn_c,
                "urgent_consumed_pct": urg_c,
                "breach_consumed_pct": 100,
                "is_default": is_def_t,
            },
        }
        cfg_json = json.dumps(cfg_obj)
        if project.sla_policy:
            project.sla_policy.sla_config = cfg_json
            project.sla_policy.updated_by_id = current_user.id
            project.sla_policy.updated_at = now
        else:
            db.add(
                ProjectSLAPolicy(
                    id=f"psla_{uuid.uuid4().hex[:12]}",
                    organization_id=project.organization_id,
                    project_id=project.id,
                    sla_config=cfg_json,
                    updated_by_id=current_user.id,
                    created_at=now,
                    updated_at=now,
                )
            )
    else:
        # Validate optional thresholds even if provided in payload cleanly
        if payload.thresholds is not None:
            try:
                parse_and_validate_sla_thresholds(payload.thresholds, strict=True)
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

    old_mode = project.sla_policy_mode or "inherit_workspace"
    project.sla_policy_mode = mode
    project.updated_at = now

    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=project.organization_id,
            actor_id=current_user.id,
            action="project_sla_policy_updated",
            details=json.dumps({
                "project_id": project.id,
                "project_key": project.key,
                "old_mode": old_mode,
                "new_mode": mode,
            }),
            created_at=now,
        )
    )
    await db.commit()
    await db.refresh(project, ["sla_policy"])

    await broadcast_project_ws(
        db,
        project,
        project.organization_id,
        payload={"event": "project_sla_policy_updated", "project_id": project.id, "sla_policy_mode": mode},
    )
    return await get_project_sla_policy(project.id, current_user=current_user, db=db)
