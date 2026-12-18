"""
Centralized Organization & Project Authorization Service.

Single source of truth for:
- Organization scoping via active memberships
- Standardized restricted project visibility (`visibility == "restricted"`):
  * Organization Owner has full org-wide access within own organization.
  * ALL other roles, INCLUDING Administrator, require explicit ProjectMember
    or designated Project Lead assignment.
- Organization-level vs Project-level Viewer read-only boundaries
- Restricted-project WebSocket recipient resolution
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set

from fastapi import HTTPException, status
from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.core.websockets import ws_manager
from backend.app.models import Membership, Project, ProjectMember, User
from backend.app.services.membership_auth import (
    get_authorized_org_ids_sync,
    get_user_org_role_sync,
    normalize_org_role,
)

CONTRIBUTOR_PROJECT_ROLES: Set[str] = {
    "owner",
    "lead",
    "admin",
    "manager",
    "project_manager",
    "maintainer",
    "developer",
    "qa",
    "contributor",
    "member",
}

LEADERSHIP_PROJECT_ROLES: Set[str] = {
    "owner",
    "lead",
    "admin",
    "manager",
    "project_manager",
}


RESTRICTED_PROJECT_VISIBILITIES = ("restricted", "private")
ORGANIZATION_PROJECT_VISIBILITIES = ("organization", "org", "public")


def normalize_project_visibility(value: Optional[str], *, strict: bool = False) -> str:
    """Normalize project visibility values to canonical 'organization' or 'restricted'."""
    if value is None:
        return "organization"
    cleaned = str(value).strip().lower()
    if not cleaned:
        return "organization"
    if cleaned in RESTRICTED_PROJECT_VISIBILITIES:
        return "restricted"
    if cleaned in ORGANIZATION_PROJECT_VISIBILITIES:
        return "organization"
    if strict:
        raise ValueError("Visibility must be 'organization' or 'restricted'")
    return cleaned


def is_restricted_project(project: Optional[Project]) -> bool:
    if not project:
        return False
    return (getattr(project, "visibility", None) or "organization").strip().lower() in RESTRICTED_PROJECT_VISIBILITIES


def has_org_wide_project_access(
    current_user: User,
    organization_id: Optional[str],
    *,
    allow_org_admin: bool = False,  # Retained only for signature safety; ignored per policy
) -> bool:
    """
    ONLY Organization Owner holds org-wide visibility across restricted projects.
    Administrators and all other roles require explicit ProjectMember or lead_id assignment.
    """
    _ = allow_org_admin
    if not organization_id:
        return False
    role = normalize_org_role(get_user_org_role_sync(current_user, organization_id))
    return role == "owner"


def accessible_project_filter(
    current_user: User,
    *,
    organization_id: Optional[str] = None,
    allow_org_admin: bool = False,
):
    """Build SQLAlchemy WHERE clauses selecting only Projects authorized for current_user."""
    _ = allow_org_admin
    org_id = organization_id or current_user.organization_id
    if org_id:
        clauses = [Project.organization_id == org_id]
    else:
        auth_orgs = get_authorized_org_ids_sync(current_user)
        if not auth_orgs:
            return [Project.id == "__no_authorized_org__"]
        clauses = [Project.organization_id.in_(auth_orgs)]

    if not has_org_wide_project_access(current_user, org_id):
        normalized_visibility = func.lower(func.trim(Project.visibility))
        clauses.append(
            or_(
                normalized_visibility.notin_(RESTRICTED_PROJECT_VISIBILITIES),
                Project.visibility.is_(None),
                Project.lead_id == current_user.id,
                exists(
                    select(ProjectMember.id).where(
                        ProjectMember.project_id == Project.id,
                        ProjectMember.user_id == current_user.id,
                    )
                ),
            )
        )
    return clauses


async def get_accessible_project_ids(
    db: AsyncSession,
    current_user: User,
    *,
    organization_id: Optional[str] = None,
    allow_org_admin: bool = False,
) -> List[str]:
    """Return IDs of all projects the user is permitted to access in the organization."""
    _ = allow_org_admin
    stmt = select(Project.id).where(
        *accessible_project_filter(
            current_user,
            organization_id=organization_id,
        )
    )
    res = await db.execute(stmt)
    return list(res.scalars().all())


async def is_project_accessible(
    db: AsyncSession,
    project: Optional[Project],
    current_user: User,
    *,
    allow_org_admin: bool = False,
) -> bool:
    """Verify tenant match and restricted-project membership/lead authorization (Owner-only bypass)."""
    _ = allow_org_admin
    if not project:
        return False
    auth_orgs = get_authorized_org_ids_sync(current_user)
    if current_user.organization_id:
        if project.organization_id != current_user.organization_id and project.organization_id not in auth_orgs:
            return False
    elif project.organization_id not in auth_orgs:
        return False

    if not is_restricted_project(project):
        return True

    if has_org_wide_project_access(current_user, project.organization_id):
        return True

    if project.lead_id == current_user.id:
        return True

    pm_res = await db.execute(
        select(ProjectMember.id).where(
            ProjectMember.project_id == project.id,
            ProjectMember.user_id == current_user.id,
        )
    )
    return pm_res.scalars().first() is not None


async def get_accessible_project_or_404(
    db: AsyncSession,
    project_id_or_key: str,
    current_user: User,
    *,
    allow_org_admin: bool = False,
    with_relations: bool = False,
) -> Project:
    """Fetch project by ID or key inside caller's org and enforce restricted project access."""
    _ = allow_org_admin
    auth_orgs = get_authorized_org_ids_sync(current_user)
    org_filter = (
        Project.organization_id == current_user.organization_id
        if current_user.organization_id
        else Project.organization_id.in_(auth_orgs)
    )
    stmt = select(Project).where(
        or_(Project.id == project_id_or_key, Project.key == project_id_or_key),
        org_filter,
    )
    if with_relations:
        stmt = stmt.options(
            selectinload(Project.lead),
            selectinload(Project.members).selectinload(ProjectMember.user),
        )
    res = await db.execute(stmt)
    project = res.scalars().first()
    if not project or not await is_project_accessible(db, project, current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found or not accessible in your organization.",
        )
    return project


async def get_project_member_role(
    db: AsyncSession,
    project: Optional[Project],
    user: Optional[User],
) -> Optional[str]:
    """Return user's persisted lowercase role within `project`, cached per-request on `db.info`."""
    if not project or not user:
        return None
    info_dict = getattr(db, "info", None)
    cache = info_dict.setdefault("_project_member_role_cache", {}) if isinstance(info_dict, dict) else None
    cache_key = (project.id, user.id)
    if isinstance(cache, dict) and cache_key in cache:
        return cache[cache_key]

    res = await db.execute(
        select(ProjectMember.role).where(
            ProjectMember.project_id == project.id,
            ProjectMember.user_id == user.id,
        )
    )
    raw = res.scalars().first()
    role_val = raw.strip().lower() or None if isinstance(raw, str) else None
    if isinstance(cache, dict):
        cache[cache_key] = role_val
    return role_val


def invalidate_request_project_role_cache(
    db: Optional[AsyncSession],
    project_id: Optional[str] = None,
    user_id: Optional[str] = None,
) -> None:
    """Clear per-session project role memoization after membership mutations."""
    if db is None or not hasattr(db, "info"):
        return
    cache = db.info.get("_project_member_role_cache")
    if not isinstance(cache, dict):
        return
    if project_id and user_id:
        cache.pop((project_id, user_id), None)
    else:
        cache.clear()


async def get_user_project_roles_map(
    db: AsyncSession,
    project_ids: Iterable[str],
    user: Optional[User],
) -> Dict[str, Optional[str]]:
    """Batch-fetch persisted ProjectMember roles for `user` across `project_ids` in a single query."""
    clean_ids = list({pid for pid in project_ids if pid})
    if not clean_ids or not user:
        return {}
    res = await db.execute(
        select(ProjectMember.project_id, ProjectMember.role).where(
            ProjectMember.project_id.in_(clean_ids),
            ProjectMember.user_id == user.id,
        )
    )
    roles_map: Dict[str, Optional[str]] = {}
    for pid, raw in res.all():
        roles_map[pid] = raw.strip().lower() or None if isinstance(raw, str) else None
    return roles_map


def is_effective_project_viewer_from_role(
    project: Optional[Project],
    current_user: User,
    pm_role: Optional[str],
) -> bool:
    """Evaluate read-only Viewer status synchronously using a pre-fetched project role."""
    org_id = project.organization_id if project else current_user.organization_id
    org_role = normalize_org_role(
        get_user_org_role_sync(current_user, org_id) if org_id else current_user.role
    )
    if org_role == "owner":
        return False

    if project is None:
        return org_role == "viewer"

    if project.lead_id and project.lead_id == current_user.id:
        return False

    if pm_role == "viewer":
        return True

    if org_role == "viewer":
        return pm_role not in CONTRIBUTOR_PROJECT_ROLES

    return False


async def is_effective_project_viewer(
    db: AsyncSession,
    project: Optional[Project],
    current_user: User,
) -> bool:
    """
    Determine whether `current_user` is effectively read-only in `project` (or org-wide if project is None):
    - Organization Owner and designated Project Lead are never treated as read-only Viewers.
    - Explicit ProjectMember.role == 'viewer' forces read-only within that project (unless Owner or Lead).
    - Organization Viewer is read-only UNLESS granted an explicit contributor/leadership ProjectMember role
      (or designated as Project Lead) within that project.
    """
    org_id = project.organization_id if project else current_user.organization_id
    org_role = normalize_org_role(
        get_user_org_role_sync(current_user, org_id) if org_id else current_user.role
    )
    if org_role == "owner":
        return False

    if project is None:
        return org_role == "viewer"

    if project.lead_id and project.lead_id == current_user.id:
        return False

    pm_role = await get_project_member_role(db, project, current_user)
    return is_effective_project_viewer_from_role(project, current_user, pm_role)


async def ensure_project_write_access(
    db: AsyncSession,
    project: Optional[Project],
    current_user: User,
    *,
    action_label: str = "modify workspace content",
    verified_accessible: bool = False,
) -> None:
    """
    Raise 404 if project is inaccessible and 403 if the user is effectively read-only (org or project Viewer).
    """
    if not verified_accessible and project is not None and not await is_project_accessible(db, project, current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found or not accessible in your organization.",
        )

    if await is_effective_project_viewer(db, project, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "viewer_read_only",
                "message": f"Read-only Viewers are not permitted to {action_label}.",
            },
        )


async def has_project_role_or_org_role(
    db: AsyncSession,
    project: Optional[Project],
    current_user: User,
    *,
    allowed_org_roles: Set[str],
    allowed_project_roles: Set[str] = LEADERSHIP_PROJECT_ROLES,
    include_project_lead: bool = True,
) -> bool:
    """
    Check whether caller holds an allowed organization role (when not project-viewer overridden)
    or an explicitly granted project role within `project`.
    """
    if not project or not await is_project_accessible(db, project, current_user):
        return False

    org_role = normalize_org_role(get_user_org_role_sync(current_user, project.organization_id))
    if org_role == "owner":
        return True

    if include_project_lead and project.lead_id and project.lead_id == current_user.id:
        return True

    pm_role = await get_project_member_role(db, project, current_user)
    if pm_role == "viewer":
        return False

    if org_role in allowed_org_roles and org_role != "viewer":
        return True

    return bool(pm_role and pm_role in allowed_project_roles)


async def can_delete_project_file(
    db: AsyncSession,
    project: Project,
    uploader_id: Optional[str],
    current_user: User,
) -> bool:
    """
    Project file deletion policy:
    - Allowed for Owner, authorized Administrator (with project access), designated Project Lead,
      and original uploader.
    - Effective read-only Viewers (including original uploaders) are denied.
    """
    if not await is_project_accessible(db, project, current_user):
        return False

    if await is_effective_project_viewer(db, project, current_user):
        return False

    org_role = normalize_org_role(get_user_org_role_sync(current_user, project.organization_id))
    if org_role in ("owner", "admin"):
        return True

    if project.lead_id and project.lead_id == current_user.id:
        return True

    pm_role = await get_project_member_role(db, project, current_user)
    if pm_role in ("owner", "lead", "admin"):
        return True

    return bool(uploader_id and uploader_id == current_user.id)


async def get_restricted_project_authorized_user_ids(
    db: AsyncSession,
    project: Project,
    *,
    include_admins: bool = False,  # Retained only for signature compatibility; non-member admins NEVER bypass
) -> Set[str]:
    """
    Resolve active user IDs authorized to receive live WebSocket/notification events for a restricted project.
    """
    _ = include_admins
    authorized_ids: Set[str] = set()
    if project.lead_id:
        authorized_ids.add(project.lead_id)

    pm_res = await db.execute(
        select(ProjectMember.user_id).where(ProjectMember.project_id == project.id)
    )
    for uid in pm_res.scalars().all():
        if uid:
            authorized_ids.add(uid)

    owner_mem_res = await db.execute(
        select(Membership.user_id).where(
            Membership.organization_id == project.organization_id,
            Membership.status == "active",
            Membership.role == "owner",
        )
    )
    for uid in owner_mem_res.scalars().all():
        if uid:
            authorized_ids.add(uid)

    return authorized_ids


async def broadcast_project_ws(
    db: AsyncSession,
    project: Optional[Project],
    workspace_id: str,
    *,
    event_type: Optional[str] = None,
    data: Optional[dict] = None,
    payload: Optional[dict] = None,
    include_admins: bool = False,
    precomputed_user_ids: Optional[Set[str]] = None,
) -> None:
    """
    Broadcast a WebSocket event scoped cleanly to authorized users when `project` is restricted,
    or to the workspace when organization-wide.
    """
    _ = include_admins
    if not workspace_id:
        return

    if is_restricted_project(project) or precomputed_user_ids is not None:
        recipients = (
            precomputed_user_ids
            if precomputed_user_ids is not None
            else await get_restricted_project_authorized_user_ids(db, project)
        )
        if payload is not None:
            await ws_manager.broadcast_payload_to_users(workspace_id, recipients, payload)
        elif event_type is not None:
            await ws_manager.broadcast_to_users(workspace_id, recipients, event_type, data or {})
        return

    if payload is not None:
        await ws_manager.broadcast_to_workspace(workspace_id, payload)
    elif event_type is not None:
        await ws_manager.broadcast(workspace_id, event_type, data or {})
