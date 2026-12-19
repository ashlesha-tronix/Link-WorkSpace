import os
import html
import uuid
import json
import time
import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timedelta, timezone
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from sqlalchemy import select, and_, or_, desc, func, update, delete, inspect as sa_inspect
from sqlalchemy.orm import joinedload, selectinload, noload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from backend.app.core.config import settings
from backend.app.database import get_db
from backend.app.utils.db_errors import is_unique_constraint_violation
from backend.app.dependencies import get_current_active_user
from backend.app.services.sla import (
    _as_utc,
    add_working_minutes,
    add_working_seconds,
    build_sla_policy_snapshot,
    calculate_working_seconds_between,
    compute_ticket_ack_info,
    compute_ticket_sla_details,
    extract_ticket_lifecycle_timestamps,
    get_acknowledgment_target_minutes,
    get_first_response_target_minutes,
    get_resolution_target_minutes,
    is_active_sla_breach,
    resolve_effective_sla_policy,
    resolve_effective_sla_policy_for_ticket,
)
from backend.app.services.sla_alerts import evaluate_and_dispatch_sla_alerts
from backend.app.services.storage_service import (
    StorageError,
    build_binary_response,
    build_ticket_attachment_key,
    raise_post_commit_cleanup_failure,
    read_upload_bytes,
    sanitize_filename,
    storage_service,
    validate_storage_configuration,
)
from backend.app.services.notification_emails import (
    EmailRecipient,
    dispatch_assignment_emails,
    dispatch_generic_notification_emails,
    load_org_notification_config,
    parse_org_notification_config,
    resolve_authorized_email_recipients,
)
from backend.app.routes.files import _safe_header_filename
from backend.app.routes.sla import DEFAULT_POLICIES
from backend.app.routes.notifications import (
    create_in_app_notifications,
    broadcast_notification_events,
)
from backend.app.models import (
    Ticket,
    Project,
    ProjectSLAPolicy,
    User,
    Organization,
    ProjectMember,
    Membership,
    TicketComment,
    TicketAttachment,
    TicketActivity,
    TicketHandoff,
    TicketAssignmentHistory,
    AuditLog,
    Notification,
    Task,
    TaskActivity,
    WorkspaceSetting,
    RCARecord,
)
from backend.app.enums import TicketStatus
from fastapi.responses import FileResponse
from backend.app.utils.address_builder import build_ticket_attachment_url, build_public_url
from backend.app.schemas import (
    UserRead,
    TicketCreate,
    TicketUpdate,
    TicketStatusChangeRequest,
    TicketSeverityChangeRequest,
    TicketReassignRequest,
    TicketDeadlineChangeRequest,
    TicketReopenRequest,
    TicketCloseRequest,
    TicketAcceptRequest,
    TicketStartWorkRequest,
    TicketDeclineRequest,
    TicketPassRequest,
    TicketHoldRequest,
    TicketResumeRequest,
    TicketOwnerReassignRequest,
    TicketRead,
    TicketAssignmentHistoryRead,
    SLATicketSummary,
    TicketRCASummary,
    TicketStats,
    CriticalIssuesResponse,
    CriticalIssuesKPI,
    PendingTicketAckItem,
    PendingTicketAckListResponse,
    TicketCommentCreate,
    TicketCommentRead,
    TicketAttachmentRead,
    TicketActivityRead,
    TicketHandoffRead,
)
from backend.app.core.websockets import ws_manager, authenticate_ws, revalidate_ws_membership, open_ws_db_session, ws_no_db
from backend.app.services.membership_auth import (
    get_authorized_org_ids_sync,
    get_user_org_role_sync,
    is_org_owner_sync,
    load_user_memberships,
    normalize_org_role,
)
from backend.app.services.ticket_ack import (
    compute_ticket_assignment_key,
    ensure_ticket_acknowledged_for_mutation,
)
from backend.app.services.project_auth import (
    accessible_project_filter,
    broadcast_project_ws,
    ensure_project_write_access,
    get_accessible_project_or_404,
    get_restricted_project_authorized_user_ids,
    get_user_project_roles_map,
    is_effective_project_viewer,
    is_effective_project_viewer_from_role,
    is_project_accessible,
    is_restricted_project,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_CREATE_TICKET_IDEMPOTENCY_TTL_SECONDS = 600.0
_CREATE_TICKET_IDEMPOTENCY_MAX_ENTRIES = 512
_create_ticket_idempotency_cache: Dict[Tuple[str, str, str], Tuple[float, TicketRead]] = {}
_create_ticket_idempotency_inflight: Dict[Tuple[str, str, str], asyncio.Future] = {}


def _prune_create_ticket_idempotency_cache(now_mono: float) -> None:
    expired = [
        k for k, (expires_at, _) in _create_ticket_idempotency_cache.items()
        if expires_at <= now_mono
    ]
    for k in expired:
        _create_ticket_idempotency_cache.pop(k, None)
    while len(_create_ticket_idempotency_cache) >= _CREATE_TICKET_IDEMPOTENCY_MAX_ENTRIES:
        oldest_key = next(iter(_create_ticket_idempotency_cache))
        _create_ticket_idempotency_cache.pop(oldest_key, None)


async def _deliver_ticket_creation_emails(
    *,
    ticket_id: str,
    ticket_number: str,
    title: str,
    severity: str,
    project_name: str,
    actor_name: str,
    ack_required: bool,
    due_label: Optional[str],
    assign_email_recipients: List[EmailRecipient],
    p0_email_recipients: List[EmailRecipient],
) -> None:
    """Post-commit background notification dispatcher with structured observability."""
    try:
        if assign_email_recipients:
            await dispatch_assignment_emails(
                assign_email_recipients,
                entity_type="ticket",
                item_number=ticket_number,
                title=title,
                project_name=project_name,
                actor_name=actor_name,
                event_heading="New Ticket Assigned to You",
                summary_text=f"{actor_name} assigned ticket {ticket_number} ({title}) to you.",
                target_route=f"/workspace/tickets/{ticket_id}",
                action_label="Open & Acknowledge Ticket",
                priority_or_severity=severity,
                ack_required=ack_required,
                due_label=due_label,
                event_tag="ticket_assigned",
            )
        if p0_email_recipients:
            await dispatch_generic_notification_emails(
                p0_email_recipients,
                subject=f"[P0 Blocker] {ticket_number}: {title}",
                heading=f"P0 Blocker Ticket Created: {ticket_number}",
                summary_text=f"{actor_name} reported a P0 blocker ticket in {project_name}: {title}.",
                target_route=f"/workspace/tickets/{ticket_id}",
                action_label="Inspect Blocker Ticket",
                details=[("Ticket", f"{ticket_number} — {title}"), ("Project", project_name), ("Severity", "BLOCKER")],
                badge_text="P0 Blocker",
                badge_tone="danger",
                event_tag="p0_created",
            )
    except Exception as exc:
        logger.error(
            "Post-commit ticket notification dispatch failed cleanly for %s (%s): %s",
            ticket_number,
            ticket_id,
            type(exc).__name__,
        )


async def _deliver_ticket_decline_emails(
    *,
    ticket_id: str,
    ticket_number: str,
    title: str,
    severity: str,
    project_name: str,
    actor_name: str,
    decline_reason_plain: str,
    recipients: List[EmailRecipient],
) -> None:
    """Post-commit background email dispatcher for declined ticket assignments."""
    if not recipients:
        return
    try:
        summary = (
            f"{actor_name} declined ticket {ticket_number} ({title}). "
            f"Reason: {decline_reason_plain}. Reassignment is required."
        )
        await dispatch_generic_notification_emails(
            recipients,
            subject=f"[{ticket_number}] Assignment Declined — Reassignment Required",
            heading="Ticket Assignment Declined",
            summary_text=summary,
            target_route=f"/workspace/tickets/{ticket_id}",
            action_label="Review & Reassign Ticket",
            details=[
                ("Ticket", f"{ticket_number} — {title}"),
                ("Project", project_name),
                ("Severity", (severity or "major").upper()),
                ("Declined By", actor_name),
                ("Decline Reason", decline_reason_plain),
                ("Action Required", "Reassignment Required"),
            ],
            badge_text="Awaiting Reassignment",
            badge_tone="warning",
            event_tag="ticket_declined",
        )
    except Exception as exc:
        logger.error(
            "Post-commit ticket decline notification dispatch failed cleanly for %s (%s): %s",
            ticket_number,
            ticket_id,
            type(exc).__name__,
        )


async def _deliver_ticket_reassign_emails(
    *,
    ticket_id: str,
    ticket_number: str,
    title: str,
    severity: str,
    project_name: str,
    actor_name: str,
    reassign_actor_title: str,
    msg: str,
    due_label: Optional[str],
    target_email_recs: List[EmailRecipient],
    other_email_recs: List[EmailRecipient],
    other_body: str,
) -> None:
    """Post-commit background email dispatcher for ticket reassignments."""
    try:
        if target_email_recs:
            await dispatch_assignment_emails(
                target_email_recs,
                entity_type="ticket",
                item_number=ticket_number,
                title=title,
                project_name=project_name,
                actor_name=actor_name,
                event_heading="Ticket Reassigned to You",
                summary_text=f"{reassign_actor_title} reassigned ticket {ticket_number} to you: {msg[:300]}",
                target_route=f"/workspace/tickets/{ticket_id}",
                action_label="Open & Acknowledge Ticket",
                priority_or_severity=severity,
                ack_required=True,
                due_label=due_label,
                event_tag="ticket_reassigned",
            )
        if other_email_recs:
            await dispatch_generic_notification_emails(
                other_email_recs,
                subject=f"[{ticket_number}] Ticket Reassigned",
                heading="Ticket Reassigned",
                summary_text=other_body,
                target_route=f"/workspace/tickets/{ticket_id}",
                action_label="View Ticket",
                details=[("Ticket", f"{ticket_number} — {title}"), ("Project", project_name)],
                badge_text="Reassigned",
                badge_tone="neutral",
                event_tag="ticket_status_transition",
            )
    except Exception as exc:
        logger.error(
            "Post-commit ticket reassign notification dispatch failed cleanly for %s (%s): %s",
            ticket_number,
            ticket_id,
            type(exc).__name__,
        )


def _is_qualifying_first_response_comment(
    ticket: Ticket,
    *,
    author_id: str,
    is_internal: bool,
    content_text: str,
    has_attachments: bool,
) -> bool:
    """
    Determine whether a newly posted ticket comment satisfies First-Response SLA:
    - Never satisfies when marked private/internal.
    - Never overwrites an already-recorded first_response_at or applies to terminal tickets.
    - Requires meaningful text content or at least one attachment.
    - Must come from an authorized responder visible to the reporter (a reporter commenting
      on their own ticket does not satisfy responder SLA unless they are also the assignee).
    """
    if is_internal:
        return False
    if ticket.first_response_at is not None:
        return False
    if (ticket.status or "").strip().lower() in ("resolved", "closed"):
        return False
    if not content_text and not has_attachments:
        return False
    if ticket.reporter_id and author_id == ticket.reporter_id and ticket.assignee_id != author_id:
        return False
    return True


async def _resolve_decline_notification_recipients(
    db: AsyncSession,
    ticket: Ticket,
    *,
    actor_id: str,
    prev_assigner_id: Optional[str] = None,
) -> List[str]:
    """
    Collect deduplicated, tenant-isolated user IDs to notify when a pending assignment is declined:
    1. Assigner responsible for the declined assignment.
    2. Project lead and project managers/leads on the ticket's project.
    3. Org-level managers/leads (subject to restricted project access).
    4. Fallback to active org owners/admins when no responsible assigner/manager/lead exists.
    Excludes the declining actor.
    """
    if not ticket.project:
        return []
    org_id = ticket.project.organization_id
    candidates: List[str] = []

    if prev_assigner_id:
        candidates.append(prev_assigner_id)
    if ticket.assigned_by:
        candidates.append(ticket.assigned_by)
    if ticket.project.lead_id:
        candidates.append(ticket.project.lead_id)

    pm_res = await db.execute(
        select(ProjectMember.user_id, ProjectMember.role).where(
            ProjectMember.project_id == ticket.project_id,
        )
    )
    pm_roles_map: Dict[str, str] = {}
    for uid, role in pm_res.all():
        r = (role or "").strip().lower()
        pm_roles_map[uid] = r
        if r in ("manager", "project_manager", "lead", "owner"):
            candidates.append(uid)

    org_mgr_res = await db.execute(
        select(Membership.user_id, Membership.role).where(
            Membership.organization_id == org_id,
            Membership.status == "active",
            Membership.role.in_(["manager", "project_manager", "lead"]),
        )
    )
    for uid, _ in org_mgr_res.all():
        candidates.append(uid)

    # Verify active org membership & exclude actor_id + restricted non-members
    active_org_res = await db.execute(
        select(Membership.user_id, Membership.role).where(
            Membership.organization_id == org_id,
            Membership.status == "active",
        )
    )
    active_roles: Dict[str, str] = {}
    for uid, r in active_org_res.all():
        active_roles[uid] = (r or "").strip().lower()

    authorized_restricted: Optional[set] = None
    if is_restricted_project(ticket.project):
        authorized_restricted = set(await get_restricted_project_authorized_user_ids(db, ticket.project))

    def _eligible(uid: Optional[str]) -> bool:
        if not uid or uid == actor_id or uid not in active_roles:
            return False
        org_role = active_roles[uid]
        if org_role == "viewer":
            return False
        pm_role = pm_roles_map.get(uid)
        is_project_lead = bool(ticket.project.lead_id and ticket.project.lead_id == uid)
        if pm_role == "viewer" and not is_project_lead and org_role != "owner":
            return False
        if authorized_restricted is not None and uid not in authorized_restricted and org_role != "owner":
            return False
        return True

    deduped: List[str] = []
    seen = set()
    for uid in candidates:
        if _eligible(uid) and uid not in seen:
            seen.add(uid)
            deduped.append(uid)

    if not deduped:
        for uid, role in active_roles.items():
            if role in ("owner", "admin") and _eligible(uid) and uid not in seen:
                seen.add(uid)
                deduped.append(uid)

    return deduped


def _capture_legacy_pending_snapshot(ticket: Ticket) -> Optional[Dict[str, Any]]:
    """
    Capture pre-mutation pending assignment metadata before SQL UPDATE synchronization,
    so pre-031 pending assignments without an initial TicketAssignmentHistory row close cleanly
    using only real timestamps (never fabricated).
    """
    if (
        (getattr(ticket, "ack_status", None) or "").strip().lower() != "pending"
        or not ticket.assignee_id
        or ticket.assigned_at is None
    ):
        return None
    assigned_utc = _as_utc(ticket.assigned_at)
    if assigned_utc is None:
        return None
    org_id = ticket.project.organization_id if getattr(ticket, "project", None) is not None else None
    return {
        "organization_id": org_id,
        "assignee_id": ticket.assignee_id,
        "assigned_by_id": ticket.assigned_by,
        "assigned_at": assigned_utc,
        "assignment_kind": "handoff" if (ticket.status or "").strip().lower() == "passed" else "assign",
        "assignment_key": compute_ticket_assignment_key(ticket),
    }


async def _close_pending_assignment_history_cycle(
    db: AsyncSession,
    ticket: Ticket,
    *,
    now: datetime,
    outcome: str,
    decline_reason: Optional[str] = None,
    legacy_pending_snapshot: Optional[Dict[str, Any]] = None,
) -> None:
    """Close any currently open pending assignment cycle on this ticket."""
    pending_res = await db.execute(
        select(TicketAssignmentHistory)
        .where(
            TicketAssignmentHistory.ticket_id == ticket.id,
            TicketAssignmentHistory.outcome == "pending",
        )
        .order_by(desc(TicketAssignmentHistory.cycle_number))
    )
    pending_rows = pending_res.scalars().all()
    if not pending_rows:
        # Handle legacy pending assignments created before migration 031 (no initial history row)
        # using real captured assigned_at only — never fabricate historical timestamps.
        if legacy_pending_snapshot and legacy_pending_snapshot.get("assigned_at") is not None:
            org_id = legacy_pending_snapshot.get("organization_id")
            if not org_id:
                org_id = await db.scalar(select(Project.organization_id).where(Project.id == ticket.project_id))
            assigned_utc = legacy_pending_snapshot["assigned_at"]
            assignee_id = legacy_pending_snapshot.get("assignee_id")
            if org_id and assignee_id:
                max_cycle_res = await db.execute(
                    select(func.max(TicketAssignmentHistory.cycle_number)).where(
                        TicketAssignmentHistory.ticket_id == ticket.id
                    )
                )
                next_cycle = int(max_cycle_res.scalar() or 0) + 1
                resp_secs = max(0, int((now - assigned_utc).total_seconds()))
                row = TicketAssignmentHistory(
                    id=str(uuid.uuid4()),
                    ticket_id=ticket.id,
                    organization_id=org_id,
                    cycle_number=next_cycle,
                    assignment_kind=legacy_pending_snapshot.get("assignment_kind") or "assign",
                    assignee_id=assignee_id,
                    assigned_by_id=legacy_pending_snapshot.get("assigned_by_id"),
                    assignment_key=legacy_pending_snapshot.get("assignment_key") or compute_ticket_assignment_key(ticket),
                    assigned_at=assigned_utc,
                    ack_target_minutes=None,
                    ack_deadline=None,
                    outcome=outcome,
                    responded_at=now,
                    response_seconds=resp_secs,
                    was_overdue=False,
                    decline_reason=decline_reason if outcome == "declined" else None,
                    created_at=assigned_utc,
                )
                db.add(row)
        return
    for idx, row in enumerate(pending_rows):
        row_outcome = outcome if idx == 0 else "superseded"
        assigned_utc = _as_utc(row.assigned_at) or now
        resp_secs = max(0, int((now - assigned_utc).total_seconds()))
        deadline_utc = _as_utc(row.ack_deadline)
        was_over = bool(deadline_utc is not None and now > deadline_utc)
        row.outcome = row_outcome
        row.responded_at = now
        row.response_seconds = resp_secs
        row.was_overdue = was_over
        if row_outcome == "declined" and decline_reason is not None:
            row.decline_reason = decline_reason


async def _open_assignment_history_cycle(
    db: AsyncSession,
    *,
    ticket: Ticket,
    organization_id: str,
    assignment_kind: str,
    assignee_id: Optional[str],
    assigned_by_id: Optional[str],
    assignment_key: str,
    assigned_at: datetime,
    outcome: str = "pending",
    responded_at: Optional[datetime] = None,
    ack_limit_minutes: Optional[int] = None,
    ack_deadline: Optional[datetime] = None,
) -> Optional[TicketAssignmentHistory]:
    """Create a new TicketAssignmentHistory cycle after closing any superseded pending cycle."""
    if not assignee_id:
        return None
    max_cycle_res = await db.execute(
        select(func.max(TicketAssignmentHistory.cycle_number)).where(
            TicketAssignmentHistory.ticket_id == ticket.id
        )
    )
    next_cycle = int(max_cycle_res.scalar() or 0) + 1
    row = TicketAssignmentHistory(
        id=str(uuid.uuid4()),
        ticket_id=ticket.id,
        organization_id=organization_id,
        cycle_number=next_cycle,
        assignment_kind=assignment_kind,
        assignee_id=assignee_id,
        assigned_by_id=assigned_by_id,
        assignment_key=assignment_key,
        assigned_at=assigned_at,
        ack_target_minutes=ack_limit_minutes,
        ack_deadline=ack_deadline,
        outcome=outcome,
        responded_at=responded_at,
        response_seconds=0 if outcome == "accepted" and responded_at == assigned_at else None,
        was_overdue=False,
        decline_reason=None,
        created_at=assigned_at,
    )
    db.add(row)
    return row


def _evaluate_internal_comment_access(
    *,
    user_id: str,
    org_role: Optional[str],
    pm_role: Optional[str],
    ticket: Ticket,
    restricted_allowed: Optional[set] = None,
) -> bool:
    """
    Core rule deciding whether user_id may read/write internal comments on ticket:
    - Org owners always have access within their organization.
    - Effective project/org viewers are always blocked.
    - Non-member users on restricted projects are blocked.
    - Non-assignee, non-governance ticket reporters are blocked.
    """
    project = getattr(ticket, "project", None)
    if not user_id or not project or not org_role:
        return False
    norm_org = (org_role or "").strip().lower()
    norm_pm = (pm_role or "").strip().lower() if pm_role is not None else None
    is_proj_lead = bool(project.lead_id and project.lead_id == user_id)

    if norm_org == "owner":
        return True
    if restricted_allowed is not None and user_id not in restricted_allowed and not is_proj_lead:
        return False
    if norm_org == "viewer" or (norm_pm == "viewer" and not is_proj_lead):
        return False

    is_governance = (
        is_proj_lead
        or norm_pm in ("owner", "manager", "project_manager", "lead")
        or norm_org in ("manager", "project_manager", "lead")
    )
    if ticket.reporter_id == user_id and ticket.assignee_id != user_id and not is_governance:
        return False
    return True


async def can_user_access_internal_comments(
    db: AsyncSession,
    user: Optional[User],
    ticket: Optional[Ticket],
) -> bool:
    """Verify whether user is authorized to view or post internal responder notes on ticket."""
    if not user or not ticket or not getattr(ticket, "project", None):
        return False
    project = ticket.project
    org_role = get_user_org_role_sync(user, project.organization_id)
    if not org_role:
        return False
    if org_role == "owner":
        return True

    # Look up project member role cleanly (reuse loaded project.members or request cache)
    pm_role: Optional[str] = None
    proj_insp = sa_inspect(project)
    if "members" not in proj_insp.unloaded:
        for pm in project.members or []:
            if pm.user_id == user.id:
                pm_role = (pm.role or "").strip().lower()
                break
    else:
        cache = db.info.setdefault("_internal_pm_role_cache", {}) if hasattr(db, "info") else None
        cache_key = (project.id, user.id)
        if cache is not None and cache_key in cache:
            pm_role = cache[cache_key]
        else:
            pm_val = await db.scalar(
                select(ProjectMember.role).where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == user.id,
                )
            )
            pm_role = (pm_val or "").strip().lower() if pm_val is not None else None
            if cache is not None:
                cache[cache_key] = pm_role

    restricted_allowed: Optional[set] = None
    if is_restricted_project(project):
        restricted_allowed = set(await get_restricted_project_authorized_user_ids(db, project))

    return _evaluate_internal_comment_access(
        user_id=user.id,
        org_role=org_role,
        pm_role=pm_role,
        ticket=ticket,
        restricted_allowed=restricted_allowed,
    )


async def _resolve_internal_comment_ws_user_ids(
    db: AsyncSession,
    ticket: Ticket,
) -> List[str]:
    """Return active organization user IDs authorized to receive internal comment WS events."""
    project = getattr(ticket, "project", None)
    if not project:
        return []
    org_res = await db.execute(
        select(Membership.user_id, Membership.role).where(
            Membership.organization_id == project.organization_id,
            Membership.status == "active",
        )
    )
    pm_res = await db.execute(
        select(ProjectMember.user_id, ProjectMember.role).where(
            ProjectMember.project_id == project.id,
        )
    )
    pm_map: Dict[str, str] = {uid: (r or "").strip().lower() for uid, r in pm_res.all()}
    restricted_allowed: Optional[set] = None
    if is_restricted_project(project):
        restricted_allowed = set(await get_restricted_project_authorized_user_ids(db, project))

    allowed_ids: List[str] = []
    for uid, org_role in org_res.all():
        if _evaluate_internal_comment_access(
            user_id=uid,
            org_role=org_role,
            pm_role=pm_map.get(uid),
            ticket=ticket,
            restricted_allowed=restricted_allowed,
        ):
            allowed_ids.append(uid)
    return allowed_ids


async def _resolve_ticket_ack_target(
    db: AsyncSession,
    ticket: Ticket,
    *,
    organization_id: str,
    now: datetime,
) -> Tuple[Optional[int], Optional[datetime]]:
    ws_setting = await _load_org_workspace_setting(db, organization_id)
    proj_sla = None
    if getattr(ticket, "project", None) is not None and "sla_policy" not in sa_inspect(ticket.project).unloaded:
        proj_sla = getattr(ticket.project, "sla_policy", None)
    eff_policy = resolve_effective_sla_policy_for_ticket(
        ticket,
        workspace_setting=ws_setting,
        project_sla_policy=proj_sla,
    )
    ack_minutes = get_acknowledgment_target_minutes(
        getattr(ticket, "severity", None),
        sla_config=eff_policy,
        default_minutes=getattr(settings, "TICKET_ACK_DEFAULT_MINUTES", None),
    )
    ack_dl = (
        add_working_minutes(now, ack_minutes, sla_config=eff_policy, workspace_setting=ws_setting)
        if ack_minutes
        else None
    )
    return ack_minutes, ack_dl


async def _load_ticket_detail_for_response(db: AsyncSession, ticket_id: str) -> Optional[Ticket]:
    # Expire only matching cached Ticket object(s) in the identity map (not User/Membership objects)
    # so expire_on_commit=False never serves stale ticket columns or unloaded assignment_histories.
    for obj in list(db.identity_map.values()):
        if isinstance(obj, Ticket) and getattr(obj, "id", None) == ticket_id:
            db.expire(obj)

    res = await db.execute(
        select(Ticket).options(
            joinedload(Ticket.assignee),
            joinedload(Ticket.reporter),
            joinedload(Ticket.assigner),
            joinedload(Ticket.declined_by),
            joinedload(Ticket.project).joinedload(Project.sla_policy),
            joinedload(Ticket.task).joinedload(Task.assignee),
            joinedload(Ticket.task).joinedload(Task.project),
            selectinload(Ticket.comments).joinedload(TicketComment.author),
            selectinload(Ticket.comments).selectinload(TicketComment.attachments).joinedload(TicketAttachment.uploader),
            selectinload(Ticket.attachments).joinedload(TicketAttachment.uploader),
            selectinload(Ticket.activities).joinedload(TicketActivity.actor),
            selectinload(Ticket.handoffs).joinedload(TicketHandoff.from_user),
            selectinload(Ticket.handoffs).joinedload(TicketHandoff.to_user),
            selectinload(Ticket.assignment_histories).joinedload(TicketAssignmentHistory.assignee),
            selectinload(Ticket.assignment_histories).joinedload(TicketAssignmentHistory.assigned_by),
        ).where(Ticket.id == ticket_id)
    )
    return res.unique().scalars().first()

ALLOWED_ATTACHMENT_EXTENSIONS = set(getattr(settings, "ATTACHMENT_ALLOWED_EXTENSIONS", [
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".pdf", ".txt", ".json", ".csv", ".log"
]))


@router.websocket("/ws/{workspace_id}")
async def tickets_websocket_endpoint(
    websocket: WebSocket,
    workspace_id: str,
    db: Optional[AsyncSession] = Depends(ws_no_db)
):
    """Authenticated and workspace-scoped WebSocket endpoint for real-time ticket events."""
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


# =========================================================================
# STATIC ROUTES (MUST BE DECLARED BEFORE /{ticket_id})
# =========================================================================

@router.get("/critical", response_model=CriticalIssuesResponse)
async def get_critical_priority_issues(
    project_id: Optional[str] = Query(None, description="Optional project filter"),
    assignee_id: Optional[str] = Query(None, description="Filter by assignee user ID"),
    sla_status: Optional[str] = Query(None, description="Filter by SLA status: breached, approaching, stable"),
    sort_by: Optional[str] = Query("severity", description="Sort by: severity, deadline, updated"),
    sort_order: Optional[str] = Query("desc", description="Sort order: asc, desc"),
    search: Optional[str] = Query(None, description="Search by title or ticket number"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Screen 69: Live Incident Queue with KPI Impact summary and multi-tier filtering."""
    query = (
        select(Ticket)
        .options(
            selectinload(Ticket.assignee),
            selectinload(Ticket.reporter),
            selectinload(Ticket.assigner),
            selectinload(Ticket.project).selectinload(Project.sla_policy),
            selectinload(Ticket.comments),
            selectinload(Ticket.attachments),
            selectinload(Ticket.activities),
        )
        .join(Ticket.project)
        .where(*accessible_project_filter(current_user, allow_org_admin=False))
    )

    if project_id and project_id.lower() != "all":
        query = query.where(Ticket.project_id == project_id)
    if assignee_id and assignee_id.lower() != "all":
        query = query.where(Ticket.assignee_id == assignee_id)
    if search:
        s = f"%{search.strip()}%"
        query = query.where(Ticket.title.ilike(s) | Ticket.ticket_number.ilike(s))

    if sort_by == "deadline":
        order_col = Ticket.deadline.asc() if sort_order == "asc" else Ticket.deadline.desc()
        query = query.order_by(order_col.nullslast(), desc(Ticket.created_at))
    elif sort_by == "updated":
        order_col = Ticket.updated_at.asc() if sort_order == "asc" else Ticket.updated_at.desc()
        query = query.order_by(order_col, desc(Ticket.created_at))
    else:
        query = query.order_by(desc(Ticket.created_at))

    res = await db.execute(query)
    all_tickets = res.scalars().all()

    await _enrich_and_notify_overdue_ack(db, all_tickets, current_user.organization_id)

    now = datetime.now(timezone.utc)
    ws_setting = await _load_org_workspace_setting(db, current_user.organization_id)
    blockers = []
    critical = []
    major = []

    sla_breached_count = 0

    for t in all_tickets:
        can_internal_t = await can_user_access_internal_comments(db, current_user, t)
        t_read = _serialize_ticket_read(
            t, ws_setting=ws_setting, now=now, include_internal=can_internal_t
        )
        sla_d = t_read.sla_summary
        is_breached = bool(sla_d.is_breached) if sla_d else is_active_sla_breach(t, now)
        is_approaching = bool(sla_d.is_approaching_breach) if sla_d else False
        if is_breached:
            sla_breached_count += 1

        # Check sla_status filter if specified
        if sla_status and sla_status.lower() != "all":
            flt = sla_status.lower()
            if flt == "breached" and not is_breached:
                continue
            elif flt == "approaching" and not is_approaching:
                continue
            elif flt == "stable" and (is_breached or is_approaching):
                continue

        sev = (t.severity or "").lower()
        if sev == "blocker":
            blockers.append(t_read)
        elif sev == "critical":
            critical.append(t_read)
        elif sev == "major":
            major.append(t_read)

    kpi = CriticalIssuesKPI(
        blockers_active=len([t for t in blockers if t.status not in ("resolved", "closed")]),
        critical_incidents=len([t for t in critical if t.status not in ("resolved", "closed")]),
        major_issues=len([t for t in major if t.status not in ("resolved", "closed")]),
        sla_breached=sla_breached_count,
        sync_interval_sec=5,
    )

    return CriticalIssuesResponse(
        kpi=kpi,
        blockers=blockers,
        critical=critical,
        major=major,
    )


@router.get("/stats", response_model=TicketStats)
async def get_ticket_stats(
    project_id: Optional[str] = Query(None, description="Optional project filter"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Screen 61: Summary counts for dashboard stat cards."""
    query = (
        select(Ticket)
        .options(
            noload(Ticket.comments),
            noload(Ticket.attachments),
            selectinload(Ticket.activities),
            noload(Ticket.handoffs),
            noload(Ticket.assignee),
            noload(Ticket.reporter),
            noload(Ticket.assigner),
            noload(Ticket.task),
        )
        .join(Ticket.project)
        .where(*accessible_project_filter(current_user, allow_org_admin=False))
    )
    if project_id and project_id.lower() != "all":
        query = query.where(Ticket.project_id == project_id)

    res = await db.execute(query)
    tickets = res.scalars().all()

    now = datetime.now(timezone.utc)
    ws_setting = await _load_org_workspace_setting(db, current_user.organization_id)
    policy = resolve_effective_sla_policy(ws_setting.sla_config if ws_setting else None, ws_setting)
    total = len(tickets)
    open_count = sum(1 for t in tickets if (t.status or "").lower() == "open")
    wip_count = sum(1 for t in tickets if (t.status or "").lower() in ("wip", "in_progress"))
    passed_count = sum(1 for t in tickets if (t.status or "").lower() == "passed")
    on_hold_count = sum(1 for t in tickets if (t.status or "").lower() == "on_hold")
    resolved_count = sum(1 for t in tickets if (t.status or "").lower() == "resolved")
    closed_count = sum(1 for t in tickets if (t.status or "").lower() == "closed")
    sla_breached = sum(1 for t in tickets if is_active_sla_breach(t, now, pause_on_hold=policy.pause_on_hold))
    awaiting_reassignment = sum(
        1
        for t in tickets
        if (getattr(t, "ack_status", None) or "").lower() == "declined"
        and not t.assignee_id
        and (t.status or "").lower() not in ("resolved", "closed")
    )

    return TicketStats(
        total=total,
        open=open_count,
        wip=wip_count,
        passed=passed_count,
        on_hold=on_hold_count,
        resolved=resolved_count,
        closed=closed_count,
        sla_breached=sla_breached,
        awaiting_reassignment=awaiting_reassignment,
    )


def normalize_ticket_status(val: Optional[str]) -> Optional[str]:
    if not val or val.lower() == "all":
        return None
    normalized = val.lower().strip()
    if normalized in ("wip", "in_progress", "in-progress", "inprogress"):
        return "wip"
    if normalized in ("on_hold", "on-hold", "onhold"):
        return "on_hold"
    return normalized


def normalize_ticket_severity(val: Optional[str]) -> Optional[str]:
    if not val or val.lower() == "all":
        return None
    return val.lower().strip()


async def _verify_project_member(
    db: AsyncSession,
    project: Project,
    user_id: str,
) -> None:
    """Verify user_id is a member (or lead) of the ticket's project."""
    if project.lead_id == user_id:
        return
    pm_res = await db.execute(
        select(ProjectMember).where(
            ProjectMember.project_id == project.id,
            ProjectMember.user_id == user_id,
        )
    )
    if not pm_res.scalars().first():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Assignee must be a member of the selected project",
        )


async def _load_org_workspace_setting(
    db: AsyncSession, organization_id: Optional[str]
) -> Optional[WorkspaceSetting]:
    if not organization_id:
        return None
    cache = db.info.setdefault("_ws_setting_cache", {}) if hasattr(db, "info") else None
    if cache is not None and organization_id in cache:
        return cache[organization_id]
    res = await db.execute(
        select(WorkspaceSetting).where(WorkspaceSetting.organization_id == organization_id)
    )
    ws_setting = res.scalars().first()
    if cache is not None:
        cache[organization_id] = ws_setting
    return ws_setting


async def _load_org_sla_config(db: AsyncSession, organization_id: str) -> Optional[str]:
    ws_setting = await _load_org_workspace_setting(db, organization_id)
    return ws_setting.sla_config if ws_setting else None


def _serialize_ticket_read(
    ticket: Ticket,
    *,
    ws_setting: Optional[WorkspaceSetting] = None,
    now: Optional[datetime] = None,
    include_internal: bool = False,
) -> TicketRead:
    insp = sa_inspect(ticket)
    raw_histories = []
    if "assignment_histories" not in insp.unloaded:
        raw_histories = list(getattr(ticket, "assignment_histories", None) or [])

    ticket_read = TicketRead.model_validate(ticket)
    allowed_scopes = {
        "ticket_direct",
        "ticket_comment_public",
    }
    if include_internal:
        allowed_scopes.add("ticket_comment_internal")

    internal_comment_ids = {
        c.id for c in (ticket_read.comments or []) if getattr(c, "is_internal", False)
    }
    if not include_internal and ticket_read.comments:
        ticket_read.comments = [
            c for c in ticket_read.comments if not getattr(c, "is_internal", False)
        ]

    def _is_visible_attachment(att_obj: Any) -> bool:
        scope = getattr(att_obj, "attachment_scope", None)
        if scope and scope not in allowed_scopes:
            return False
        if not include_internal and getattr(att_obj, "comment_id", None) in internal_comment_ids:
            return False
        return True

    if ticket_read.comments:
        for comment_item in ticket_read.comments:
            if getattr(comment_item, "attachments", None):
                comment_item.attachments = [
                    a for a in comment_item.attachments if _is_visible_attachment(a)
                ]

    if ticket_read.attachments:
        ticket_read.attachments = [
            a for a in ticket_read.attachments if _is_visible_attachment(a)
        ]
    if not include_internal and ticket_read.activities:
        ticket_read.activities = [
            act for act in ticket_read.activities
            if (getattr(act, "action", "") or "").lower() != "internal_note_added"
        ]
    if raw_histories:
        hist_items: List[TicketAssignmentHistoryRead] = []
        for h in raw_histories:
            h_insp = sa_inspect(h)
            asg_user = getattr(h, "assignee", None) if "assignee" not in h_insp.unloaded else None
            by_user = getattr(h, "assigned_by", None) if "assigned_by" not in h_insp.unloaded else None
            hist_items.append(
                TicketAssignmentHistoryRead(
                    id=h.id,
                    ticket_id=h.ticket_id,
                    cycle_number=h.cycle_number,
                    assignment_kind=h.assignment_kind or "assign",
                    assignee_id=h.assignee_id,
                    assignee_name=(
                        (asg_user.display_name or asg_user.full_name or asg_user.email)
                        if asg_user
                        else None
                    ),
                    assigned_by_id=h.assigned_by_id,
                    assigned_by_name=(
                        (by_user.display_name or by_user.full_name or by_user.email)
                        if by_user
                        else None
                    ),
                    assignment_key=h.assignment_key,
                    assigned_at=h.assigned_at,
                    ack_target_minutes=h.ack_target_minutes,
                    ack_deadline=h.ack_deadline,
                    outcome=h.outcome or "pending",
                    responded_at=h.responded_at,
                    response_seconds=h.response_seconds,
                    was_overdue=bool(h.was_overdue),
                    decline_reason=h.decline_reason,
                    created_at=h.created_at,
                )
            )
        ticket_read.assignment_histories = hist_items

    norm_status = (ticket.status or "open").strip().lower()
    norm_ack = (getattr(ticket, "ack_status", None) or "accepted").strip().lower()
    ticket_read.awaiting_reassignment = bool(
        norm_ack == "declined"
        and not ticket.assignee_id
        and norm_status not in ("resolved", "closed")
    )
    ticket_read.assignment_key = (
        compute_ticket_assignment_key(ticket)
        if (ticket.assignee_id and norm_ack == "pending" and norm_status not in ("resolved", "closed"))
        else None
    )

    if ticket_read.handoffs and ticket_read.comments:
        for h in ticket_read.handoffs:
            if h.attachments:
                continue
            for c in ticket_read.comments:
                if c.author_id == h.from_user_id and c.content == h.message and c.attachments:
                    h.attachments = list(c.attachments)
                    break
    details = compute_ticket_sla_details(
        ticket,
        sla_config=None,
        workspace_setting=ws_setting,
        now=now,
    )
    ticket_read.sla_summary = SLATicketSummary.model_validate(details)
    return ticket_read


async def _build_ticket_read_with_sla(
    db: AsyncSession,
    ticket: Ticket,
    now: Optional[datetime] = None,
    current_user: Optional[User] = None,
    include_internal: Optional[bool] = None,
) -> TicketRead:
    ws_setting = getattr(ticket, "_cached_ws_setting", None)
    if ws_setting is None and getattr(ticket, "project", None) is not None:
        ws_setting = await _load_org_workspace_setting(db, ticket.project.organization_id)
        ticket._cached_ws_setting = ws_setting
    if include_internal is None:
        include_internal = (
            await can_user_access_internal_comments(db, current_user, ticket)
            if current_user is not None
            else False
        )
    return _serialize_ticket_read(
        ticket, ws_setting=ws_setting, now=now, include_internal=bool(include_internal)
    )


async def _enrich_and_notify_overdue_ack(
    db: AsyncSession,
    tickets: List[Ticket],
    organization_id: str,
) -> None:
    """
    Attach org SLA first-response limits to tickets and send ticket_ack_overdue
    plus deduplicated SLA warning/breach in-app notifications.
    """
    if not tickets:
        return

    now = datetime.now(timezone.utc)
    ws_setting = await _load_org_workspace_setting(db, organization_id)
    sla_config = ws_setting.sla_config if ws_setting else None
    default_minutes = getattr(settings, "TICKET_ACK_DEFAULT_MINUTES", None)
    ws_events = []
    ack_overdue_email_jobs = []
    org_notif_cfg = parse_org_notification_config(ws_setting.notification_config if ws_setting else None)

    for t in tickets:
        proj_sla_t = None
        if getattr(t, "project", None) is not None and "sla_policy" not in sa_inspect(t.project).unloaded:
            proj_sla_t = getattr(t.project, "sla_policy", None)
        eff_pol_t = resolve_effective_sla_policy_for_ticket(
            t, workspace_setting=ws_setting, project_sla_policy=proj_sla_t
        )
        limit_minutes = get_acknowledgment_target_minutes(
            t.severity,
            sla_config=eff_pol_t,
            default_minutes=default_minutes,
        )
        t._ack_limit_minutes = limit_minutes
        ack_info = compute_ticket_ack_info(t, limit_minutes=limit_minutes, now=now)

        if (
            ack_info.is_overdue
            and t.ack_overdue_notified_at is None
            and (t.ack_status or "").lower() == "pending"
        ):
            claim_res = await db.execute(
                update(Ticket)
                .where(Ticket.id == t.id, Ticket.ack_overdue_notified_at.is_(None))
                .values(ack_overdue_notified_at=now)
            )
            if claim_res.rowcount == 1:
                t.ack_overdue_notified_at = now
                proj_lead_id = t.project.lead_id if t.project else None
                recipients = [t.assigned_by, proj_lead_id]
                if t.project and is_restricted_project(t.project):
                    authorized_ids = await get_restricted_project_authorized_user_ids(db, t.project)
                    recipients = [uid for uid in recipients if uid and uid in authorized_ids]
                assignee_name = (
                    (t.assignee.display_name or t.assignee.full_name or t.assignee.email)
                    if getattr(t, "assignee", None)
                    else "the assignee"
                )
                overdue_body = (
                    f"{t.ticket_number} awaiting acknowledgment from {assignee_name} "
                    f"exceeded the {limit_minutes}m target."
                )
                ws_events.extend(
                    create_in_app_notifications(
                        db,
                        organization_id=organization_id,
                        recipient_ids=recipients,
                        notif_type="ticket_ack_overdue",
                        title="Ticket Acknowledgment Overdue",
                        body=overdue_body,
                        actor_id=None,
                        target_id=t.id,
                        target_type="ticket",
                        target_route=f"/workspace/tickets/{t.id}",
                        exclude_actor=False,
                    )
                )
                email_recs = await resolve_authorized_email_recipients(
                    db,
                    organization_id=organization_id,
                    recipient_ids=recipients,
                    event_key="ticket_ack_overdue",
                    notif_type="ticket_ack_overdue",
                    project=t.project,
                    org_notif_config=org_notif_cfg,
                )
                if email_recs:
                    ack_overdue_email_jobs.append(
                        (
                            email_recs,
                            t.id,
                            t.ticket_number,
                            t.title,
                            t.project.name if t.project else "Workspace",
                            overdue_body,
                            t.severity,
                        )
                    )

    if ws_events:
        await db.commit()
        await broadcast_notification_events(ws_events)
        for email_recs, tid, tnum, ttitle, pname, obody, tsev in ack_overdue_email_jobs:
            await dispatch_generic_notification_emails(
                email_recs,
                subject=f"[Acknowledgment Overdue] {tnum}: {ttitle}",
                heading="Ticket Acknowledgment Overdue",
                summary_text=obody,
                target_route=f"/workspace/tickets/{tid}",
                action_label="Review Ticket",
                details=[("Ticket", f"{tnum} — {ttitle}"), ("Project", pname), ("Severity", (tsev or "").upper())],
                badge_text="Ack Overdue",
                badge_tone="warning",
                event_tag="ticket_ack_overdue",
            )


async def get_filtered_tickets_query(
    db: AsyncSession,
    organization_id: str,
    project_id: Optional[str] = None,
    task_id: Optional[str] = None,
    severity: Optional[str] = None,
    status: Optional[str] = None,
    assignee_id: Optional[str] = None,
    ack: Optional[str] = None,
    search: Optional[str] = None,
    sla: Optional[str] = None,
    sla_status: Optional[str] = None,
    current_user: Optional[User] = None,
) -> List[Ticket]:
    """
    Unified filtering logic for List, Board, and Priority ticket endpoints.
    Strictly scoped to the user's organization and accessible projects.
    Eagerly loads all nested relationships required by TicketRead.
    """
    org_clauses = (
        accessible_project_filter(current_user, organization_id=organization_id, allow_org_admin=False)
        if current_user is not None
        else [Project.organization_id == organization_id]
    )
    query = (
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
        .where(*org_clauses)
    )

    if project_id and project_id.lower() != "all":
        query = query.where(Ticket.project_id == project_id)

    if task_id and task_id.lower() != "all":
        query = query.where(Ticket.task_id == task_id)

    norm_sev = normalize_ticket_severity(severity)
    if norm_sev:
        query = query.where(Ticket.severity == norm_sev)

    norm_status = normalize_ticket_status(status)
    if norm_status == "active":
        query = query.where(~func.lower(Ticket.status).in_(["resolved", "closed"]))
    elif norm_status in ("wip", "in_progress"):
        query = query.where(Ticket.status.in_(["wip", "in_progress", "inprogress", "in-progress"]))
    elif norm_status in ("on_hold",):
        query = query.where(Ticket.status.in_(["on_hold", "onhold", "on-hold"]))
    elif norm_status:
        query = query.where(func.lower(Ticket.status) == norm_status)

    if assignee_id and assignee_id.lower() != "all":
        query = query.where(Ticket.assignee_id == assignee_id)

    if ack and ack.strip().lower() != "all":
        norm_ack = ack.strip().lower()
        if norm_ack == "awaiting_reassignment":
            query = query.where(
                func.lower(Ticket.ack_status) == "declined",
                Ticket.assignee_id.is_(None),
                ~func.lower(Ticket.status).in_(["resolved", "closed"]),
            )
        else:
            query = query.where(func.lower(Ticket.ack_status) == norm_ack)
            if norm_ack == "pending":
                query = query.where(
                    Ticket.assignee_id.isnot(None),
                    ~func.lower(Ticket.status).in_(["resolved", "closed"]),
                )
            elif norm_ack == "declined":
                query = query.where(
                    ~func.lower(Ticket.status).in_(["resolved", "closed"]),
                )

    if search and search.strip():
        s = f"%{search.strip()}%"
        query = query.where(Ticket.title.ilike(s) | Ticket.ticket_number.ilike(s))

    query = query.order_by(desc(Ticket.created_at))
    res = await db.execute(query)
    tickets = res.unique().scalars().all()

    await _enrich_and_notify_overdue_ack(db, tickets, organization_id)

    effective_sla = (sla or sla_status or "").lower()
    if effective_sla == "breached":
        now = datetime.now(timezone.utc)
        ws_setting = await _load_org_workspace_setting(db, organization_id)
        policy = resolve_effective_sla_policy(ws_setting.sla_config if ws_setting else None, ws_setting)
        tickets = [t for t in tickets if is_active_sla_breach(t, now, pause_on_hold=policy.pause_on_hold)]

    return tickets


@router.get("/board")
async def get_ticket_board(
    project_id: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None),
    assignee_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    sla: Optional[str] = Query(None),
    sla_status: Optional[str] = Query(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Screen 62: Tickets grouped by status columns for the Kanban board."""
    tickets = await get_filtered_tickets_query(
        db=db,
        organization_id=current_user.organization_id,
        project_id=project_id,
        severity=severity,
        status=status or status_filter,
        assignee_id=assignee_id,
        search=search,
        sla=sla,
        sla_status=sla_status,
        current_user=current_user,
    )

    has_resolved = any((t.status or "").lower() == "resolved" for t in tickets)
    board: Dict[str, List] = {
        "open": [],
        "wip": [],
        "passed": [],
        "on_hold": [],
    }
    if has_resolved:
        board["resolved"] = []
    board["closed"] = []

    ws_setting = await _load_org_workspace_setting(db, current_user.organization_id)
    now = datetime.now(timezone.utc)
    for t in tickets:
        t_read = _serialize_ticket_read(t, ws_setting=ws_setting, now=now)
        status_key = (t.status or "").lower()
        if status_key in ("in_progress", "wip"):
            board["wip"].append(t_read)
        elif status_key in board:
            board[status_key].append(t_read)
        else:
            board["open"].append(t_read)

    return board


@router.get("/priority")
async def get_ticket_priority(
    project_id: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None),
    assignee_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    sla: Optional[str] = Query(None),
    sla_status: Optional[str] = Query(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Screen 63: Tickets grouped by priority swimlanes/sections."""
    tickets = await get_filtered_tickets_query(
        db=db,
        organization_id=current_user.organization_id,
        project_id=project_id,
        severity=severity,
        status=status or status_filter,
        assignee_id=assignee_id,
        search=search,
        sla=sla,
        sla_status=sla_status,
        current_user=current_user,
    )

    priority_groups: Dict[str, List] = {
        "blocker": [],
        "critical": [],
        "major": [],
        "minor": [],
    }

    ws_setting = await _load_org_workspace_setting(db, current_user.organization_id)
    now = datetime.now(timezone.utc)
    for t in tickets:
        t_read = _serialize_ticket_read(t, ws_setting=ws_setting, now=now)
        p_key = (t.severity or "").lower()
        if p_key in priority_groups:
            priority_groups[p_key].append(t_read)
        else:
            priority_groups["major"].append(t_read)

    return priority_groups


@router.get("", response_model=List[TicketRead])
@router.get("/", response_model=List[TicketRead])
async def list_tickets(
    project_id: Optional[str] = Query(None, description="Filter by project ID"),
    task_id: Optional[str] = Query(None, description="Filter by task ID"),
    severity: Optional[str] = Query(None, description="Filter by severity (blocker, critical, major, minor)"),
    status: Optional[str] = Query(None, description="Filter by status (open, wip, on_hold, resolved, closed)"),
    assignee: Optional[str] = Query(None, description="Filter by assignee ('me' or user ID)"),
    assignee_id: Optional[str] = Query(None, description="Filter by assignee ID"),
    ack: Optional[str] = Query(None, description="Filter by acknowledgment status (pending, accepted, declined)"),
    search: Optional[str] = Query(None, description="Search in title or ticket number"),
    sla: Optional[str] = Query(None, description="Filter by SLA status: breached"),
    sla_status: Optional[str] = Query(None, description="Alias for sla filter: breached"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Screen 61: List tickets for dashboard table with filtering."""
    resolved_assignee_id: Optional[str] = None
    assignee_param = (assignee or "").strip()
    assignee_id_param = (assignee_id or "").strip()

    if assignee_param.lower() == "me" or assignee_id_param.lower() == "me":
        # Never accept a client-supplied user ID to override 'me'
        if (
            assignee_id_param
            and assignee_id_param.lower() not in ("all", "me")
            and assignee_id_param != current_user.id
        ):
            raise HTTPException(
                status_code=403,
                detail="Cannot override 'me' assignee filter with another user ID",
            )
        if (
            assignee_param
            and assignee_param.lower() not in ("all", "me")
            and assignee_param != current_user.id
        ):
            raise HTTPException(
                status_code=403,
                detail="Cannot override 'me' assignee filter with another user ID",
            )
        resolved_assignee_id = current_user.id
    else:
        explicit_assignee = assignee_param or assignee_id_param
        if explicit_assignee and explicit_assignee.lower() != "all":
            if explicit_assignee != current_user.id:
                u_res = await db.execute(
                    select(User)
                    .outerjoin(Membership, Membership.user_id == User.id)
                    .where(
                        User.id == explicit_assignee,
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
                        status_code=403,
                        detail="Assignee filter user does not belong to your organization",
                    )
            resolved_assignee_id = explicit_assignee

    tickets = await get_filtered_tickets_query(
        db=db,
        organization_id=current_user.organization_id,
        project_id=project_id,
        task_id=task_id,
        severity=severity,
        status=status,
        assignee_id=resolved_assignee_id,
        ack=ack,
        search=search,
        sla=sla,
        sla_status=sla_status,
        current_user=current_user,
    )
    ws_setting = await _load_org_workspace_setting(db, current_user.organization_id)
    now = datetime.now(timezone.utc)
    return [_serialize_ticket_read(t, ws_setting=ws_setting, now=now) for t in tickets]


async def _resolve_sla_resolution_minutes(
    db: AsyncSession,
    organization_id: str,
    severity: str,
) -> int:
    """Resolve SLA resolution target minutes from org settings or default SLA policies."""
    sev = (severity or "major").lower()
    res = await db.execute(
        select(WorkspaceSetting).where(WorkspaceSetting.organization_id == organization_id)
    )
    setting = res.scalars().first()
    if setting and setting.sla_config:
        try:
            cfg = json.loads(setting.sla_config)
        except Exception:
            cfg = {}
        if isinstance(cfg, dict) and cfg.get("configured"):
            target = (cfg.get("targets") or {}).get(sev)
            if isinstance(target, dict) and target.get("resolution_value") is not None:
                try:
                    val = int(target.get("resolution_value", 0))
                    unit = str(target.get("resolution_unit", "minutes")).lower()
                    if val > 0:
                        if unit == "hours":
                            return val * 60
                        if unit == "days":
                            return val * 1440
                        return val
                except (TypeError, ValueError):
                    pass

    policy_id_by_sev = {
        "blocker": "sla_p0",
        "critical": "sla_p1",
        "major": "sla_p2",
        "minor": "sla_p3",
    }
    target_policy_id = policy_id_by_sev.get(sev, "sla_p2")
    for policy in DEFAULT_POLICIES:
        if policy.get("id") == target_policy_id:
            return int(policy.get("resolution_time_minutes", 480))
    return 480


@router.post("", response_model=TicketRead, status_code=status.HTTP_201_CREATED)
@router.post("/", response_model=TicketRead, status_code=status.HTTP_201_CREATED)
async def create_ticket(
    ticket_in: TicketCreate,
    background_tasks: BackgroundTasks,
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Screen 64: Create a new ticket with concurrency-safe ticket number generation:
    - Verifies project belongs to authenticated user's organization.
    - Protects against simultaneous generation races using database row locking where supported.
    - Supports X-Idempotency-Key deduplication for concurrent submits and post-timeout retries.
    - Dispatches transactional emails post-commit without holding DB sessions open or blocking HTTP 201.
    """
    clean_idem_key = (x_idempotency_key or "").strip()[:128] or None
    idem_cache_key: Optional[Tuple[str, str, str]] = None
    owns_idem_future = False
    idem_future: Optional[asyncio.Future] = None
    if clean_idem_key:
        idem_scope_org = current_user.organization_id or "__no_org__"
        idem_cache_key = (idem_scope_org, current_user.id, clean_idem_key)
        now_mono = time.monotonic()
        _prune_create_ticket_idempotency_cache(now_mono)
        cached_entry = _create_ticket_idempotency_cache.get(idem_cache_key)
        if cached_entry is not None and cached_entry[0] > now_mono:
            return cached_entry[1]
        existing_future = _create_ticket_idempotency_inflight.get(idem_cache_key)
        if existing_future is not None:
            return await asyncio.shield(existing_future)
        idem_future = asyncio.get_running_loop().create_future()
        _create_ticket_idempotency_inflight[idem_cache_key] = idem_future
        owns_idem_future = True

    try:
        out_read = await _create_ticket_impl(
            ticket_in=ticket_in,
            background_tasks=background_tasks,
            current_user=current_user,
            db=db,
        )
        if idem_cache_key is not None:
            now_mono = time.monotonic()
            _prune_create_ticket_idempotency_cache(now_mono)
            _create_ticket_idempotency_cache[idem_cache_key] = (
                now_mono + _CREATE_TICKET_IDEMPOTENCY_TTL_SECONDS,
                out_read,
            )
        if owns_idem_future and idem_future is not None and not idem_future.done():
            idem_future.set_result(out_read)
        return out_read
    except BaseException as exc:
        if owns_idem_future and idem_future is not None and not idem_future.done():
            idem_future.set_exception(exc)
            # Mark exception retrieved to avoid unhandled Future warnings when no waiter attached
            idem_future.exception()
        raise
    finally:
        if owns_idem_future and idem_cache_key is not None:
            if _create_ticket_idempotency_inflight.get(idem_cache_key) is idem_future:
                _create_ticket_idempotency_inflight.pop(idem_cache_key, None)


async def _create_ticket_impl(
    *,
    ticket_in: TicketCreate,
    background_tasks: BackgroundTasks,
    current_user: User,
    db: AsyncSession,
) -> TicketRead:
    target_project_id = ticket_in.project_id
    task = None

    task_project = None
    if ticket_in.task_id:
        t_res = await db.execute(
            select(Task)
            .options(selectinload(Task.assignee))
            .where(Task.id == ticket_in.task_id)
        )
        task = t_res.scalars().first()
        if not task:
            raise HTTPException(status_code=422, detail="Task not found")
        if task.organization_id != current_user.organization_id:
            raise HTTPException(status_code=422, detail="Task belongs to another organization")
        if task.project_id:
            task_project = await get_accessible_project_or_404(
                db,
                task.project_id,
                current_user,
            )

        if ticket_in.project_id:
            if task.project_id != ticket_in.project_id:
                raise HTTPException(status_code=422, detail="Task belongs to a different project than the ticket")
            target_project_id = ticket_in.project_id
        else:
            # Set the ticket's project from the task if none is given
            target_project_id = task.project_id
            if not target_project_id:
                raise HTTPException(status_code=422, detail="Task is not associated with a project; project_id is required")
    else:
        if not target_project_id:
            raise HTTPException(status_code=422, detail="project_id is required")

    project = (
        task_project
        if task_project is not None and task_project.id == target_project_id
        else await get_accessible_project_or_404(
            db,
            target_project_id,
            current_user,
        )
    )
    await ensure_project_write_access(
        db,
        project,
        current_user,
        action_label="create tickets",
        verified_accessible=True,
    )

    # Validate assignee belongs to organization and is a member of the selected project
    assignee_user: Optional[User] = None
    if ticket_in.assignee_id:
        if ticket_in.assignee_id == current_user.id:
            assignee_user = current_user
        else:
            u_res = await db.execute(
                select(User)
                .outerjoin(Membership, Membership.user_id == User.id)
                .where(
                    User.id == ticket_in.assignee_id,
                    or_(
                        User.organization_id == current_user.organization_id,
                        and_(
                            Membership.organization_id == current_user.organization_id,
                            Membership.status == "active",
                        ),
                    ),
                )
            )
            assignee_user = u_res.scalars().first()
            if not assignee_user:
                raise HTTPException(status_code=400, detail="Assignee does not belong to your organization")

        await _verify_project_member(db, project, ticket_in.assignee_id)

    now = datetime.now(timezone.utc)
    if ticket_in.assignee_id:
        if ticket_in.assignee_id == current_user.id:
            initial_ack_status = "accepted"
            initial_assigned_at = now
            initial_assigned_by = current_user.id
            initial_ack_at = now
        else:
            initial_ack_status = "pending"
            initial_assigned_at = now
            initial_assigned_by = current_user.id
            initial_ack_at = None
    else:
        initial_ack_status = "accepted"
        initial_assigned_at = None
        initial_assigned_by = None
        initial_ack_at = None

    normalized_severity = (ticket_in.severity or "major").lower()
    user_role = normalize_org_role(get_user_org_role_sync(current_user, project.organization_id))
    ws_setting_create = await _load_org_workspace_setting(db, project.organization_id)
    proj_sla_res = await db.execute(
        select(ProjectSLAPolicy).where(ProjectSLAPolicy.project_id == project.id)
    )
    proj_sla_policy = proj_sla_res.scalars().first()
    eff_policy_create = resolve_effective_sla_policy(
        workspace_setting=ws_setting_create,
        project=project,
        project_sla_policy=proj_sla_policy,
    )

    resp_minutes = get_first_response_target_minutes(
        normalized_severity,
        sla_config=eff_policy_create,
        allow_default_fallback=False,
    )
    resolved_response_deadline = (
        add_working_minutes(now, resp_minutes, sla_config=eff_policy_create, workspace_setting=ws_setting_create)
        if resp_minutes
        else None
    )

    if ticket_in.deadline is not None:
        custom_deadline = _as_utc(ticket_in.deadline)
        if custom_deadline is None or custom_deadline <= now:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Custom completion period must be a valid future date and time.",
            )
        resolved_deadline = custom_deadline
    else:
        res_minutes = get_resolution_target_minutes(
            normalized_severity,
            sla_config=eff_policy_create,
            allow_default_fallback=False,
        )
        if res_minutes is None:
            res_minutes = await _resolve_sla_resolution_minutes(
                db=db,
                organization_id=project.organization_id,
                severity=normalized_severity,
            )
        resolved_deadline = add_working_minutes(
            now,
            res_minutes,
            sla_config=eff_policy_create,
            workspace_setting=ws_setting_create,
        )

    init_status = (ticket_in.status or "open").lower()
    init_resolved_at = now if init_status in ("resolved", "closed") else None
    init_paused_at = now if init_status == "on_hold" else None
    init_policy_snapshot = (
        build_sla_policy_snapshot(eff_policy_create) if eff_policy_create.configured else None
    )

    new_ticket = None
    MAX_RETRIES = 5

    for attempt in range(MAX_RETRIES):
        try:
            async with db.begin_nested():
                # Query highest existing ticket number globally to adhere to global unique constraint
                q = (
                    select(Ticket.ticket_number)
                    .order_by(desc(Ticket.created_at))
                    .limit(500)
                )
                try:
                    if db.bind and db.bind.dialect.name == "postgresql":
                        q = q.with_for_update(read=True)
                except Exception:
                    pass
                res_nums = await db.execute(q)
                all_nums = res_nums.scalars().all()
                max_num = 1000
                for n in all_nums:
                    if n and n.startswith("TKT-"):
                        try:
                            val = int(n.split("-")[1])
                            if val > max_num:
                                max_num = val
                        except (IndexError, ValueError):
                            pass
                candidate_num = max_num + 1 + attempt
                while True:
                    candidate_str = f"TKT-{candidate_num}"
                    existing = await db.execute(select(Ticket.id).where(Ticket.ticket_number == candidate_str))
                    if not existing.scalar():
                        tkt_num = candidate_str
                        break
                    candidate_num += 1

                new_ticket = Ticket(
                    ticket_number=tkt_num,
                    title=ticket_in.title.strip(),
                    description=ticket_in.description,
                    severity=normalized_severity,
                    status=(ticket_in.status or "open").lower(),
                    project_id=target_project_id,
                    task_id=task.id if task else None,
                    assignee_id=ticket_in.assignee_id,
                    reporter_id=current_user.id,
                    deadline=resolved_deadline,
                    response_deadline=resolved_response_deadline,
                    resolved_at=init_resolved_at,
                    paused_at=init_paused_at,
                    total_paused_seconds=0,
                    sla_cycle_version=1,
                    sla_policy_snapshot=init_policy_snapshot,
                    ack_status=initial_ack_status,
                    assigned_at=initial_assigned_at,
                    assigned_by=initial_assigned_by,
                    ack_at=initial_ack_at,
                    ack_overdue_notified_at=None,
                    first_response_at=ticket_in.first_response_at,
                    steps_to_reproduce=ticket_in.steps_to_reproduce,
                    diagnostic_trace=ticket_in.diagnostic_trace,
                    rca_trigger=ticket_in.rca_trigger,
                    rca_mitigation=ticket_in.rca_mitigation,
                    rca_action_items=ticket_in.rca_action_items,
                    created_at=now,
                    updated_at=now,
                )
                db.add(new_ticket)
                await db.flush()
                break
        except IntegrityError as exc:
            if is_unique_constraint_violation(
                exc,
                constraint_names=("tickets_ticket_number_key", "ix_tickets_ticket_number", "uq_tickets_ticket_number"),
                column_tokens=("tickets.ticket_number", "ticket_number"),
            ):
                if attempt == MAX_RETRIES - 1:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Could not generate unique ticket number due to high concurrency. Please retry."
                    )
                continue
            raise

    # Optional initial comment
    comm: Optional[TicketComment] = None
    if ticket_in.initial_comment and ticket_in.initial_comment.strip():
        comm = TicketComment(
            ticket_id=new_ticket.id,
            author_id=current_user.id,
            content=ticket_in.initial_comment.strip(),
            is_internal=True,
            created_at=now,
        )
        db.add(comm)

    # Initial assignment SLA cycle history
    created_ack_hist: List[TicketAssignmentHistory] = []
    if new_ticket.assignee_id:
        ack_min = get_acknowledgment_target_minutes(
            normalized_severity,
            sla_config=eff_policy_create,
            default_minutes=getattr(settings, "TICKET_ACK_DEFAULT_MINUTES", None),
        )
        ack_dl = (
            add_working_minutes(now, ack_min, sla_config=eff_policy_create, workspace_setting=ws_setting_create)
            if ack_min
            else None
        )
        h_row = TicketAssignmentHistory(
            id=str(uuid.uuid4()),
            ticket_id=new_ticket.id,
            organization_id=project.organization_id,
            cycle_number=1,
            assignment_kind="self_assign" if new_ticket.assignee_id == current_user.id else "assign",
            assignee_id=new_ticket.assignee_id,
            assigned_by_id=current_user.id,
            assignment_key=compute_ticket_assignment_key(new_ticket),
            assigned_at=now,
            ack_target_minutes=ack_min,
            ack_deadline=ack_dl,
            outcome=initial_ack_status,
            responded_at=now if initial_ack_status == "accepted" else None,
            response_seconds=0 if initial_ack_status == "accepted" else None,
            was_overdue=False,
            created_at=now,
        )
        db.add(h_row)
        set_committed_value(h_row, "assignee", assignee_user)
        set_committed_value(h_row, "assigned_by", current_user)
        created_ack_hist.append(h_row)

    # Initial activity record
    activity = TicketActivity(
        ticket_id=new_ticket.id,
        actor_id=current_user.id,
        action="ticket_created",
        old_value=None,
        new_value=f"Severity: {new_ticket.severity}, Status: {new_ticket.status}",
        created_at=now,
    )
    db.add(activity)

    t_act_ticket: Optional[TicketActivity] = None
    if task:
        t_act_ticket = TicketActivity(
            ticket_id=new_ticket.id,
            actor_id=current_user.id,
            action="task_linked",
            old_value=None,
            new_value=task.task_number,
            created_at=now,
        )
        db.add(t_act_ticket)

        t_act_task = TaskActivity(
            task_id=task.id,
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="ticket_linked",
            field_name="task_id",
            old_value=None,
            new_value=new_ticket.ticket_number,
            meta={"ticket_id": new_ticket.id, "ticket_number": new_ticket.ticket_number, "ticket_title": new_ticket.title},
            created_at=now,
        )
        db.add(t_act_task)

    assign_ws_events = []
    assign_email_recipients: List[EmailRecipient] = []
    p0_email_recipients: List[EmailRecipient] = []
    actor_name = current_user.display_name or current_user.full_name or current_user.email
    org_notif_cfg = parse_org_notification_config(ws_setting_create.notification_config if ws_setting_create else None)

    if ticket_in.assignee_id and ticket_in.assignee_id != current_user.id:
        assign_ws_events = create_in_app_notifications(
            db,
            organization_id=project.organization_id,
            recipient_ids=[ticket_in.assignee_id],
            notif_type="ticket_assigned",
            title="New Ticket Assigned to You",
            body=f"{actor_name} assigned ticket {new_ticket.ticket_number} ({new_ticket.title}) to you",
            actor_id=current_user.id,
            target_id=new_ticket.id,
            target_type="ticket",
            target_route=f"/workspace/tickets/{new_ticket.id}",
        )
        assign_email_recipients = await resolve_authorized_email_recipients(
            db,
            organization_id=project.organization_id,
            recipient_ids=[ticket_in.assignee_id],
            event_key="ticket_assigned",
            notif_type="ticket_assigned",
            project=project,
            exclude_user_id=current_user.id,
            org_notif_config=org_notif_cfg,
        )

    if (new_ticket.severity or "").lower() == "blocker":
        p0_candidate_ids = [project.lead_id]
        lead_mems = await db.execute(
            select(Membership.user_id).where(
                Membership.organization_id == project.organization_id,
                Membership.status == "active",
                Membership.role.in_(["owner", "admin"]),
            )
        )
        p0_candidate_ids.extend(lead_mems.scalars().all())
        already_emailed = {r.user_id for r in assign_email_recipients}
        p0_candidate_ids = [uid for uid in p0_candidate_ids if uid and uid not in already_emailed]
        if p0_candidate_ids:
            p0_email_recipients = await resolve_authorized_email_recipients(
                db,
                organization_id=project.organization_id,
                recipient_ids=p0_candidate_ids,
                event_key="p0_created",
                notif_type="p0_created",
                project=project,
                exclude_user_id=current_user.id,
                org_notif_config=org_notif_cfg,
            )

    await db.commit()

    # Construct in-memory response graph cleanly without triggering 12+ post-commit selectinload queries
    set_committed_value(project, "sla_policy", proj_sla_policy)
    if task is not None:
        set_committed_value(task, "project", project)
    set_committed_value(activity, "actor", current_user)
    created_activities: List[TicketActivity] = [activity]
    if t_act_ticket is not None:
        set_committed_value(t_act_ticket, "actor", current_user)
        created_activities.append(t_act_ticket)
    created_comments: List[TicketComment] = []
    if comm is not None:
        set_committed_value(comm, "author", current_user)
        set_committed_value(comm, "attachments", [])
        created_comments.append(comm)

    set_committed_value(new_ticket, "assignee", assignee_user)
    set_committed_value(new_ticket, "reporter", current_user)
    set_committed_value(new_ticket, "assigner", current_user if ticket_in.assignee_id else None)
    set_committed_value(new_ticket, "declined_by", None)
    set_committed_value(new_ticket, "project", project)
    set_committed_value(new_ticket, "task", task)
    set_committed_value(new_ticket, "comments", created_comments)
    set_committed_value(new_ticket, "attachments", [])
    set_committed_value(new_ticket, "activities", created_activities)
    set_committed_value(new_ticket, "handoffs", [])
    set_committed_value(new_ticket, "assignment_histories", created_ack_hist)

    if assign_ws_events:
        await broadcast_notification_events(assign_ws_events)
    if assign_email_recipients or p0_email_recipients:
        background_tasks.add_task(
            _deliver_ticket_creation_emails,
            ticket_id=new_ticket.id,
            ticket_number=new_ticket.ticket_number,
            title=new_ticket.title,
            severity=new_ticket.severity,
            project_name=project.name,
            actor_name=actor_name,
            ack_required=(new_ticket.ack_status or "").lower() == "pending",
            due_label=new_ticket.deadline.isoformat() if new_ticket.deadline else None,
            assign_email_recipients=assign_email_recipients,
            p0_email_recipients=p0_email_recipients,
        )
    if (
        new_ticket.assignee_id
        and new_ticket.assignee_id != current_user.id
        and (new_ticket.ack_status or "").lower() == "pending"
        and (new_ticket.status or "").lower() not in ("resolved", "closed")
    ):
        await _broadcast_mandatory_ack_sync(
            project.organization_id,
            [new_ticket.assignee_id],
            action="assigned",
            ticket_id=new_ticket.id,
            project_id=new_ticket.project_id,
        )

    out_obj = new_ticket
    ws_setting_out = ws_setting_create
    out_obj._ack_limit_minutes = get_acknowledgment_target_minutes(
        out_obj.severity,
        sla_config=eff_policy_create,
        default_minutes=getattr(settings, "TICKET_ACK_DEFAULT_MINUTES", None),
    )

    can_internal_create = await can_user_access_internal_comments(db, current_user, out_obj)
    out_read = _serialize_ticket_read(
        out_obj, ws_setting=ws_setting_out, now=now, include_internal=can_internal_create
    )

    # Broadcast real-time event to workspace
    workspace_id = project.organization_id if project and project.organization_id else None
    if workspace_id:
        await broadcast_project_ws(
            db,
            out_obj.project or project,
            workspace_id,
            event_type="ticket_created",
            data={"ticket": out_read.model_dump(mode="json")},
        )
    else:
        logger.warning(
            f"Skipping ticket_created broadcast for ticket {new_ticket.id}: missing project.organization_id"
        )

    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



async def _broadcast_mandatory_ack_sync(
    workspace_id: Optional[str],
    user_ids: List[Optional[str]],
    *,
    action: str,
    ticket_id: Optional[str] = None,
    project_id: Optional[str] = None,
) -> None:
    """
    Emit a targeted per-user WebSocket sync signal after DB commit so affected users'
    connected tabs immediately revalidate their mandatory pending acknowledgment queue.
    """
    if not workspace_id:
        return
    clean_ids = {uid for uid in user_ids if uid}
    if not clean_ids:
        return
    try:
        await ws_manager.broadcast_to_users(
            workspace_id,
            clean_ids,
            "mandatory_ack_sync",
            {
                "action": action,
                "ticket_id": ticket_id,
                "project_id": project_id,
                "organization_id": workspace_id,
            },
        )
    except Exception as exc:
        logger.warning(f"Failed mandatory_ack_sync broadcast for workspace {workspace_id}: {exc}")


def _build_pending_ack_item(
    ticket: Ticket,
    *,
    ws_setting: Optional[WorkspaceSetting],
    now: datetime,
) -> PendingTicketAckItem:
    """Serialize an active pending ticket assignment into a PendingTicketAckItem."""
    proj_sla_pa = None
    if getattr(ticket, "project", None) is not None and "sla_policy" not in sa_inspect(ticket.project).unloaded:
        proj_sla_pa = getattr(ticket.project, "sla_policy", None)
    eff_pol_pa = resolve_effective_sla_policy_for_ticket(
        ticket, workspace_setting=ws_setting, project_sla_policy=proj_sla_pa
    )
    limit_minutes = get_acknowledgment_target_minutes(
        ticket.severity,
        sla_config=eff_pol_pa,
        default_minutes=getattr(settings, "TICKET_ACK_DEFAULT_MINUTES", None),
    )
    ack_info = compute_ticket_ack_info(ticket, limit_minutes=limit_minutes, now=now)
    assignment_key = compute_ticket_assignment_key(ticket)

    # Match latest handoff context only if it corresponds to the current assignment
    assignment_kind = "assign"
    assignment_context = None
    handoffs = sorted(
        list(getattr(ticket, "handoffs", None) or []),
        key=lambda h: _as_utc(getattr(h, "created_at", None)) or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    latest_handoff = handoffs[0] if handoffs else None
    if (
        latest_handoff is not None
        and latest_handoff.to_user_id == ticket.assignee_id
        and (latest_handoff.kind or "").lower() in ("pass", "reassign")
    ):
        assigned_utc = _as_utc(ticket.assigned_at)
        handoff_utc = _as_utc(latest_handoff.created_at)
        is_same_assignment_event = (
            assigned_utc is None
            or handoff_utc is None
            or abs((assigned_utc - handoff_utc).total_seconds()) <= 60
        )
        if is_same_assignment_event:
            assignment_kind = (latest_handoff.kind or "reassign").lower()
            assignment_context = latest_handoff.message

    assigner_user = getattr(ticket, "assigner", None)
    if assigner_user is None and latest_handoff is not None and assignment_kind in ("pass", "reassign"):
        assigner_user = getattr(latest_handoff, "from_user", None)

    assigned_by_name = None
    assigned_by_email = None
    if assigner_user is not None:
        assigned_by_name = assigner_user.display_name or assigner_user.full_name or assigner_user.email
        assigned_by_email = assigner_user.email

    project_obj = getattr(ticket, "project", None)
    return PendingTicketAckItem(
        id=ticket.id,
        assignment_key=assignment_key,
        ticket_id=ticket.id,
        ticket_number=ticket.ticket_number,
        title=ticket.title,
        description=ticket.description,
        severity=(ticket.severity or "major").lower(),
        status=(ticket.status or "open").lower(),
        ack_status=(ticket.ack_status or "pending").lower(),
        version=ticket.version or 0,
        organization_id=project_obj.organization_id if project_obj else "",
        project_id=ticket.project_id,
        project_name=project_obj.name if project_obj else "Project",
        project_key=project_obj.key if project_obj else None,
        assigned_by=ticket.assigned_by,
        assigned_by_name=assigned_by_name,
        assigned_by_email=assigned_by_email,
        assigned_at=ticket.assigned_at,
        deadline=ticket.deadline,
        response_deadline=ticket.response_deadline,
        ack_limit_minutes=ack_info.limit_minutes,
        is_overdue=ack_info.is_overdue,
        awaiting_seconds=ack_info.awaiting_seconds,
        assignment_kind=assignment_kind,
        assignment_context=assignment_context,
        created_at=ticket.created_at,
        updated_at=ticket.updated_at,
    )


@router.get("/pending-acknowledgments", response_model=PendingTicketAckListResponse)
async def get_pending_ticket_acknowledgments(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieve the authenticated user's active, accessible ticket assignments
    requiring mandatory acknowledgment within the current active organization.
    """
    now = datetime.now(timezone.utc)
    org_id = current_user.organization_id
    if not org_id:
        return PendingTicketAckListResponse(items=[], total=0, organization_id=None, server_time=now)

    org_clauses = accessible_project_filter(
        current_user,
        organization_id=org_id,
        allow_org_admin=False,
    )
    query = (
        select(Ticket)
        .options(
            selectinload(Ticket.project).selectinload(Project.sla_policy),
            selectinload(Ticket.assigner),
            selectinload(Ticket.handoffs).selectinload(TicketHandoff.from_user),
        )
        .join(Ticket.project)
        .where(
            *org_clauses,
            Ticket.assignee_id == current_user.id,
            func.lower(Ticket.ack_status) == "pending",
            ~func.lower(Ticket.status).in_(["resolved", "closed"]),
        )
        .order_by(
            Ticket.assigned_at.asc().nullslast(),
            Ticket.created_at.asc(),
            Ticket.id.asc(),
        )
    )

    res = await db.execute(query)
    candidate_tickets = res.scalars().all()
    if not candidate_tickets:
        return PendingTicketAckListResponse(items=[], total=0, organization_id=org_id, server_time=now)

    ws_setting = await _load_org_workspace_setting(db, org_id)
    pm_roles_map = await get_user_project_roles_map(
        db,
        [t.project.id for t in candidate_tickets if t.project],
        current_user,
    )
    items: List[PendingTicketAckItem] = []
    for ticket in candidate_tickets:
        if not ticket.project:
            continue
        if is_effective_project_viewer_from_role(
            ticket.project,
            current_user,
            pm_roles_map.get(ticket.project.id),
        ):
            continue
        items.append(_build_pending_ack_item(ticket, ws_setting=ws_setting, now=now))

    return PendingTicketAckListResponse(
        items=items,
        total=len(items),
        organization_id=org_id,
        server_time=now,
    )


# =========================================================================
# DYNAMIC ROUTE /{ticket_id} AND SUB-ROUTES
# =========================================================================

@router.get("/{ticket_id}", response_model=TicketRead)
async def get_ticket_details(
    ticket_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Screen 65: Get full ticket details with comments, attachments, activity."""
    res = await db.execute(
        select(Ticket).options(
            joinedload(Ticket.assignee),
            joinedload(Ticket.reporter),
            joinedload(Ticket.assigner),
            joinedload(Ticket.declined_by),
            joinedload(Ticket.project).joinedload(Project.sla_policy),
            joinedload(Ticket.task).joinedload(Task.assignee),
            joinedload(Ticket.task).joinedload(Task.project),
            selectinload(Ticket.comments).joinedload(TicketComment.author),
            selectinload(Ticket.comments).selectinload(TicketComment.attachments).joinedload(TicketAttachment.uploader),
            selectinload(Ticket.attachments).joinedload(TicketAttachment.uploader),
            selectinload(Ticket.activities).joinedload(TicketActivity.actor),
            selectinload(Ticket.handoffs).joinedload(TicketHandoff.from_user),
            selectinload(Ticket.handoffs).joinedload(TicketHandoff.to_user),
            selectinload(Ticket.assignment_histories).joinedload(TicketAssignmentHistory.assignee),
            selectinload(Ticket.assignment_histories).joinedload(TicketAssignmentHistory.assigned_by),
        ).where(or_(Ticket.id == ticket_id, Ticket.ticket_number == ticket_id))
    )
    ticket = res.unique().scalars().first()
    if not ticket or not await is_project_accessible(db, ticket.project, current_user, allow_org_admin=False):
        raise HTTPException(status_code=404, detail="Ticket not found")
    await _enrich_and_notify_overdue_ack(db, [ticket], current_user.organization_id)

    rca_res = await db.execute(
        select(RCARecord)
        .options(
            joinedload(RCARecord.author),
            joinedload(RCARecord.approved_by),
            joinedload(RCARecord.reviewed_by),
        )
        .where(
            RCARecord.ticket_id == ticket.id,
            RCARecord.organization_id == current_user.organization_id,
        )
    )
    rca_rec = rca_res.unique().scalars().first()
    ws_setting_detail = await _load_org_workspace_setting(db, current_user.organization_id)
    can_internal_detail = await can_user_access_internal_comments(db, current_user, ticket)
    ticket_read = _serialize_ticket_read(
        ticket, ws_setting=ws_setting_detail, include_internal=can_internal_detail
    )
    if rca_rec:
        five_whys: List[str] = []
        try:
            parsed_whys = json.loads(rca_rec.five_whys or "[]")
            if isinstance(parsed_whys, list):
                five_whys = [str(item) for item in parsed_whys if item]
        except Exception:
            five_whys = []

        preventative: List[str] = []
        try:
            parsed_prev = json.loads(rca_rec.preventative_actions or "[]")
            if isinstance(parsed_prev, list):
                preventative = [str(item) for item in parsed_prev if item]
        except Exception:
            preventative = []
        ticket_read.rca_record = TicketRCASummary(
            id=rca_rec.id,
            title=rca_rec.title,
            severity=rca_rec.severity,
            status=rca_rec.status,
            incident_date=rca_rec.incident_date,
            five_whys=five_whys,
            root_cause=rca_rec.root_cause,
            immediate_mitigation=rca_rec.immediate_mitigation,
            preventative_actions=preventative,
            impact_summary=rca_rec.impact_summary,
            timeline=rca_rec.timeline,
            current_version=rca_rec.current_version or 0,
            author_id=rca_rec.author_id,
            author_name=(
                (rca_rec.author.display_name or rca_rec.author.full_name or rca_rec.author.email)
                if rca_rec.author
                else None
            ),
            submitted_at=rca_rec.submitted_at,
            reviewed_by_id=rca_rec.reviewed_by_id,
            reviewed_by_name=(
                (rca_rec.reviewed_by.display_name or rca_rec.reviewed_by.full_name or rca_rec.reviewed_by.email)
                if rca_rec.reviewed_by
                else None
            ),
            reviewed_at=rca_rec.reviewed_at,
            review_feedback=rca_rec.review_feedback,
            approved_by_id=rca_rec.approved_by_id,
            approved_by_name=(
                (rca_rec.approved_by.display_name or rca_rec.approved_by.full_name or rca_rec.approved_by.email)
                if rca_rec.approved_by
                else None
            ),
            approved_at=rca_rec.approved_at,
            created_at=rca_rec.created_at,
            updated_at=rca_rec.updated_at,
        )
    gov_ctx = await _resolve_ticket_governance_context(db, current_user, ticket)
    ticket_read.can_verify_close = bool(
        gov_ctx["in_org"]
        and (gov_ctx["is_owner"] or (not gov_ctx["is_restricted_denied"] and gov_ctx["has_manager_or_lead_role"]))
    )
    is_declined_ticket = (getattr(ticket, "ack_status", None) or "").strip().lower() == "declined"
    ticket_read.can_manage_ticket = bool(
        gov_ctx["in_org"]
        and (
            gov_ctx["is_owner"]
            or (
                not gov_ctx["is_restricted_denied"]
                and gov_ctx["has_manager_or_lead_role"]
                and (gov_ctx["is_creator"] or is_declined_ticket)
            )
        )
    )
    return ticket_read


@router.patch("/{ticket_id}", response_model=TicketRead)
async def update_ticket(
    ticket_id: str,
    ticket_in: TicketUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Update ticket fields with activity tracking and workspace broadcast."""
    res = await db.execute(
        select(Ticket).options(selectinload(Ticket.project)).where(or_(Ticket.id == ticket_id, Ticket.ticket_number == ticket_id))
    )
    ticket = res.scalars().first()
    active_org_ids = get_authorized_org_ids_sync(current_user)
    if not ticket or not ticket.project or ticket.project.organization_id not in active_org_ids:
        raise HTTPException(status_code=404, detail="Ticket not found")

    gov_ctx = await _resolve_ticket_governance_context(db, current_user, ticket)
    if gov_ctx["is_restricted_denied"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "restricted_project_access_denied",
                "message": "You do not have permission to edit tickets in this restricted project.",
            },
        )
    await ensure_project_write_access(db, ticket.project, current_user, action_label="edit tickets")
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="edit this ticket")

    update_data = ticket_in.model_dump(exclude_unset=True)
    now = datetime.now(timezone.utc)

    # Status updates must use dedicated verified lifecycle actions
    if "status" in update_data and update_data["status"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "direct_status_update_forbidden", "message": "Direct status updates are not allowed. Use the dedicated lifecycle transition endpoints (/accept, /pass, /hold, /resume, /close, /reopen, /reassign)."}
        )

    if "severity" in update_data and update_data["severity"]:
        new_sev = update_data["severity"].lower()
        if new_sev != ticket.severity:
            act = TicketActivity(
                ticket_id=ticket.id,
                actor_id=current_user.id,
                action="severity_changed",
                old_value=ticket.severity,
                new_value=new_sev,
                created_at=now,
            )
            db.add(act)
            ticket.severity = new_sev

    if "title" in update_data and update_data["title"]:
        ticket.title = update_data["title"].strip()

    if "description" in update_data:
        ticket.description = update_data["description"]

    assignee_changed = False
    prev_assignee_id = ticket.assignee_id
    ws_notif_events = []
    assign_email_recipients: List[EmailRecipient] = []
    assign_actor_name = current_user.display_name or current_user.full_name or current_user.email
    if "assignee_id" in update_data:
        new_assignee = update_data["assignee_id"] or None
        if new_assignee != ticket.assignee_id:
            allowed, denial_detail, _ = await check_ticket_creator_governance_permission(
                db,
                current_user,
                ticket,
                action_label="assign or reassign",
                allow_manager_or_lead_on_declined=True,
            )
            if not allowed:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=denial_detail,
                )
            if (ticket.status or "").lower() not in ("open",):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "direct_reassign_forbidden", "message": "Active tickets cannot be reassigned directly. Use the /pass or /reassign endpoints."}
                )
            old_name = "unassigned"
            if ticket.assignee:
                old_name = ticket.assignee.display_name or ticket.assignee.full_name or "Unknown User"
            elif ticket.assignee_id:
                old_u = (await db.execute(select(User).where(User.id == ticket.assignee_id))).scalars().first()
                if old_u:
                    old_name = old_u.display_name or old_u.full_name or "Unknown User"

            new_name = "unassigned"
            if new_assignee:
                u_res = await db.execute(
                    select(User)
                    .outerjoin(Membership, Membership.user_id == User.id)
                    .where(
                        User.id == new_assignee,
                        or_(
                            User.organization_id == current_user.organization_id,
                            and_(
                                Membership.organization_id == current_user.organization_id,
                                Membership.status == "active",
                            ),
                        ),
                    )
                )
                new_u = u_res.scalars().first()
                if not new_u:
                    raise HTTPException(status_code=400, detail="Assignee does not belong to your organization")
                await _verify_project_member(db, ticket.project, new_assignee)
                if await is_effective_project_viewer(db, ticket.project, new_u):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={"code": "target_user_viewer", "message": "Cannot assign a ticket to a read-only viewer."},
                    )
                new_name = new_u.display_name or new_u.full_name or "Unknown User"

            act = TicketActivity(
                ticket_id=ticket.id,
                actor_id=current_user.id,
                action="reassigned",
                old_value=old_name,
                new_value=new_name,
                created_at=now,
            )
            db.add(act)
            await _close_pending_assignment_history_cycle(
                db,
                ticket,
                now=now,
                outcome="superseded",
                legacy_pending_snapshot=_capture_legacy_pending_snapshot(ticket),
            )
            ticket.assignee_id = new_assignee
            ticket.declined_by_id = None
            assignee_changed = True
            if not new_assignee:
                ticket.ack_status = "accepted"
                ticket.assigned_at = None
                ticket.assigned_by = None
                ticket.ack_at = None
                ticket.decline_reason = None
                ticket.ack_overdue_notified_at = None
            elif new_assignee == current_user.id:
                ticket.ack_status = "accepted"
                ticket.assigned_at = now
                ticket.assigned_by = current_user.id
                ticket.ack_at = now
                ticket.decline_reason = None
                ticket.ack_overdue_notified_at = None
                ack_min, ack_dl = await _resolve_ticket_ack_target(
                    db, ticket, organization_id=ticket.project.organization_id, now=now
                )
                await _open_assignment_history_cycle(
                    db,
                    ticket=ticket,
                    organization_id=ticket.project.organization_id,
                    assignment_kind="self_assign",
                    assignee_id=new_assignee,
                    assigned_by_id=current_user.id,
                    assignment_key=compute_ticket_assignment_key(ticket),
                    assigned_at=now,
                    outcome="accepted",
                    responded_at=now,
                    ack_limit_minutes=ack_min,
                    ack_deadline=ack_dl,
                )
            else:
                ticket.ack_status = "pending"
                ticket.assigned_at = now
                ticket.assigned_by = current_user.id
                ticket.ack_at = None
                ticket.decline_reason = None
                ticket.ack_overdue_notified_at = None
                ack_min, ack_dl = await _resolve_ticket_ack_target(
                    db, ticket, organization_id=ticket.project.organization_id, now=now
                )
                await _open_assignment_history_cycle(
                    db,
                    ticket=ticket,
                    organization_id=ticket.project.organization_id,
                    assignment_kind="reassign",
                    assignee_id=new_assignee,
                    assigned_by_id=current_user.id,
                    assignment_key=compute_ticket_assignment_key(ticket),
                    assigned_at=now,
                    outcome="pending",
                    ack_limit_minutes=ack_min,
                    ack_deadline=ack_dl,
                )
                actor_name = current_user.display_name or current_user.full_name or current_user.email
                ws_notif_events.extend(
                    create_in_app_notifications(
                        db,
                        organization_id=ticket.project.organization_id,
                        recipient_ids=[new_assignee],
                        notif_type="ticket_assigned",
                        title="Ticket Assigned to You",
                        body=f"{actor_name} assigned ticket {ticket.ticket_number} to you",
                        actor_id=current_user.id,
                        target_id=ticket.id,
                        target_type="ticket",
                        target_route=f"/workspace/tickets/{ticket.id}",
                    )
                )
                assign_email_recipients = await resolve_authorized_email_recipients(
                    db,
                    organization_id=ticket.project.organization_id,
                    recipient_ids=[new_assignee],
                    event_key="ticket_assigned",
                    notif_type="ticket_assigned",
                    project=ticket.project,
                    exclude_user_id=current_user.id,
                )

    if "deadline" in update_data:
        new_deadline = update_data["deadline"]
        old_dl_utc = _as_utc(ticket.deadline)
        new_dl_utc = _as_utc(new_deadline)
        act = TicketActivity(
            ticket_id=ticket.id,
            actor_id=current_user.id,
            action="deadline_changed",
            old_value=ticket.deadline.isoformat() if ticket.deadline else "none",
            new_value=new_deadline.isoformat() if new_deadline else "none",
            created_at=now,
        )
        db.add(act)
        if old_dl_utc != new_dl_utc:
            ticket.sla_cycle_version = (ticket.sla_cycle_version or 1) + 1
        ticket.deadline = new_deadline

    if "first_response_at" in update_data:
        ticket.first_response_at = update_data["first_response_at"]

    if "steps_to_reproduce" in update_data:
        ticket.steps_to_reproduce = update_data["steps_to_reproduce"]

    if "diagnostic_trace" in update_data:
        ticket.diagnostic_trace = update_data["diagnostic_trace"]

    if "rca_trigger" in update_data:
        ticket.rca_trigger = update_data["rca_trigger"]

    if "rca_mitigation" in update_data:
        ticket.rca_mitigation = update_data["rca_mitigation"]

    if "rca_action_items" in update_data:
        ticket.rca_action_items = update_data["rca_action_items"]

    if "task_id" in update_data:
        new_task_id = update_data["task_id"]
        old_task_id = ticket.task_id
        if new_task_id is None or new_task_id == "":
            if old_task_id:
                old_task_res = await db.execute(select(Task).where(Task.id == old_task_id))
                old_task = old_task_res.scalars().first()
                old_tnum = old_task.task_number if old_task else old_task_id

                ticket.task_id = None
                ticket.task = None
                act = TicketActivity(
                    ticket_id=ticket.id,
                    actor_id=current_user.id,
                    action="task_unlinked",
                    old_value=old_tnum,
                    new_value=None,
                    created_at=now,
                )
                db.add(act)

                if old_task:
                    t_act = TaskActivity(
                        task_id=old_task.id,
                        organization_id=current_user.organization_id,
                        actor_id=current_user.id,
                        action="ticket_unlinked",
                        field_name="task_id",
                        old_value=ticket.ticket_number,
                        new_value=None,
                        meta={"ticket_id": ticket.id, "ticket_number": ticket.ticket_number, "ticket_title": ticket.title},
                        created_at=now,
                    )
                    db.add(t_act)
        elif new_task_id != old_task_id:
            t_res = await db.execute(
                select(Task)
                .options(selectinload(Task.assignee))
                .where(Task.id == new_task_id)
            )
            target_task = t_res.scalars().first()
            if not target_task:
                raise HTTPException(status_code=422, detail="Task not found")
            if target_task.organization_id != current_user.organization_id:
                raise HTTPException(status_code=422, detail="Task belongs to another organization")
            
            effective_project_id = update_data.get("project_id") or ticket.project_id
            if target_task.project_id and target_task.project_id != effective_project_id:
                raise HTTPException(status_code=422, detail="Task belongs to a different project than the ticket")

            old_tnum = None
            if old_task_id:
                old_task_res = await db.execute(select(Task).where(Task.id == old_task_id))
                old_task = old_task_res.scalars().first()
                if old_task:
                    old_tnum = old_task.task_number
                    t_act_old = TaskActivity(
                        task_id=old_task.id,
                        organization_id=current_user.organization_id,
                        actor_id=current_user.id,
                        action="ticket_unlinked",
                        field_name="task_id",
                        old_value=ticket.ticket_number,
                        new_value=None,
                        meta={"ticket_id": ticket.id, "ticket_number": ticket.ticket_number, "ticket_title": ticket.title},
                        created_at=now,
                    )
                    db.add(t_act_old)

            ticket.task_id = target_task.id
            ticket.task = target_task
            act = TicketActivity(
                ticket_id=ticket.id,
                actor_id=current_user.id,
                action="task_linked",
                old_value=old_tnum,
                new_value=target_task.task_number,
                created_at=now,
            )
            db.add(act)

            t_act = TaskActivity(
                task_id=target_task.id,
                organization_id=current_user.organization_id,
                actor_id=current_user.id,
                action="ticket_linked",
                field_name="task_id",
                old_value=None,
                new_value=ticket.ticket_number,
                meta={"ticket_id": ticket.id, "ticket_number": ticket.ticket_number, "ticket_title": ticket.title},
                created_at=now,
            )
            db.add(t_act)

    if assignee_changed:
        ticket.version = (ticket.version or 0) + 1

    ticket.updated_at = now
    await db.commit()
    if ws_notif_events:
        await broadcast_notification_events(ws_notif_events)
    if assign_email_recipients:
        await dispatch_assignment_emails(
            assign_email_recipients,
            entity_type="ticket",
            item_number=ticket.ticket_number,
            title=ticket.title,
            project_name=ticket.project.name if ticket.project else "Workspace",
            actor_name=assign_actor_name,
            event_heading="Ticket Assigned to You",
            summary_text=f"{assign_actor_name} assigned ticket {ticket.ticket_number} ({ticket.title}) to you.",
            target_route=f"/workspace/tickets/{ticket.id}",
            action_label="Open & Acknowledge Ticket",
            priority_or_severity=ticket.severity,
            ack_required=(ticket.ack_status or "").lower() == "pending",
            due_label=ticket.deadline.isoformat() if ticket.deadline else None,
            event_tag="ticket_assigned",
        )
    if assignee_changed or prev_assignee_id or ticket.assignee_id:
        affected_ack_users = []
        if assignee_changed:
            if prev_assignee_id:
                affected_ack_users.append(prev_assignee_id)
            if ticket.assignee_id and ticket.assignee_id != current_user.id:
                affected_ack_users.append(ticket.assignee_id)
        elif ticket.assignee_id:
            affected_ack_users.append(ticket.assignee_id)
        if affected_ack_users:
            await _broadcast_mandatory_ack_sync(
                ticket.project.organization_id if ticket.project else current_user.organization_id,
                affected_ack_users,
                action="updated",
                ticket_id=ticket.id,
                project_id=ticket.project_id,
            )

    # Reload fresh
    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    # Broadcast event to workspace
    workspace_id = out_obj.project.organization_id if out_obj.project else current_user.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.delete("/{ticket_id}", status_code=status.HTTP_200_OK)
async def delete_ticket(
    ticket_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Delete a ticket (restricted to organization owner or authorized administrator)."""
    res = await db.execute(select(Ticket).options(selectinload(Ticket.project)).where(or_(Ticket.id == ticket_id, Ticket.ticket_number == ticket_id)))
    ticket = res.scalars().first()
    if not ticket or not await is_project_accessible(db, ticket.project, current_user):
        raise HTTPException(status_code=404, detail="Ticket not found")

    workspace_id = ticket.project.organization_id if ticket.project else current_user.organization_id
    caller_org_role = get_user_org_role(current_user, workspace_id)
    if caller_org_role not in ("owner", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ticket_delete_forbidden",
                "message": "Only organization owners or administrators within authorized projects can delete tickets.",
            },
        )
    await ensure_project_write_access(db, ticket.project, current_user, action_label="delete tickets")
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="delete this ticket")

    precomputed_recipients = (
        await get_restricted_project_authorized_user_ids(db, ticket.project)
        if ticket.project and is_restricted_project(ticket.project)
        else None
    )

    # If ticket was linked to a task, record ticket_unlinked on the task
    if ticket.task_id:
        t_res = await db.execute(select(Task).where(Task.id == ticket.task_id))
        task = t_res.scalars().first()
        if task:
            t_act = TaskActivity(
                task_id=task.id,
                organization_id=current_user.organization_id,
                actor_id=current_user.id,
                action="ticket_unlinked",
                field_name="task_id",
                old_value=ticket.ticket_number,
                new_value=None,
                meta={"ticket_id": ticket.id, "ticket_number": ticket.ticket_number, "ticket_title": ticket.title},
                created_at=datetime.now(timezone.utc),
            )
            db.add(t_act)

    db.add(
        AuditLog(
            organization_id=workspace_id,
            actor_id=current_user.id,
            action="ticket_deleted",
            details=json.dumps(
                {
                    "ticket_id": ticket.id,
                    "ticket_number": ticket.ticket_number,
                    "project_id": ticket.project_id,
                    "title": ticket.title,
                    "reporter_id": ticket.reporter_id,
                }
            ),
        )
    )

    target_refs = [ref for ref in (ticket.id, ticket.ticket_number) if ref]
    if target_refs:
        await db.execute(
            delete(Notification).where(
                Notification.organization_id == workspace_id,
                Notification.target_type == "ticket",
                Notification.target_id.in_(target_refs),
            )
        )

    deleted_assignee_id = ticket.assignee_id
    deleted_project_id = ticket.project_id
    # Clear attachment collections before deleting ticket/comments so delete-orphan deletes attachments
    # prior to comments and ON DELETE SET NULL never detaches confidential files
    att_rows = list(ticket.attachments or [])
    cleanup_targets = [resolve_attachment_storage(att) for att in att_rows]
    for c in (ticket.comments or []):
        c.attachments.clear()
    ticket.attachments.clear()
    await db.flush()
    await db.delete(ticket)
    await db.commit()

    for obj_key, legacy_path in cleanup_targets:
        try:
            await storage_service.delete(obj_key, legacy_local_path=legacy_path)
        except Exception:
            pass

    if deleted_assignee_id:
        await _broadcast_mandatory_ack_sync(
            workspace_id,
            [deleted_assignee_id],
            action="deleted",
            ticket_id=ticket_id,
            project_id=deleted_project_id,
        )

    await broadcast_project_ws(
        db,
        None,
        workspace_id,
        event_type="ticket_deleted",
        data={"id": ticket_id},
        precomputed_user_ids=precomputed_recipients,
    )

    return {"success": True, "message": "Ticket deleted", "id": ticket_id}


_UPLOAD_RATE_LIMITS: Dict[str, List[float]] = {}


def check_upload_rate_limit(user_id: str) -> None:
    """Enforces rate limiting for uploads (429 with Retry-After)."""
    now = time.time()
    window = 60.0
    timestamps = _UPLOAD_RATE_LIMITS.setdefault(user_id, [])
    valid = [t for t in timestamps if now - t < window]
    _UPLOAD_RATE_LIMITS[user_id] = valid
    limit = getattr(settings, "ATTACHMENT_RATE_LIMIT_PER_MINUTE", 30)
    if len(valid) >= limit:
        oldest = valid[0]
        retry_after = max(1, int(window - (now - oldest)))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "rate_limit_exceeded", "message": f"Upload rate limit exceeded. Retry after {retry_after}s."},
            headers={"Retry-After": str(retry_after)},
        )
    _UPLOAD_RATE_LIMITS[user_id].append(now)


def validate_file_content(content: bytes, ext: str) -> str:
    """
    Validates file content strictly:
    - Never trusts the client extension or MIME type.
    - Rejects executables (PE, ELF, Mach-O, Java class).
    - Rejects scripts (shebang, php, script tags).
    - Rejects HTML and SVG.
    - Rejects archives (ZIP, TAR, GZ, 7Z, RAR).
    - Validates binary magic bytes for images (PNG, JPEG, WebP, GIF) and PDF.
    - Validates valid UTF-8 text with no NUL bytes for text types (TXT, LOG, CSV, JSON).
    - Checks that extension matches the verified content.
    Returns the authoritative Content-Type.
    """
    if len(content) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_file", "message": "File is empty."}
        )

    # 1. Reject known dangerous / disallowed binary signatures
    if content.startswith(b"MZ"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "Executables (PE/EXE) are strictly prohibited."}
        )
    if content.startswith(b"\x7fELF"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "Executables (ELF) are strictly prohibited."}
        )
    if len(content) >= 4 and content[:4] in (
        b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe"
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "Executable and compiled binary files are strictly prohibited."}
        )
    # Archives: ZIP/JAR, GZ, 7Z, RAR
    if content.startswith(b"PK\x03\x04") or content.startswith(b"\x1f\x8b") or \
       content.startswith(b"7z\xbc\xaf\x27\x1c") or content.startswith(b"Rar!\x1a\x07"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "Archive files are strictly prohibited."}
        )
    if len(content) >= 265 and content[257:262] == b"ustar":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "Tar archive files are strictly prohibited."}
        )

    # Check for scripts, HTML, SVG in the header
    head_1024 = content[:1024].lower()
    if head_1024.startswith(b"#!"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "Script files are strictly prohibited."}
        )
    if b"<?php" in head_1024 or b"<script" in head_1024:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "Script content is strictly prohibited."}
        )
    if b"<svg" in head_1024 or (b"<?xml" in head_1024 and b"svg" in head_1024):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "SVG files are strictly prohibited."}
        )
    if b"<!doctype html" in head_1024 or b"<html" in head_1024 or b"<head" in head_1024 or b"<body" in head_1024:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": "HTML files are strictly prohibited."}
        )

    # 2. Check Binary Allowlist by magic bytes
    detected_mime = None

    # PNG: 89 50 4E 47 0D 0A 1A 0A
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_mime = "image/png"
        if ext != ".png":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "disallowed_file_type", "message": f"File signature is PNG but extension is '{ext}'."}
            )

    # JPEG: FF D8 FF
    elif content.startswith(b"\xff\xd8\xff"):
        detected_mime = "image/jpeg"
        if ext not in (".jpg", ".jpeg"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "disallowed_file_type", "message": f"File signature is JPEG but extension is '{ext}'."}
            )

    # WebP: RIFF....WEBP
    elif content.startswith(b"RIFF") and len(content) >= 12 and content[8:12] == b"WEBP":
        detected_mime = "image/webp"
        if ext != ".webp":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "disallowed_file_type", "message": f"File signature is WebP but extension is '{ext}'."}
            )

    # GIF: GIF87a or GIF89a
    elif content.startswith((b"GIF87a", b"GIF89a")):
        detected_mime = "image/gif"
        if ext != ".gif":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "disallowed_file_type", "message": f"File signature is GIF but extension is '{ext}'."}
            )

    # PDF: %PDF-
    elif content.startswith(b"%PDF-"):
        detected_mime = "application/pdf"
        if ext != ".pdf":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "disallowed_file_type", "message": f"File signature is PDF but extension is '{ext}'."}
            )

    # 3. Check Text Allowlist (txt, log, csv, json)
    elif ext in (".txt", ".log", ".csv", ".json"):
        # Must contain NO NUL bytes
        if b"\x00" in content:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "disallowed_file_type", "message": "Text files cannot contain NUL bytes."}
            )
        try:
            text_str = content.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "disallowed_file_type", "message": "Text files must be valid UTF-8."}
            )

        if ext == ".json":
            try:
                json.loads(text_str)
            except Exception:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"code": "invalid_json", "message": "File extension is .json but content is not valid JSON."}
                )
            detected_mime = "application/json"
        elif ext == ".csv":
            detected_mime = "text/csv"
        else:
            detected_mime = "text/plain"

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": f"File type or extension '{ext}' is not permitted."}
        )

    # Verify extension is explicitly permitted in settings
    allowed = getattr(settings, "ATTACHMENT_ALLOWED_EXTENSIONS", [
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".txt", ".log", ".csv", ".json"
    ])
    if ext not in allowed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": f"Extension '{ext}' is not in the allowed list."}
        )

    return detected_mime


async def _get_authorized_ticket(
    ticket_id: str,
    current_user: User,
    db: AsyncSession,
    *,
    require_write: bool = False,
    load_relations: bool = True,
) -> Ticket:
    """Verifies ticket existence, active org membership, and restricted project access."""
    options = [
        joinedload(Ticket.project).joinedload(Project.sla_policy),
        noload(Ticket.task),
        noload(Ticket.comments),
        noload(Ticket.attachments),
        noload(Ticket.activities),
        noload(Ticket.handoffs),
    ]
    if not load_relations:
        options.extend([
            noload(Ticket.assignee),
            noload(Ticket.reporter),
            noload(Ticket.assigner),
        ])
    else:
        options.extend([
            joinedload(Ticket.assignee),
            joinedload(Ticket.reporter),
            joinedload(Ticket.assigner),
        ])
    res = await db.execute(
        select(Ticket)
        .options(*options)
        .where(
            or_(Ticket.id == ticket_id, Ticket.ticket_number == ticket_id)
        )
    )
    ticket = res.unique().scalars().first()
    if not ticket or not await is_project_accessible(db, ticket.project, current_user):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Ticket not found"})

    if require_write:
        await ensure_project_write_access(db, ticket.project, current_user, action_label="modify tickets")

    return ticket


VERIFY_CLOSE_ORG_ROLES = {"owner", "manager", "project_manager", "lead"}
VERIFY_CLOSE_PROJECT_ROLES = {"owner", "lead", "manager", "project_manager"}


def get_user_org_role(user: User, organization_id: str) -> str:
    """Resolve user's active role inside the target organization without stale fallbacks."""
    return get_user_org_role_sync(user, organization_id)


def is_org_owner(user: User, organization_id: str) -> bool:
    """Check if the user has active owner privileges in the organization."""
    return is_org_owner_sync(user, organization_id)


async def _resolve_ticket_governance_context(
    db: AsyncSession,
    user: User,
    ticket: Ticket,
) -> dict:
    """
    Resolve organization, project-membership, and role context for ticket governance checks.
    Enforces organization isolation and restricted project membership boundaries.
    """
    if not ticket or not ticket.project:
        return {
            "in_org": False,
            "org_id": None,
            "org_role": "member",
            "role_label": "member",
            "is_owner": False,
            "has_manager_or_lead_role": False,
            "is_restricted_denied": True,
            "is_creator": False,
        }

    org_id = ticket.project.organization_id
    memberships = await load_user_memberships(user, db)
    org_memberships = [m for m in memberships if m.organization_id == org_id]
    if org_memberships:
        in_org = any(m.status == "active" for m in org_memberships)
    else:
        in_org = bool(user.organization_id == org_id)

    if not user.is_active or not in_org:
        return {
            "in_org": False,
            "org_id": org_id,
            "org_role": "member",
            "role_label": "member",
            "is_owner": False,
            "has_manager_or_lead_role": False,
            "is_restricted_denied": True,
            "is_creator": False,
        }

    if is_org_owner(user, org_id):
        return {
            "in_org": True,
            "org_id": org_id,
            "org_role": "owner",
            "role_label": "organization owner",
            "is_owner": True,
            "has_manager_or_lead_role": True,
            "is_restricted_denied": False,
            "is_creator": bool(ticket.reporter_id and ticket.reporter_id == user.id),
        }

    org_role = get_user_org_role(user, org_id)
    is_project_lead = ticket.project.lead_id == user.id

    pm_res = await db.execute(
        select(ProjectMember).where(
            ProjectMember.project_id == ticket.project.id,
            ProjectMember.user_id == user.id,
        )
    )
    pm = pm_res.scalars().first()
    pm_role = (pm.role or "").strip().lower() if pm else ""

    is_restricted = is_restricted_project(ticket.project)
    is_restricted_denied = bool(is_restricted and not (is_project_lead or pm is not None))

    is_project_viewer = pm_role == "viewer" and not is_project_lead
    has_manager_or_lead_role = False if is_project_viewer else (
        org_role in VERIFY_CLOSE_ORG_ROLES
        or is_project_lead
        or pm_role in VERIFY_CLOSE_PROJECT_ROLES
    )

    if is_project_lead or pm_role == "lead" or org_role == "lead":
        role_label = "team lead"
    elif org_role in ("manager", "project_manager") or pm_role in ("manager", "project_manager"):
        role_label = "manager"
    elif pm_role == "owner":
        role_label = "project owner"
    else:
        role_label = org_role or "member"

    return {
        "in_org": True,
        "org_id": org_id,
        "org_role": org_role or "member",
        "role_label": role_label,
        "is_owner": False,
        "has_manager_or_lead_role": has_manager_or_lead_role,
        "is_restricted_denied": is_restricted_denied,
        "is_creator": bool(ticket.reporter_id and ticket.reporter_id == user.id),
    }


async def check_verify_close_permission(
    db: AsyncSession,
    user: User,
    ticket: Ticket,
) -> tuple[bool, Optional[dict], str]:
    """
    Verify whether user is authorized to verify & close / close the ticket.
    Allowed roles: Owner, Manager ('manager', 'project_manager'), Team Lead ('lead' or project lead).
    Enforces organization isolation and restricted project membership boundaries.
    Returns (allowed, error_detail_or_none, role_label).
    """
    ctx = await _resolve_ticket_governance_context(db, user, ticket)
    if not ctx["in_org"]:
        return False, {"code": "not_found", "message": "Ticket not found"}, "member"

    if ctx["is_owner"]:
        return True, None, ctx["role_label"]

    if ctx["is_restricted_denied"]:
        return (
            False,
            {
                "code": "restricted_project_access_denied",
                "message": "You do not have permission to verify or close tickets in this restricted project.",
            },
            ctx["org_role"],
        )

    if ctx["has_manager_or_lead_role"]:
        return True, None, ctx["role_label"]

    return (
        False,
        {
            "code": "owner_required",
            "message": "Only the organization owner, managers, or team leads can verify and close tickets.",
        },
        ctx["org_role"],
    )


async def can_verify_close_ticket(db: AsyncSession, user: User, ticket: Ticket) -> bool:
    """Boolean convenience wrapper around check_verify_close_permission."""
    allowed, _, _ = await check_verify_close_permission(db, user, ticket)
    return allowed


async def check_ticket_creator_governance_permission(
    db: AsyncSession,
    user: User,
    ticket: Ticket,
    action_label: str = "manage",
    *,
    allow_manager_or_lead_on_declined: bool = False,
) -> tuple[bool, Optional[dict], str]:
    """
    Authorize ticket-level governance actions (reopen, assign/reassign, etc.).
    Allowed for:
    - Organization Owner on any ticket in the organization.
    - Manager or Team Lead specifically for tickets they created (ticket.reporter_id == user.id)
      within their authorized organization and project visibility scope.
    - When `allow_manager_or_lead_on_declined=True`, any authorized Manager or Team Lead within
      project visibility may reassign a ticket whose acknowledgment is currently `declined`.
    Ordinary members, employees, developers, viewers, and non-creator managers/leads are denied.
    """
    ctx = await _resolve_ticket_governance_context(db, user, ticket)
    if not ctx["in_org"]:
        return False, {"code": "not_found", "message": "Ticket not found"}, "member"

    if ctx["is_owner"]:
        return True, None, ctx["role_label"]

    if ctx["is_restricted_denied"]:
        return (
            False,
            {
                "code": "restricted_project_access_denied",
                "message": "You do not have permission to manage tickets in this restricted project.",
            },
            ctx["org_role"],
        )

    is_declined = (getattr(ticket, "ack_status", None) or "").strip().lower() == "declined"
    if ctx["has_manager_or_lead_role"] and (ctx["is_creator"] or (allow_manager_or_lead_on_declined and is_declined)):
        return True, None, ctx["role_label"]

    return (
        False,
        {
            "code": "owner_required",
            "message": f"Only the organization owner, or the manager or team lead who created this ticket, can {action_label} tickets.",
        },
        ctx["role_label"],
    )


async def can_manage_ticket(db: AsyncSession, user: User, ticket: Ticket) -> bool:
    """Boolean convenience wrapper around check_ticket_creator_governance_permission."""
    allowed, _, _ = await check_ticket_creator_governance_permission(
        db,
        user,
        ticket,
        allow_manager_or_lead_on_declined=True,
    )
    return allowed


_user_handoff_timestamps: Dict[str, List[float]] = {}
HANDOFF_RATE_LIMIT_PER_MINUTE = 10


def check_handoff_rate_limit(user_id: str) -> None:
    """Enforces per-user rate limiting for ticket handoffs."""
    now_ts = time.time()
    timestamps = _user_handoff_timestamps.get(user_id, [])
    timestamps = [t for t in timestamps if now_ts - t < 60.0]
    if len(timestamps) >= HANDOFF_RATE_LIMIT_PER_MINUTE:
        _user_handoff_timestamps[user_id] = timestamps
        retry_after = int(60.0 - (now_ts - timestamps[0])) + 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "rate_limit_exceeded", "message": "Handoff rate limit exceeded. Please wait before passing another ticket."},
            headers={"Retry-After": str(max(1, retry_after))}
        )
    timestamps.append(now_ts)
    _user_handoff_timestamps[user_id] = timestamps


async def _send_transition_notifications(
    db: AsyncSession,
    ticket: Ticket,
    actor: User,
    action: str,
    title: str,
    body: str,
    recipient_ids: List[Optional[str]],
) -> List[EmailRecipient]:
    """Creates in-app notifications for ticket lifecycle transitions and resolves eligible email recipients."""
    now = datetime.now(timezone.utc)
    org_id = ticket.project.organization_id if ticket.project else actor.organization_id
    allowed_ids = None
    if ticket.project and is_restricted_project(ticket.project):
        allowed_ids = await get_restricted_project_authorized_user_ids(db, ticket.project)
    seen = set()
    eligible_uids: List[str] = []
    for uid in recipient_ids:
        if not uid or uid == actor.id or uid in seen:
            continue
        if allowed_ids is not None and uid not in allowed_ids:
            continue
        seen.add(uid)
        eligible_uids.append(uid)
        notif = Notification(
            id=str(uuid.uuid4()),
            user_id=uid,
            organization_id=org_id,
            type="ticket",
            title=title,
            body=body,
            actor_id=actor.id,
            target_id=ticket.id,
            target_type="ticket",
            target_route=f"/workspace/tickets/{ticket.id}",
            created_at=now,
        )
        db.add(notif)

    if not eligible_uids or not org_id:
        return []
    return await resolve_authorized_email_recipients(
        db,
        organization_id=org_id,
        recipient_ids=eligible_uids,
        event_key="status_transitioned",
        notif_type="status_transitioned",
        project=ticket.project,
        exclude_user_id=actor.id,
    )


def _resolve_attachment_path(att: TicketAttachment) -> Optional[str]:
    """Locates a legacy local attachment on disk safely without path traversal."""
    possible_dirs = [
        getattr(settings, "ATTACHMENT_UPLOAD_DIR", os.path.join(settings.UPLOAD_DIR, "ticket_attachments")),
        os.path.join(settings.UPLOAD_DIR, "tickets"),
    ]
    for d in possible_dirs:
        abs_d = os.path.abspath(d)
        candidates = []
        if att.stored_name and "/" not in att.stored_name and "\\" not in att.stored_name:
            candidates.append(os.path.abspath(os.path.join(abs_d, att.stored_name)))
        candidates.append(os.path.abspath(os.path.join(abs_d, f"{att.id}_{att.filename}")))
        if att.file_url:
            url_leaf = os.path.basename(att.file_url.split("?")[0].rstrip("/"))
            if url_leaf and url_leaf not in ("download", "preview"):
                candidates.append(os.path.abspath(os.path.join(abs_d, url_leaf)))

        for p in candidates:
            if p.startswith(abs_d) and os.path.exists(p) and os.path.isfile(p):
                return p
    return None


def resolve_attachment_storage(att: TicketAttachment) -> tuple[str, Optional[str]]:
    """Resolve (object_key, optional_legacy_local_path) for ticket/discussion attachments."""
    legacy_path = _resolve_attachment_path(att)
    stored = (att.stored_name or "").strip()
    if stored.startswith("org/"):
        return stored, legacy_path
    fallback_leaf = sanitize_filename(stored or f"{att.id}_{att.filename or 'attachment.bin'}")
    return f"legacy/ticket_attachments/{fallback_leaf}", legacy_path


async def fetch_attachment_binary_response(
    att: TicketAttachment,
    *,
    inline: bool = False,
    media_type_override: Optional[str] = None,
):
    """Fetch attachment bytes from active object storage (or legacy disk on 404) with safe headers."""
    obj_key, legacy_path = resolve_attachment_storage(att)
    try:
        obj = await storage_service.get_bytes(
            obj_key,
            legacy_local_path=legacy_path,
            default_content_type=media_type_override or att.content_type or "application/octet-stream",
        )
    except StorageError as exc:
        if exc.status_code == 404:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "Attachment file not found on storage"},
            ) from exc
        raise exc.to_http_exception() from exc

    return build_binary_response(
        obj,
        filename=att.original_name or att.filename,
        inline=inline,
        media_type_override=media_type_override or att.content_type or obj.content_type or "application/octet-stream",
    )


async def delete_attachment_binary(att: TicketAttachment) -> None:
    """Remove stored attachment object (and any legacy local file) cleanly."""
    obj_key, legacy_path = resolve_attachment_storage(att)
    await storage_service.delete(obj_key, legacy_local_path=legacy_path)


async def _validate_and_link_ticket_comment_attachments(
    db: AsyncSession,
    ticket: Ticket,
    attachment_ids: Optional[List[str]],
    current_user: User,
    *,
    is_internal: bool,
) -> List[TicketAttachment]:
    unique_ids = list(dict.fromkeys(attachment_ids or []))
    if not unique_ids:
        return []
    max_files_per_comment = getattr(settings, "ATTACHMENT_MAX_FILES_PER_COMMENT", 5)
    if len(unique_ids) > max_files_per_comment:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "attachment_limit_exceeded",
                "message": f"A comment can have at most {max_files_per_comment} attachments.",
            },
        )
    att_res = await db.execute(
        select(TicketAttachment).where(
            TicketAttachment.ticket_id == ticket.id,
            TicketAttachment.discussion_id.is_(None),
            TicketAttachment.comment_id.is_(None),
            TicketAttachment.uploader_id == current_user.id,
            TicketAttachment.attachment_scope.in_(("pending_comment", "ticket_direct")),
            TicketAttachment.id.in_(unique_ids),
        )
    )
    verified_attachments = list(att_res.scalars().all())
    if len(verified_attachments) != len(unique_ids):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_attachments",
                "message": "One or more attachment IDs are invalid, unauthorized, or already linked.",
            },
        )
    return verified_attachments


@router.post("/{ticket_id}/comments", response_model=TicketCommentRead, status_code=status.HTTP_201_CREATED)
async def add_ticket_comment(
    ticket_id: str,
    comment_in: TicketCommentCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Add comment to ticket with workspace-scoped broadcast.
    Accepts optional attachment IDs (max 5 per comment).
    A comment requires text content or at least one valid attachment.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="add comments")

    content_text = (comment_in.content or "").strip()
    is_internal_comment = bool(comment_in.is_internal)
    if is_internal_comment and not await can_user_access_internal_comments(db, current_user, ticket):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "internal_comment_forbidden",
                "message": "Only authorized project responders and managers may post internal notes.",
            },
        )
    att_ids = comment_in.attachment_ids or []
    if not content_text and not att_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_comment", "message": "A comment must have text content or at least one attachment."}
        )

    verified_attachments = await _validate_and_link_ticket_comment_attachments(
        db,
        ticket,
        att_ids,
        current_user,
        is_internal=is_internal_comment,
    )

    now = datetime.now(timezone.utc)
    comment = TicketComment(
        ticket_id=ticket.id,
        author_id=current_user.id,
        content=content_text,
        is_internal=is_internal_comment,
        created_at=now,
    )
    db.add(comment)
    await db.flush()

    target_scope = "ticket_comment_internal" if is_internal_comment else "ticket_comment_public"
    for att in verified_attachments:
        att.comment_id = comment.id
        att.attachment_scope = target_scope

    recorded_first_response = False
    if _is_qualifying_first_response_comment(
        ticket,
        author_id=current_user.id,
        is_internal=is_internal_comment,
        content_text=content_text,
        has_attachments=bool(verified_attachments),
    ):
        ticket.first_response_at = now
        recorded_first_response = True

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="internal_note_added" if is_internal_comment else "comment_added",
        old_value=None,
        new_value=content_text[:100] if content_text else f"{len(verified_attachments)} attachment(s)",
        created_at=now,
    )
    db.add(act)
    await db.commit()

    res = await db.execute(
        select(TicketComment)
        .options(
            selectinload(TicketComment.author),
            selectinload(TicketComment.attachments).selectinload(TicketAttachment.uploader)
        )
        .where(TicketComment.id == comment.id)
    )
    out_c = res.scalars().first()

    workspace_id = ticket.project.organization_id
    internal_ws_users: Optional[List[str]] = None
    if is_internal_comment:
        internal_ws_users = await _resolve_internal_comment_ws_user_ids(db, ticket)

    await broadcast_project_ws(
        db,
        ticket.project,
        workspace_id,
        event_type="comment_added",
        data={"ticket_id": ticket.id, "comment": TicketCommentRead.model_validate(out_c).model_dump(mode="json")},
        precomputed_user_ids=internal_ws_users,
    )
    if verified_attachments:
        await broadcast_project_ws(
            db,
            ticket.project,
            workspace_id,
            event_type="ticket_attachment_changed",
            data={
                "ticket_id": ticket.id,
                "action": "linked_to_comment",
                "comment_id": comment.id
            },
            precomputed_user_ids=internal_ws_users,
        )
    if recorded_first_response:
        out_obj = await _load_ticket_detail_for_response(db, ticket.id)
        if out_obj is not None:
            await broadcast_project_ws(
                db,
                out_obj.project,
                workspace_id,
                event_type="ticket_updated",
                data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
            )

    return out_c


@router.post("/{ticket_id}/attachments", response_model=TicketAttachmentRead, status_code=status.HTTP_201_CREATED)
async def upload_ticket_attachment(
    ticket_id: str,
    file: UploadFile = File(...),
    scope: Optional[str] = Form(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Secure multipart upload endpoint:
    - Rate limits uploads per user (429 with Retry-After).
    - Verifies ticket existence and server-side organization authorization.
    - Enforces server-controlled attachment_scope ('ticket_direct' or 'pending_comment').
    - Enforces per-ticket file count limit.
    - Enforces max file size (10 MB default) while streaming in chunks.
    - Validates binary magic bytes and text integrity (rejects executables, scripts, html, svg, archives).
    - Stores file outside web root under random name, keeping sanitized original name in DB.
    - Generates AuditLog entry (name, size, ticket; never contents).
    - Broadcasts websocket event only for direct ticket attachments (never pending composer uploads).
    """
    check_upload_rate_limit(current_user.id)
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="upload attachments")

    requested_scope = (scope or "ticket_direct").strip().lower()
    if requested_scope not in ("ticket_direct", "pending_comment"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_attachment_scope",
                "message": "Invalid attachment scope. Allowed scopes: ticket_direct, pending_comment.",
            },
        )

    max_ticket_files = getattr(settings, "ATTACHMENT_MAX_FILES_PER_TICKET", 50)
    count_res = await db.execute(
        select(func.count(TicketAttachment.id)).where(TicketAttachment.ticket_id == ticket.id)
    )
    current_count = count_res.scalar() or 0
    if current_count >= max_ticket_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "ticket_attachment_limit_exceeded", "message": f"Ticket attachment limit of {max_ticket_files} files reached."}
        )

    safe_name = sanitize_filename(file.filename, default="attachment.bin")

    ext = Path(safe_name).suffix.lower()
    allowed_exts = set(getattr(settings, "ATTACHMENT_ALLOWED_EXTENSIONS", [
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".txt", ".log", ".csv", ".json"
    ]))
    if ext not in allowed_exts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": f"File extension '{ext}' is not permitted."}
        )

    att_id = str(uuid.uuid4())
    max_size = getattr(settings, "ATTACHMENT_MAX_FILE_SIZE_BYTES", 10 * 1024 * 1024)
    full_content = await read_upload_bytes(file, max_size)
    total_bytes = len(full_content)
    detected_mime = validate_file_content(full_content, ext)

    org_id = ticket.project.organization_id
    object_key = build_ticket_attachment_key(org_id, ticket.id, att_id, ext)
    try:
        await storage_service.put_bytes(
            object_key,
            full_content,
            content_type=detected_mime,
            metadata={"org_id": org_id, "ticket_id": ticket.id},
        )
    except StorageError as exc:
        raise exc.to_http_exception() from exc

    now = datetime.now(timezone.utc)
    att = TicketAttachment(
        id=att_id,
        ticket_id=ticket.id,
        uploader_id=current_user.id,
        attachment_scope=requested_scope,
        filename=safe_name,
        original_name=safe_name,
        stored_name=object_key,
        content_type=detected_mime,
        size_bytes=total_bytes,
        file_url=build_ticket_attachment_url(ticket.id, att_id),
        created_at=now,
    )
    db.add(att)

    audit_entry = AuditLog(
        organization_id=ticket.project.organization_id,
        actor_id=current_user.id,
        action="ticket_attachment_uploaded",
        details=json.dumps({
            "name": safe_name,
            "size_bytes": total_bytes,
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "scope": requested_scope,
        })
    )
    db.add(audit_entry)

    if requested_scope == "ticket_direct":
        act = TicketActivity(
            ticket_id=ticket.id,
            actor_id=current_user.id,
            action="attachment_added",
            old_value=None,
            new_value=f"{safe_name} ({total_bytes} bytes)",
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

    res_att = await db.execute(
        select(TicketAttachment).options(selectinload(TicketAttachment.uploader)).where(TicketAttachment.id == att.id)
    )
    out_att = res_att.scalars().first()

    if requested_scope == "ticket_direct":
        workspace_id = ticket.project.organization_id
        await broadcast_project_ws(
            db,
            ticket.project,
            workspace_id,
            event_type="attachment_added",
            data={"ticket_id": ticket.id, "attachment": TicketAttachmentRead.model_validate(out_att).model_dump(mode="json")},
        )
        await broadcast_project_ws(
            db,
            ticket.project,
            workspace_id,
            event_type="ticket_attachment_changed",
            data={
                "ticket_id": ticket.id,
                "action": "added",
                "attachment": TicketAttachmentRead.model_validate(out_att).model_dump(mode="json")
            },
        )

    return out_att


@router.get("/{ticket_id}/attachments", response_model=List[TicketAttachmentRead])
async def list_ticket_attachments(
    ticket_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """List attachments for an authorized ticket (excludes pending composer uploads and unverified legacy records)."""
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, load_relations=False)
    can_internal = await can_user_access_internal_comments(db, current_user, ticket)
    allowed_scopes = (
        ("ticket_direct", "ticket_comment_public", "ticket_comment_internal")
        if can_internal
        else ("ticket_direct", "ticket_comment_public")
    )
    att_query = (
        select(TicketAttachment)
        .options(joinedload(TicketAttachment.uploader))
        .outerjoin(TicketComment, TicketAttachment.comment_id == TicketComment.id)
        .where(
            TicketAttachment.ticket_id == ticket.id,
            TicketAttachment.discussion_id.is_(None),
            TicketAttachment.attachment_scope.in_(allowed_scopes),
        )
    )
    if not can_internal:
        att_query = att_query.where(
            or_(
                and_(TicketAttachment.attachment_scope == "ticket_direct", TicketAttachment.comment_id.is_(None)),
                and_(
                    TicketAttachment.attachment_scope == "ticket_comment_public",
                    TicketComment.id.isnot(None),
                    TicketComment.is_internal.is_(False),
                ),
            )
        )
    else:
        att_query = att_query.where(
            or_(
                and_(TicketAttachment.attachment_scope == "ticket_direct", TicketAttachment.comment_id.is_(None)),
                and_(
                    TicketAttachment.attachment_scope.in_(("ticket_comment_public", "ticket_comment_internal")),
                    TicketComment.id.isnot(None),
                ),
            )
        )
    res = await db.execute(att_query.order_by(TicketAttachment.created_at.desc()))
    return res.unique().scalars().all()


async def _verify_ticket_attachment_read_access(
    att: Optional[TicketAttachment],
    ticket: Ticket,
    current_user: User,
    db: AsyncSession,
) -> TicketAttachment:
    """Enforce provenance and internal-comment confidentiality for ticket attachment reads."""
    if not att or att.discussion_id is not None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})

    scope = att.attachment_scope
    if scope == "pending_comment":
        if att.uploader_id != current_user.id or att.comment_id is not None:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
        return att

    if scope not in ("ticket_direct", "ticket_comment_public", "ticket_comment_internal"):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})

    if scope == "ticket_comment_internal":
        if not await can_user_access_internal_comments(db, current_user, ticket):
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})

    if att.comment_id:
        is_int_att = await db.scalar(
            select(TicketComment.is_internal).where(TicketComment.id == att.comment_id)
        )
        if is_int_att is None:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
        if is_int_att and not await can_user_access_internal_comments(db, current_user, ticket):
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
    elif scope != "ticket_direct":
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})

    return att


@router.get("/{ticket_id}/attachments/{attachment_id}/download")
async def download_ticket_attachment(
    ticket_id: str,
    attachment_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticated download endpoint:
    - Enforces Content-Disposition: attachment
    - Enforces Content-Type and X-Content-Type-Options: nosniff
    - Never exposes internal server paths.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, load_relations=False)
    att_res = await db.execute(
        select(TicketAttachment).where(
            TicketAttachment.ticket_id == ticket.id,
            or_(TicketAttachment.id == attachment_id, TicketAttachment.file_url.ilike(f"%{attachment_id}%"))
        )
    )
    att = await _verify_ticket_attachment_read_access(att_res.scalars().first(), ticket, current_user, db)
    return await fetch_attachment_binary_response(att, inline=False)


@router.get("/{ticket_id}/attachments/{attachment_id}/preview")
async def preview_ticket_attachment(
    ticket_id: str,
    attachment_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticated inline preview endpoint for image attachments only:
    - Enforces Content-Disposition: inline
    - Enforces Content-Type and X-Content-Type-Options: nosniff
    - Rejects non-image types.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, load_relations=False)
    att_res = await db.execute(
        select(TicketAttachment).where(
            TicketAttachment.ticket_id == ticket.id,
            or_(TicketAttachment.id == attachment_id, TicketAttachment.file_url.ilike(f"%{attachment_id}%"))
        )
    )
    att = await _verify_ticket_attachment_read_access(att_res.scalars().first(), ticket, current_user, db)

    if att.content_type not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "preview_not_supported", "message": "Inline preview is only supported for image attachments."}
        )

    return await fetch_attachment_binary_response(att, inline=True)


@router.delete("/{ticket_id}/attachments/{attachment_id}")
async def delete_ticket_attachment(
    ticket_id: str,
    attachment_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete attachment endpoint:
    - Pending composer attachments may be deleted only by their uploader.
    - Exposed attachments may be deleted only by the uploader or organization owner/admin.
    - Removes the stored file from storage post-commit.
    - Records an AuditLog entry.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="delete attachments")
    att_res = await db.execute(
        select(TicketAttachment).where(
            TicketAttachment.ticket_id == ticket.id,
            or_(TicketAttachment.id == attachment_id, TicketAttachment.file_url.ilike(f"%{attachment_id}%"))
        )
    )
    att = att_res.scalars().first()
    if not att or att.discussion_id is not None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
    if att.attachment_scope == "legacy_unverified":
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
    is_pending = att.attachment_scope == "pending_comment"
    if is_pending:
        if att.uploader_id != current_user.id or att.comment_id is not None:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
    elif att.attachment_scope not in ("ticket_direct", "ticket_comment_public", "ticket_comment_internal"):
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})

    att_ws_users: Optional[List[str]] = None
    if att.attachment_scope == "ticket_comment_internal":
        if not await can_user_access_internal_comments(db, current_user, ticket):
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
        att_ws_users = await _resolve_internal_comment_ws_user_ids(db, ticket)
    if att.comment_id:
        is_int_att = await db.scalar(
            select(TicketComment.is_internal).where(TicketComment.id == att.comment_id)
        )
        if is_int_att is None:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
        if is_int_att:
            if not await can_user_access_internal_comments(db, current_user, ticket):
                raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
            att_ws_users = await _resolve_internal_comment_ws_user_ids(db, ticket)

    # Check delete permissions: only uploader or organization owner/admin
    is_uploader = (current_user.id == att.uploader_id)
    is_org_admin = get_user_org_role_sync(current_user, ticket.project.organization_id) in ("owner", "admin")

    if not (is_uploader or is_org_admin):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "permission_denied", "message": "Only the uploader and organization owners or admins may delete attachments."}
        )

    try:
        validate_storage_configuration()
    except StorageError as exc:
        raise exc.to_http_exception() from exc

    target_key, target_legacy = resolve_attachment_storage(att)
    att_name = att.original_name or att.filename
    att_size = att.size_bytes
    workspace_id = ticket.project.organization_id
    project_obj = ticket.project
    tkt_id = ticket.id
    tkt_num = ticket.ticket_number
    await db.delete(att)

    audit_entry = AuditLog(
        organization_id=workspace_id,
        actor_id=current_user.id,
        action="ticket_attachment_deleted",
        details=json.dumps({
            "name": att_name,
            "size_bytes": att_size,
            "ticket_id": tkt_id,
            "ticket_number": tkt_num
        })
    )
    db.add(audit_entry)

    if not is_pending:
        act = TicketActivity(
            ticket_id=tkt_id,
            actor_id=current_user.id,
            action="attachment_deleted",
            old_value=att_name,
            new_value=None,
            created_at=datetime.now(timezone.utc)
        )
        db.add(act)
    await db.commit()

    if not is_pending:
        await broadcast_project_ws(
            db,
            project_obj,
            workspace_id,
            event_type="attachment_deleted",
            data={"ticket_id": tkt_id, "attachment_id": attachment_id},
            precomputed_user_ids=att_ws_users,
        )
        await broadcast_project_ws(
            db,
            project_obj,
            workspace_id,
            event_type="ticket_attachment_changed",
            data={"ticket_id": tkt_id, "action": "deleted", "attachment_id": attachment_id},
            precomputed_user_ids=att_ws_users,
        )

    try:
        await storage_service.delete(target_key, legacy_local_path=target_legacy)
    except StorageError as exc:
        raise_post_commit_cleanup_failure("Ticket attachment", attachment_id, exc)

    return {"success": True, "message": "Attachment deleted", "id": attachment_id}


# =========================================================================
# DEDICATED LIFECYCLE & MUTATION ENDPOINTS (Screens 66–68)
# =========================================================================

ALLOWED_LIFECYCLE_TRANSITIONS = {
    "open": {"in_progress", "wip"},
    "in_progress": {"on_hold", "passed"},
    "wip": {"on_hold", "passed"},
    "passed": {"in_progress", "wip"},
    "on_hold": {"in_progress", "wip"},
    "resolved": {"closed", "open"},
    "closed": {"open"},
}


@router.patch("/{ticket_id}/status", response_model=TicketRead, deprecated=True)
async def change_ticket_status(
    ticket_id: str,
    payload: TicketStatusChangeRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    DEPRECATED: Direct status patch endpoint. All lifecycle transitions should use
    the dedicated verified endpoints (/accept, /pass, /hold, /resume, /close, /reopen, /reassign).
    Retained with strict HTTP 409 guardrails.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="change ticket status")

    new_status = payload.status.lower().strip()
    valid_statuses = {"open", "in_progress", "wip", "passed", "on_hold", "resolved", "closed"}
    if new_status not in valid_statuses:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_status", "message": f"Invalid status '{payload.status}'. Allowed statuses: {', '.join(sorted(valid_statuses))}"}
        )

    if new_status == "resolved":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": "The 'resolved' status is no longer reachable by any transition."}
        )

    if new_status == "passed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "pass_endpoint_required", "message": "Tickets cannot be passed via direct status update. Use the /pass endpoint with a required message and target colleague."}
        )

    old_status = ticket.status.lower()
    if new_status != old_status:
        if old_status in ("in_progress", "wip") and new_status == "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "invalid_transition", "message": "Tickets in progress cannot be moved back to open."}
            )

        allowed = ALLOWED_LIFECYCLE_TRANSITIONS.get(old_status, set())
        if new_status not in allowed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "invalid_transition", "message": f"Invalid status transition from '{old_status}' to '{new_status}'."}
            )

        org_id = ticket.project.organization_id
        if new_status == "closed":
            allowed, denial_detail, _ = await check_verify_close_permission(db, current_user, ticket)
            if not allowed:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=denial_detail,
                )
            is_passed_to_verifier = (old_status == "passed" and ticket.assignee_id == current_user.id)
            is_verifier_in_progress = (old_status in ("in_progress", "wip") and ticket.assignee_id == current_user.id)
            is_resolved = (old_status == "resolved")
            if not (is_passed_to_verifier or is_verifier_in_progress or is_resolved):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "invalid_closing_state", "message": "Ticket can only be closed when it is passed to you, in progress and assigned to you, or resolved."}
                )

        if new_status == "open" and old_status in ("closed", "resolved"):
            allowed, denial_detail, _ = await check_ticket_creator_governance_permission(
                db, current_user, ticket, action_label="reopen"
            )
            if not allowed:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=denial_detail,
                )
            if not (payload.reason and payload.reason.strip()):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail={"code": "missing_reason", "message": "Reason is mandatory when reopening a ticket."}
                )

        if new_status == "on_hold":
            if ticket.assignee_id != current_user.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "not_assignee", "message": "Only the current assignee can place this ticket on hold."}
                )
            if not (payload.reason and payload.reason.strip()):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail={"code": "missing_reason", "message": "Reason is mandatory when placing a ticket on hold."}
                )

        if new_status in ("in_progress", "wip"):
            if (ticket.ack_status or "").lower() == "declined":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "invalid_transition", "message": "Declined ticket must be reassigned before it can be accepted."}
                )
            if old_status == "open":
                if ticket.assignee_id and ticket.assignee_id != current_user.id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={"code": "not_assignee", "message": "Only the assigned user can accept this ticket."}
                    )
            elif old_status in ("passed", "on_hold"):
                if ticket.assignee_id != current_user.id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={"code": "not_assignee", "message": "Only the assigned user can resume work on this ticket."}
                    )

        now = datetime.now(timezone.utc)
        note_parts = [new_status]
        if payload.reason:
            note_parts.append(f"Reason: {payload.reason.strip()}")
        if payload.follow_up_date:
            note_parts.append(f"Follow-up: {payload.follow_up_date.strip()}")
        if payload.remarks:
            note_parts.append(f"Remarks: {payload.remarks.strip()}")

        act = TicketActivity(
            ticket_id=ticket.id,
            actor_id=current_user.id,
            action="status_changed",
            old_value=old_status,
            new_value=" | ".join(note_parts),
            created_at=now,
        )
        db.add(act)
        if new_status == "closed":
            ticket.resolved_at = now
            ticket.paused_at = None
        elif new_status == "open" and old_status in ("closed", "resolved"):
            ticket.resolved_at = None
            ticket.paused_at = None
            ticket.sla_cycle_version = (ticket.sla_cycle_version or 1) + 1
        elif new_status == "on_hold":
            ticket.paused_at = now
        elif new_status in ("in_progress", "wip") and ticket.work_started_at is None:
            ticket.work_started_at = now
        ticket.status = new_status
        ticket.version = (ticket.version or 0) + 1
        ticket.updated_at = now
        await db.commit()
        if ticket.assignee_id:
            await _broadcast_mandatory_ack_sync(
                ticket.project.organization_id if ticket.project else current_user.organization_id,
                [ticket.assignee_id],
                action="status_changed",
                ticket_id=ticket.id,
                project_id=ticket.project_id,
            )

    # Return refreshed ticket
    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    workspace_id = out_obj.project.organization_id if out_obj.project else current_user.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )
    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.patch("/{ticket_id}/severity", response_model=TicketRead)
async def change_ticket_severity(
    ticket_id: str,
    payload: TicketSeverityChangeRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Screen 67A: Dedicated severity change endpoint.
    Validates canonical lowercase severities and logs operational reason in activity.
    """
    res = await db.execute(
        select(Ticket).options(selectinload(Ticket.project)).where(or_(Ticket.id == ticket_id, Ticket.ticket_number == ticket_id))
    )
    ticket = res.scalars().first()
    active_org_ids = get_authorized_org_ids_sync(current_user)
    if not ticket or not ticket.project or ticket.project.organization_id not in active_org_ids:
        raise HTTPException(status_code=404, detail="Ticket not found")

    gov_ctx = await _resolve_ticket_governance_context(db, current_user, ticket)
    if gov_ctx["is_restricted_denied"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "restricted_project_access_denied",
                "message": "You do not have permission to edit tickets in this restricted project.",
            },
        )
    await ensure_project_write_access(db, ticket.project, current_user, action_label="edit tickets")
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="edit this ticket")

    if (ticket.status or "").lower() == "closed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "ticket_closed", "message": "Cannot change severity of a closed ticket. Reopen it first."},
        )

    new_sev = payload.severity.lower().strip()
    valid_severities = {"blocker", "critical", "major", "minor"}
    if new_sev not in valid_severities:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid severity '{payload.severity}'. Allowed severities: {', '.join(sorted(valid_severities))}"
        )

    if not (payload.reason and payload.reason.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A justification reason is required when changing ticket severity."
        )

    old_sev = (ticket.severity or "").lower()
    if new_sev == old_sev:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "duplicate_severity", "message": "Ticket is already set to this severity."},
        )

    now = datetime.now(timezone.utc)
    clean_reason = payload.reason.strip()
    clean_notes = payload.operational_notes.strip() if payload.operational_notes and payload.operational_notes.strip() else None
    act_parts = [f"Severity changed to {new_sev}", f"Reason: {clean_reason}"]
    if clean_notes:
        act_parts.append(f"Notes: {clean_notes}")

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="severity_changed",
        old_value=old_sev,
        new_value=" | ".join(act_parts),
        created_at=now,
    )
    db.add(act)
    db.add(
        AuditLog(
            organization_id=ticket.project.organization_id,
            actor_id=current_user.id,
            action="ticket_severity_changed",
            details=json.dumps({
                "ticket_id": ticket.id,
                "ticket_number": ticket.ticket_number,
                "old_severity": old_sev,
                "new_severity": new_sev,
                "reason": clean_reason,
                "operational_notes": clean_notes,
                "sla_cycle_version": ticket.sla_cycle_version or 1,
            }),
        )
    )
    ticket.severity = new_sev
    ticket.updated_at = now
    await db.commit()
    if ticket.assignee_id:
        await _broadcast_mandatory_ack_sync(
            ticket.project.organization_id if ticket.project else current_user.organization_id,
            [ticket.assignee_id],
            action="severity_changed",
            ticket_id=ticket.id,
            project_id=ticket.project_id,
        )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    workspace_id = out_obj.project.organization_id if out_obj.project else current_user.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )
    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.patch("/{ticket_id}/assignee", response_model=TicketRead)
async def reassign_ticket(
    ticket_id: str,
    payload: TicketReassignRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Screen 67B: Dedicated reassignment endpoint.
    Strictly verifies assignee exists, is active, and is an authorized member
    of the ticket's project/organization.
    """
    res = await db.execute(
        select(Ticket).options(selectinload(Ticket.project)).where(or_(Ticket.id == ticket_id, Ticket.ticket_number == ticket_id))
    )
    ticket = res.scalars().first()
    active_org_ids = get_authorized_org_ids_sync(current_user)
    if not ticket or not ticket.project or ticket.project.organization_id not in active_org_ids:
        raise HTTPException(status_code=404, detail="Ticket not found")

    gov_ctx = await _resolve_ticket_governance_context(db, current_user, ticket)
    if gov_ctx["is_restricted_denied"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "restricted_project_access_denied",
                "message": "You do not have permission to edit tickets in this restricted project.",
            },
        )
    await ensure_project_write_access(db, ticket.project, current_user, action_label="reassign tickets")
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="reassign this ticket")

    allowed, denial_detail, _ = await check_ticket_creator_governance_permission(
        db, current_user, ticket, action_label="reassign"
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=denial_detail,
        )

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "reassign_endpoint_required", "message": "Direct assignee patching is deprecated. Reassigning a ticket must use the /reassign endpoint with required message and handoff tracking."}
    )

    new_assignee_id = payload.assignee_id
    assignee_name = "Unassigned"
    if new_assignee_id:
        u_res = await db.execute(
            select(User).where(
                User.id == new_assignee_id,
                User.organization_id == current_user.organization_id
            )
        )
        target_user = u_res.scalars().first()
        if not target_user:
            raise HTTPException(status_code=404, detail="Assignee user not found in your organization")
        if not target_user.is_active:
            raise HTTPException(status_code=400, detail="Cannot assign ticket to an inactive user account.")

        assignee_name = target_user.full_name or target_user.email

    now = datetime.now(timezone.utc)
    old_assignee = "unassigned"
    if ticket.assignee:
        old_assignee = ticket.assignee.display_name or ticket.assignee.full_name or "Unknown User"
    elif ticket.assignee_id:
        old_u = (await db.execute(select(User).where(User.id == ticket.assignee_id))).scalars().first()
        if old_u:
            old_assignee = old_u.display_name or old_u.full_name or "Unknown User"

    act_parts = [f"Reassigned to {assignee_name}"]
    if payload.reason:
        act_parts.append(f"Reason: {payload.reason.strip()}")
    if payload.handover_note:
        act_parts.append(f"Handover: {payload.handover_note.strip()}")

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="reassigned",
        old_value=old_assignee,
        new_value=" | ".join(act_parts),
        created_at=now,
    )
    db.add(act)
    ticket.assignee_id = new_assignee_id
    ticket.updated_at = now
    await db.commit()

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    workspace_id = out_obj.project.organization_id if out_obj.project else current_user.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )
    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.patch("/{ticket_id}/deadline", response_model=TicketRead)
async def change_ticket_deadline(
    ticket_id: str,
    payload: TicketDeadlineChangeRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Screen 68A: Dedicated deadline change endpoint.
    Validates deadline update and logs operational justification.
    """
    res = await db.execute(
        select(Ticket).options(selectinload(Ticket.project)).where(or_(Ticket.id == ticket_id, Ticket.ticket_number == ticket_id))
    )
    ticket = res.scalars().first()
    active_org_ids = get_authorized_org_ids_sync(current_user)
    if not ticket or not ticket.project or ticket.project.organization_id not in active_org_ids:
        raise HTTPException(status_code=404, detail="Ticket not found")

    gov_ctx = await _resolve_ticket_governance_context(db, current_user, ticket)
    if gov_ctx["is_restricted_denied"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "restricted_project_access_denied",
                "message": "You do not have permission to edit tickets in this restricted project.",
            },
        )
    await ensure_project_write_access(db, ticket.project, current_user, action_label="edit tickets")
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="edit this ticket")

    if not (payload.reason and payload.reason.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Reason is mandatory when modifying a ticket deadline."
        )

    now = datetime.now(timezone.utc)
    old_deadline_str = ticket.deadline.isoformat() if ticket.deadline else "None"
    new_deadline_str = payload.deadline.isoformat() if payload.deadline else "None"

    act_parts = [f"Deadline changed to {new_deadline_str}", f"Reason: {payload.reason.strip()}"]
    if payload.operational_remarks:
        act_parts.append(f"Remarks: {payload.operational_remarks.strip()}")

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="deadline_changed",
        old_value=old_deadline_str,
        new_value=" | ".join(act_parts),
        created_at=now,
    )
    db.add(act)
    if _as_utc(ticket.deadline) != _as_utc(payload.deadline):
        ticket.sla_cycle_version = (ticket.sla_cycle_version or 1) + 1
    ticket.deadline = payload.deadline
    ticket.updated_at = now
    await db.commit()
    if ticket.assignee_id:
        await _broadcast_mandatory_ack_sync(
            ticket.project.organization_id if ticket.project else current_user.organization_id,
            [ticket.assignee_id],
            action="deadline_changed",
            ticket_id=ticket.id,
            project_id=ticket.project_id,
        )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    workspace_id = out_obj.project.organization_id if out_obj.project else current_user.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )
    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



# =========================================================================
# DEDICATED LIFECYCLE TRANSITION ENDPOINTS (Task 5: Server-Side Enforcement)
# =========================================================================

@router.post("/{ticket_id}/accept", response_model=TicketRead)
async def accept_ticket(
    ticket_id: str,
    payload: Optional[TicketAcceptRequest] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Explicit assignment acknowledgment (independent of Start Work and First-Response SLA).
    - Records ack_status='accepted' and ack_at=now while preserving existing workflow status.
    - Open remains Open; Passed remains Passed; other non-terminal active statuses remain unchanged.
    - Allows an eligible contributor to claim an unassigned non-declined Open ticket (preserving Open).
    - Never transitions to In Progress and never satisfies first_response_at.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    old_status = (ticket.status or "open").lower()
    old_ack = (ticket.ack_status or "accepted").lower()

    if old_status in ("resolved", "closed"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": f"Cannot acknowledge ticket in '{ticket.status}' status."}
        )

    if old_ack == "declined" or (not ticket.assignee_id and ticket.declined_by_id is not None):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": "Declined ticket must be reassigned before it can be acknowledged."}
        )

    sender_id = None
    if old_status == "passed":
        h_res = await db.execute(
            select(TicketHandoff)
            .where(TicketHandoff.ticket_id == ticket.id)
            .order_by(desc(TicketHandoff.created_at))
        )
        latest_handoff = h_res.scalars().first()
        intended_recipient_id = latest_handoff.to_user_id if latest_handoff else ticket.assignee_id
        sender_id = latest_handoff.from_user_id if latest_handoff else None

        if not intended_recipient_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "no_handoff_recipient", "message": "No intended recipient found for this handoff."}
            )
        if current_user.id != intended_recipient_id:
            if sender_id and current_user.id == sender_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "sender_cannot_accept", "message": "You cannot acknowledge a ticket that you passed. The recipient must acknowledge it."}
                )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "not_handoff_recipient", "message": "Only the intended recipient of this handoff can acknowledge this ticket."}
            )

    if ticket.assignee_id and ticket.assignee_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "not_assignee", "message": "Only the assigned user can acknowledge this ticket."}
        )

    current_v = ticket.version or 0
    if payload and payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )
    if payload and payload.assignment_key is not None:
        expected_key = compute_ticket_assignment_key(ticket)
        if payload.assignment_key != expected_key:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "stale_assignment", "message": "Ticket assignment has changed since this alert was loaded. Please refresh and retry."}
            )

    claiming_unassigned_open = bool(old_status == "open" and not ticket.assignee_id)
    if not claiming_unassigned_open and old_ack != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "already_accepted", "message": "Ticket assignment has already been acknowledged. Use Start Work to begin work."}
        )

    if claiming_unassigned_open:
        await _verify_project_member(db, ticket.project, current_user.id)
    new_assignee_id = ticket.assignee_id or current_user.id

    new_v = current_v + 1
    now = datetime.now(timezone.utc)
    new_status = ticket.status  # Always preserve workflow status on acknowledgment
    assigner_id = ticket.assigned_by or sender_id or current_user.id
    assigned_at_val = ticket.assigned_at or now

    legacy_pending_snap = _capture_legacy_pending_snapshot(ticket)
    res_update = await db.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket.id,
            Ticket.version == ticket.version,
            Ticket.assignee_id == ticket.assignee_id,
            Ticket.ack_status == ticket.ack_status,
        )
        .values(
            status=new_status,
            assignee_id=new_assignee_id,
            ack_status="accepted",
            ack_at=now,
            assigned_at=assigned_at_val,
            assigned_by=assigner_id,
            ack_overdue_notified_at=None,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    if old_ack == "pending":
        await _close_pending_assignment_history_cycle(
            db,
            ticket,
            now=now,
            outcome="accepted",
            legacy_pending_snapshot=legacy_pending_snap,
        )
    elif claiming_unassigned_open:
        ack_min, ack_dl = await _resolve_ticket_ack_target(
            db, ticket, organization_id=ticket.project.organization_id, now=now
        )
        await _open_assignment_history_cycle(
            db,
            ticket=ticket,
            organization_id=ticket.project.organization_id,
            assignment_kind="claim",
            assignee_id=new_assignee_id,
            assigned_by_id=assigner_id,
            assignment_key=f"{ticket.id}:{new_assignee_id}:{assigned_at_val.isoformat()}",
            assigned_at=assigned_at_val,
            outcome="accepted",
            responded_at=now,
            ack_limit_minutes=ack_min,
            ack_deadline=ack_dl,
        )

    actor_name = current_user.display_name or current_user.full_name or current_user.email
    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="accepted",
        old_value=old_status,
        new_value=f"{new_status} (Assignment acknowledged by {actor_name})",
        created_at=now,
    )
    db.add(act)

    audit = AuditLog(
        organization_id=ticket.project.organization_id,
        actor_id=current_user.id,
        action="ticket_accepted",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "accept",
            "actor_id": current_user.id,
            "assignee_id": new_assignee_id,
            "old_status": old_status,
            "new_status": new_status,
        })
    )
    db.add(audit)

    notif_recipients = [ticket.assigned_by, sender_id, ticket.reporter_id]
    notif_recipients = [uid for uid in notif_recipients if uid and uid != current_user.id]

    ws_notif_events = create_in_app_notifications(
        db,
        organization_id=ticket.project.organization_id,
        recipient_ids=notif_recipients,
        notif_type="ticket_accepted",
        title="Assignment Acknowledged",
        body=f"{actor_name} acknowledged assignment of ticket {ticket.ticket_number}",
        actor_id=current_user.id,
        target_id=ticket.id,
        target_type="ticket",
        target_route=f"/workspace/tickets/{ticket.id}",
    )

    await db.commit()
    if ws_notif_events:
        await broadcast_notification_events(ws_notif_events)
    await _broadcast_mandatory_ack_sync(
        ticket.project.organization_id,
        [new_assignee_id],
        action="accepted",
        ticket_id=ticket.id,
        project_id=ticket.project_id,
    )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)
    workspace_id = ticket.project.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read


@router.post("/{ticket_id}/start-work", response_model=TicketRead)
async def start_work_ticket(
    ticket_id: str,
    payload: Optional[TicketStartWorkRequest] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Explicit Start Work transition (open | passed -> in_progress).
    - Requires prior assignment acknowledgment (409 TICKET_ACKNOWLEDGMENT_REQUIRED if pending).
    - Rejects declined tickets until reassigned.
    - Records immutable initial `work_started_at` timestamp.
    - Does NOT satisfy first_response_at.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="start work on this ticket")
    old_status = (ticket.status or "open").lower()
    old_ack = (ticket.ack_status or "accepted").lower()

    if old_ack == "declined" or (not ticket.assignee_id and ticket.declined_by_id is not None):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": "Declined ticket must be reassigned before work can begin."}
        )

    if old_status not in ("open", "passed"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": f"Cannot start work on ticket in '{ticket.status}' status. Only open or passed tickets can start work."}
        )

    sender_id = None
    if old_status == "passed":
        h_res = await db.execute(
            select(TicketHandoff)
            .where(TicketHandoff.ticket_id == ticket.id)
            .order_by(desc(TicketHandoff.created_at))
        )
        latest_handoff = h_res.scalars().first()
        intended_recipient_id = latest_handoff.to_user_id if latest_handoff else ticket.assignee_id
        sender_id = latest_handoff.from_user_id if latest_handoff else None
        if not intended_recipient_id or current_user.id != intended_recipient_id:
            if sender_id and current_user.id == sender_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "sender_cannot_accept", "message": "You passed this ticket. Only the recipient can start work on it."}
                )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "not_handoff_recipient", "message": "Only the intended recipient of this handoff can start work on this ticket."}
            )
    else:
        if not ticket.assignee_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "acknowledgment_required_to_start", "message": "Unassigned tickets must be claimed and acknowledged before starting work."}
            )
        if ticket.assignee_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "not_assignee", "message": "Only the assigned user can start work on this ticket."}
            )

    if old_ack != "accepted":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "acknowledgment_required_to_start", "message": "You must acknowledge this assignment before starting work."}
        )

    current_v = ticket.version or 0
    if payload and payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    new_v = current_v + 1
    now = datetime.now(timezone.utc)
    new_assignee_id = ticket.assignee_id
    work_started_val = ticket.work_started_at or now
    assigner_val = ticket.assigned_by or sender_id or current_user.id
    assigned_at_val = ticket.assigned_at or now
    ack_at_val = ticket.ack_at or now

    res_update = await db.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket.id,
            Ticket.version == ticket.version,
            Ticket.assignee_id == ticket.assignee_id,
            Ticket.ack_status == ticket.ack_status,
            Ticket.status == ticket.status,
        )
        .values(
            status="in_progress",
            assignee_id=new_assignee_id,
            ack_status="accepted",
            ack_at=ack_at_val,
            assigned_at=assigned_at_val,
            assigned_by=assigner_val,
            work_started_at=work_started_val,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    actor_name = current_user.display_name or current_user.full_name or current_user.email
    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="work_started",
        old_value=old_status,
        new_value=f"in_progress (Work started by {actor_name})",
        created_at=now,
    )
    db.add(act)

    audit = AuditLog(
        organization_id=ticket.project.organization_id,
        actor_id=current_user.id,
        action="ticket_work_started",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "start_work",
            "actor_id": current_user.id,
            "assignee_id": new_assignee_id,
            "old_status": old_status,
            "new_status": "in_progress",
            "work_started_at": work_started_val.isoformat(),
        })
    )
    db.add(audit)

    notif_recipients = [uid for uid in [ticket.reporter_id, ticket.assigned_by] if uid and uid != current_user.id]
    ws_notif_events = create_in_app_notifications(
        db,
        organization_id=ticket.project.organization_id,
        recipient_ids=notif_recipients,
        notif_type="ticket_status_changed",
        title="Work Started on Ticket",
        body=f"{actor_name} started work on ticket {ticket.ticket_number}",
        actor_id=current_user.id,
        target_id=ticket.id,
        target_type="ticket",
        target_route=f"/workspace/tickets/{ticket.id}",
    )

    await db.commit()
    if ws_notif_events:
        await broadcast_notification_events(ws_notif_events)

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)
    workspace_id = ticket.project.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read


@router.post("/{ticket_id}/decline", response_model=TicketRead)
async def decline_ticket(
    ticket_id: str,
    payload: TicketDeclineRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Decline a pending ticket assignment/handoff with a required reason (3-300 trimmed chars).
    - Removes the current assignee (`assignee_id = None`, awaiting reassignment).
    - Preserves the existing ticket workflow status (Open remains Open, Passed remains Passed).
    - Records declining member, reason, timestamp, assignment cycle outcome, handoff, activity & audit history.
    - Notifies assigner, responsible manager/team lead, or fallback org owner/admin via in-app + WS + non-blocking email.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    old_status = (ticket.status or "open").lower()
    old_ack = (ticket.ack_status or "accepted").lower()

    if old_ack == "declined" and ticket.declined_by_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "already_declined", "message": "Ticket acknowledgment has already been declined."}
        )

    if not ticket.assignee_id or ticket.assignee_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "not_assignee", "message": "Only the current assignee can decline this ticket."}
        )

    if old_status in ("closed", "resolved"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": f"Cannot decline ticket in '{ticket.status}' status."}
        )

    if old_ack == "accepted":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "already_accepted", "message": "Cannot decline a ticket after accepting it."}
        )

    if old_ack == "declined":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "already_declined", "message": "Ticket acknowledgment has already been declined."}
        )

    if old_ack != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": "Ticket assignment is not pending acknowledgment."}
        )

    current_v = ticket.version or 0
    if payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    if payload.assignment_key is not None:
        expected_key = compute_ticket_assignment_key(ticket)
        if payload.assignment_key != expected_key:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "stale_assignment", "message": "Ticket assignment has changed since this alert was loaded. Please refresh and retry."}
            )

    prev_assigner_id = ticket.assigned_by
    if not prev_assigner_id:
        h_res = await db.execute(
            select(TicketHandoff)
            .where(TicketHandoff.ticket_id == ticket.id)
            .order_by(desc(TicketHandoff.created_at))
        )
        latest_h = h_res.scalars().first()
        if latest_h and latest_h.from_user_id and latest_h.from_user_id != current_user.id:
            prev_assigner_id = latest_h.from_user_id

    if prev_assigner_id == current_user.id:
        prev_assigner_id = None

    new_status = ticket.status  # Preserve existing workflow status cleanly
    new_v = current_v + 1
    now = datetime.now(timezone.utc)
    escaped_reason = payload.reason
    plain_reason = html.unescape(escaped_reason)

    legacy_pending_snap = _capture_legacy_pending_snapshot(ticket)
    res_update = await db.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket.id,
            Ticket.version == ticket.version,
            Ticket.assignee_id == current_user.id,
            func.lower(Ticket.ack_status) == "pending",
        )
        .values(
            status=new_status,
            assignee_id=None,
            ack_status="declined",
            ack_at=now,
            declined_by_id=current_user.id,
            decline_reason=escaped_reason,
            ack_overdue_notified_at=None,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    await _close_pending_assignment_history_cycle(
        db,
        ticket,
        now=now,
        outcome="declined",
        decline_reason=escaped_reason,
        legacy_pending_snapshot=legacy_pending_snap,
    )

    actor_name = current_user.display_name or current_user.full_name or current_user.email
    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="declined",
        old_value=old_ack,
        new_value=f"Declined by {actor_name}: {escaped_reason}",
        created_at=now,
    )
    db.add(act)

    if prev_assigner_id:
        handoff = TicketHandoff(
            id=str(uuid.uuid4()),
            ticket_id=ticket.id,
            from_user_id=current_user.id,
            to_user_id=prev_assigner_id,
            message=escaped_reason,
            status_before=old_status,
            status_after=new_status,
            kind="decline",
            created_at=now,
        )
        db.add(handoff)

    org_id = ticket.project.organization_id
    recipient_ids = await _resolve_decline_notification_recipients(
        db, ticket, actor_id=current_user.id, prev_assigner_id=prev_assigner_id
    )

    audit = AuditLog(
        organization_id=org_id,
        actor_id=current_user.id,
        action="ticket_declined",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "decline",
            "actor_id": current_user.id,
            "notified_authority_ids": recipient_ids,
            "reason": escaped_reason,
        })
    )
    db.add(audit)

    ws_notif_events = []
    decline_email_recs: List[EmailRecipient] = []
    if recipient_ids:
        ws_notif_events = create_in_app_notifications(
            db,
            organization_id=org_id,
            recipient_ids=recipient_ids,
            notif_type="ticket_declined",
            title="Ticket Assignment Declined — Reassignment Required",
            body=f"{actor_name} declined ticket {ticket.ticket_number} ({ticket.title}): {plain_reason}. Reassignment required.",
            actor_id=current_user.id,
            target_id=ticket.id,
            target_type="ticket",
            target_route=f"/workspace/tickets/{ticket.id}",
        )
        decline_email_recs = await resolve_authorized_email_recipients(
            db,
            organization_id=org_id,
            recipient_ids=recipient_ids,
            event_key="ticket_declined",
            notif_type="ticket_declined",
            project=ticket.project,
            exclude_user_id=current_user.id,
        )

    await db.commit()
    if ws_notif_events:
        await broadcast_notification_events(ws_notif_events)
    if decline_email_recs:
        background_tasks.add_task(
            _deliver_ticket_decline_emails,
            ticket_id=ticket.id,
            ticket_number=ticket.ticket_number,
            title=ticket.title,
            severity=ticket.severity,
            project_name=ticket.project.name if ticket.project else "Workspace",
            actor_name=actor_name,
            decline_reason_plain=plain_reason,
            recipients=decline_email_recs,
        )
    await _broadcast_mandatory_ack_sync(
        org_id,
        [current_user.id, *recipient_ids],
        action="declined",
        ticket_id=ticket.id,
        project_id=ticket.project_id,
    )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)
    await broadcast_project_ws(
        db,
        out_obj.project,
        org_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )
    if prev_assigner_id:
        await broadcast_project_ws(
            db,
            out_obj.project,
            org_id,
            event_type="ticket_handoff",
            data={
                "ticket_id": ticket.id,
                "kind": "decline",
                "from_user_id": current_user.id,
                "to_user_id": prev_assigner_id,
                "status_before": old_status,
                "status_after": new_status,
            },
        )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.post("/{ticket_id}/pass", response_model=TicketRead)
async def pass_ticket(
    ticket_id: str,
    payload: TicketPassRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    2. in_progress -> passed:
       Only current assignee, to another active member of the same org (not themselves, not suspended),
       with a required message (10 to 1000 characters) and optional attachment ids.
       Target becomes assignee, ticket_handoffs row (kind 'pass') written, message posted as comment.
    """
    check_handoff_rate_limit(current_user.id)
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="pass this ticket")
    old_status = ticket.status.lower()

    if old_status not in ("in_progress", "wip"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": f"Cannot pass ticket in '{ticket.status}' status. Only tickets in progress can be passed."}
        )

    if ticket.assignee_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "not_assignee", "message": "Only the current assignee can pass this ticket."}
        )

    target_id = payload.to_user_id.strip()
    if target_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "cannot_pass_to_self", "message": "Cannot pass a ticket to yourself."}
        )

    org_id = ticket.project.organization_id
    target_res = await db.execute(
        select(User)
        .join(Membership, Membership.user_id == User.id)
        .where(
            User.id == target_id,
            Membership.organization_id == org_id,
        )
    )
    target_user = target_res.scalars().first()
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "invalid_target_user", "message": "Target user does not belong to this organization."}
        )
    if not target_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "target_user_inactive", "message": "Target user account is inactive."}
        )

    mem_res = await db.execute(
        select(Membership).where(
            Membership.user_id == target_id,
            Membership.organization_id == org_id,
        )
    )
    membership = mem_res.scalars().first()
    if not membership or (membership.status or "").lower() != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "target_user_suspended", "message": "Target user does not have active membership in this organization."}
        )

    await _verify_project_member(db, ticket.project, target_user.id)

    msg = (payload.message or "").strip()
    if len(msg) < 10 or len(msg) > 1000:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_message", "message": "Handoff message must be between 10 and 1000 characters."}
        )

    current_v = ticket.version or 0
    if payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    new_v = current_v + 1
    now = datetime.now(timezone.utc)

    legacy_pending_snap = _capture_legacy_pending_snapshot(ticket)
    res_update = await db.execute(
        update(Ticket)
        .where(Ticket.id == ticket.id, Ticket.version == ticket.version)
        .values(
            status="passed",
            assignee_id=target_user.id,
            ack_status="pending",
            assigned_at=now,
            assigned_by=current_user.id,
            ack_at=None,
            declined_by_id=None,
            decline_reason=None,
            ack_overdue_notified_at=None,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    await _close_pending_assignment_history_cycle(
        db,
        ticket,
        now=now,
        outcome="superseded",
        legacy_pending_snapshot=legacy_pending_snap,
    )
    ack_min_p, ack_dl_p = await _resolve_ticket_ack_target(
        db, ticket, organization_id=org_id, now=now
    )
    await _open_assignment_history_cycle(
        db,
        ticket=ticket,
        organization_id=org_id,
        assignment_kind="pass",
        assignee_id=target_user.id,
        assigned_by_id=current_user.id,
        assignment_key=f"{ticket.id}:{target_user.id}:{now.isoformat()}",
        assigned_at=now,
        outcome="pending",
        ack_limit_minutes=ack_min_p,
        ack_deadline=ack_dl_p,
    )

    handoff = TicketHandoff(
        id=str(uuid.uuid4()),
        ticket_id=ticket.id,
        from_user_id=current_user.id,
        to_user_id=target_user.id,
        message=msg,
        status_before=old_status,
        status_after="passed",
        kind="pass",
        created_at=now,
    )
    db.add(handoff)

    comment = TicketComment(
        id=str(uuid.uuid4()),
        ticket_id=ticket.id,
        author_id=current_user.id,
        content=msg,
        created_at=now,
    )
    db.add(comment)
    await db.flush()

    if payload.attachment_ids:
        verified_pass_atts = await _validate_and_link_ticket_comment_attachments(
            db,
            ticket,
            payload.attachment_ids,
            current_user,
            is_internal=False,
        )
        for att_obj in verified_pass_atts:
            att_obj.comment_id = comment.id
            att_obj.attachment_scope = "ticket_comment_public"

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="passed",
        old_value=old_status,
        new_value=f"passed to {target_user.full_name or target_user.email}: {msg[:80]}",
        created_at=now,
    )
    db.add(act)

    audit = AuditLog(
        organization_id=org_id,
        actor_id=current_user.id,
        action="ticket_passed",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "pass",
            "from_user_id": current_user.id,
            "to_user_id": target_user.id,
            "message": msg,
        })
    )
    db.add(audit)

    actor_name = current_user.display_name or current_user.full_name or current_user.email
    ws_notif_events = create_in_app_notifications(
        db,
        organization_id=org_id,
        recipient_ids=[target_user.id],
        notif_type="ticket_assigned",
        title="Ticket Passed to You",
        body=f"{actor_name} passed ticket {ticket.ticket_number} to you: {msg[:100]}",
        actor_id=current_user.id,
        target_id=ticket.id,
        target_type="ticket",
        target_route=f"/workspace/tickets/{ticket.id}",
    )

    pass_transition_email_recs: List[EmailRecipient] = []
    pass_body = f"{actor_name} passed ticket {ticket.ticket_number} to {target_user.full_name or target_user.email}: {msg[:100]}"
    if ticket.reporter_id and ticket.reporter_id not in (current_user.id, target_user.id):
        pass_transition_email_recs = await _send_transition_notifications(
            db=db,
            ticket=ticket,
            actor=current_user,
            action="passed",
            title="Ticket Passed",
            body=pass_body,
            recipient_ids=[ticket.reporter_id],
        )

    pass_assign_email_recs = await resolve_authorized_email_recipients(
        db,
        organization_id=org_id,
        recipient_ids=[target_user.id],
        event_key="ticket_assigned",
        notif_type="ticket_assigned",
        project=ticket.project,
        exclude_user_id=current_user.id,
    )

    await db.commit()
    if ws_notif_events:
        await broadcast_notification_events(ws_notif_events)
    if pass_assign_email_recs:
        await dispatch_assignment_emails(
            pass_assign_email_recs,
            entity_type="ticket",
            item_number=ticket.ticket_number,
            title=ticket.title,
            project_name=ticket.project.name if ticket.project else "Workspace",
            actor_name=actor_name,
            event_heading="Ticket Passed to You",
            summary_text=f"{actor_name} passed ticket {ticket.ticket_number} to you: {msg[:300]}",
            target_route=f"/workspace/tickets/{ticket.id}",
            action_label="Open & Acknowledge Ticket",
            priority_or_severity=ticket.severity,
            ack_required=True,
            due_label=ticket.deadline.isoformat() if ticket.deadline else None,
            event_tag="ticket_passed",
        )
    if pass_transition_email_recs:
        await dispatch_generic_notification_emails(
            pass_transition_email_recs,
            subject=f"[{ticket.ticket_number}] Ticket Passed: {ticket.title}",
            heading="Ticket Passed",
            summary_text=pass_body,
            target_route=f"/workspace/tickets/{ticket.id}",
            action_label="View Ticket",
            details=[("Ticket", f"{ticket.ticket_number} — {ticket.title}"), ("Project", ticket.project.name if ticket.project else "Workspace")],
            badge_text="Ticket Update",
            badge_tone="neutral",
            event_tag="ticket_status_transition",
        )
    await _broadcast_mandatory_ack_sync(
        org_id,
        [current_user.id, target_user.id],
        action="passed",
        ticket_id=ticket.id,
        project_id=ticket.project_id,
    )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    await broadcast_project_ws(
        db,
        out_obj.project,
        org_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )
    await broadcast_project_ws(
        db,
        out_obj.project,
        org_id,
        event_type="ticket_handoff",
        data={
            "ticket_id": ticket.id,
            "kind": "pass",
            "from_user_id": current_user.id,
            "to_user_id": target_user.id,
            "status_before": old_status,
            "status_after": "passed",
        },
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.post("/{ticket_id}/hold", response_model=TicketRead)
async def hold_ticket(
    ticket_id: str,
    payload: TicketHoldRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    4. in_progress -> on_hold:
       Only current assignee, with required reason.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="place this ticket on hold")
    old_status = ticket.status.lower()

    if old_status not in ("in_progress", "wip"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": f"Cannot place ticket in '{ticket.status}' status on hold. Only in-progress tickets can be placed on hold."}
        )

    if ticket.assignee_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "not_assignee", "message": "Only the current assignee can place this ticket on hold."}
        )

    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "missing_reason", "message": "A reason is required when placing a ticket on hold."}
        )

    current_v = ticket.version or 0
    if payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    new_v = current_v + 1
    now = datetime.now(timezone.utc)

    res_update = await db.execute(
        update(Ticket)
        .where(Ticket.id == ticket.id, Ticket.version == ticket.version)
        .values(
            status="on_hold",
            paused_at=now,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="placed_on_hold",
        old_value=old_status,
        new_value=f"on_hold (Reason: {reason})",
        created_at=now,
    )
    db.add(act)

    audit = AuditLog(
        organization_id=ticket.project.organization_id,
        actor_id=current_user.id,
        action="ticket_on_hold",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "hold",
            "reason": reason,
            "actor_id": current_user.id,
        })
    )
    db.add(audit)

    hold_body = f"Ticket {ticket.ticket_number} placed on hold: {reason}"
    hold_email_recs = await _send_transition_notifications(
        db=db,
        ticket=ticket,
        actor=current_user,
        action="hold",
        title="Ticket Placed on Hold",
        body=hold_body,
        recipient_ids=[ticket.reporter_id],
    )

    await db.commit()
    if hold_email_recs:
        await dispatch_generic_notification_emails(
            hold_email_recs,
            subject=f"[{ticket.ticket_number}] Ticket Placed on Hold",
            heading="Ticket Placed on Hold",
            summary_text=hold_body,
            target_route=f"/workspace/tickets/{ticket.id}",
            action_label="View Ticket",
            details=[("Ticket", f"{ticket.ticket_number} — {ticket.title}"), ("Status", "On Hold")],
            badge_text="On Hold",
            badge_tone="warning",
            event_tag="ticket_hold",
        )
    if ticket.assignee_id:
        await _broadcast_mandatory_ack_sync(
            ticket.project.organization_id,
            [ticket.assignee_id],
            action="hold",
            ticket_id=ticket.id,
            project_id=ticket.project_id,
        )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    workspace_id = ticket.project.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.post("/{ticket_id}/resume", response_model=TicketRead)
async def resume_ticket(
    ticket_id: str,
    payload: Optional[TicketResumeRequest] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    on_hold -> in_progress: only the assignee.
    (passed tickets must use /accept to ensure explicit acceptance by the recipient).
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="resume this ticket")
    old_status = ticket.status.lower()

    if old_status == "on_hold":
        if ticket.assignee_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "not_assignee", "message": f"Only the assigned user can resume work from {old_status}."}
            )
    elif old_status == "passed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": "Passed tickets cannot bypass acknowledgment via resume. Acknowledge the assignment and click Start Work."}
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_transition", "message": f"Cannot resume ticket in '{ticket.status}' status. Only on-hold tickets can be resumed."}
        )

    current_v = ticket.version or 0
    if payload and payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    new_v = current_v + 1
    now = datetime.now(timezone.utc)

    ws_setting_resume = await _load_org_workspace_setting(db, ticket.project.organization_id)
    proj_sla_res = await db.execute(
        select(ProjectSLAPolicy).where(ProjectSLAPolicy.project_id == ticket.project_id)
    )
    proj_sla_resume = proj_sla_res.scalars().first()
    policy_resume = resolve_effective_sla_policy_for_ticket(
        ticket,
        workspace_setting=ws_setting_resume,
        project_sla_policy=proj_sla_resume,
    )
    updated_deadline = ticket.deadline
    updated_response_deadline = ticket.response_deadline
    paused_working_sec = 0
    total_paused_accum = ticket.total_paused_seconds or 0

    if old_status == "on_hold" and policy_resume.pause_on_hold:
        hold_start = _as_utc(ticket.paused_at)
        if hold_start is None:
            acts_res = await db.execute(
                select(TicketActivity)
                .where(TicketActivity.ticket_id == ticket.id)
                .order_by(TicketActivity.created_at.asc())
            )
            acts_list = acts_res.scalars().all()
            lifecycle = extract_ticket_lifecycle_timestamps(ticket, activities=acts_list)
            hold_start = lifecycle.get("active_hold_start")

        if hold_start and now > hold_start:
            paused_working_sec = calculate_working_seconds_between(
                hold_start,
                now,
                sla_config=policy_resume,
                workspace_setting=ws_setting_resume,
            )
            if paused_working_sec > 0:
                total_paused_accum += paused_working_sec
                if ticket.deadline:
                    dl_utc = _as_utc(ticket.deadline)
                    if dl_utc and hold_start < dl_utc:
                        updated_deadline = add_working_seconds(
                            dl_utc,
                            paused_working_sec,
                            sla_config=policy_resume,
                            workspace_setting=ws_setting_resume,
                        )
                if ticket.response_deadline and ticket.first_response_at is None:
                    resp_dl_utc = _as_utc(ticket.response_deadline)
                    if resp_dl_utc and hold_start < resp_dl_utc:
                        updated_response_deadline = add_working_seconds(
                            resp_dl_utc,
                            paused_working_sec,
                            sla_config=policy_resume,
                            workspace_setting=ws_setting_resume,
                        )

    res_update = await db.execute(
        update(Ticket)
        .where(Ticket.id == ticket.id, Ticket.version == ticket.version)
        .values(
            status="in_progress",
            deadline=updated_deadline,
            response_deadline=updated_response_deadline,
            paused_at=None,
            total_paused_seconds=total_paused_accum,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    act_new_val = "in_progress"
    if paused_working_sec > 0 and updated_deadline:
        act_new_val = f"in_progress (SLA deadline extended +{paused_working_sec // 60}m for hold)"

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="resumed",
        old_value=old_status,
        new_value=act_new_val,
        created_at=now,
    )
    db.add(act)

    audit = AuditLog(
        organization_id=ticket.project.organization_id,
        actor_id=current_user.id,
        action="ticket_resumed",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "resume",
            "old_status": old_status,
            "new_status": "in_progress",
            "actor_id": current_user.id,
        })
    )
    db.add(audit)

    resume_body = f"{current_user.full_name or current_user.email} resumed ticket {ticket.ticket_number}"
    resume_email_recs = await _send_transition_notifications(
        db=db,
        ticket=ticket,
        actor=current_user,
        action="resumed",
        title="Ticket Resumed",
        body=resume_body,
        recipient_ids=[ticket.reporter_id],
    )

    await db.commit()
    if resume_email_recs:
        await dispatch_generic_notification_emails(
            resume_email_recs,
            subject=f"[{ticket.ticket_number}] Ticket Resumed",
            heading="Ticket Resumed",
            summary_text=resume_body,
            target_route=f"/workspace/tickets/{ticket.id}",
            action_label="View Ticket",
            details=[("Ticket", f"{ticket.ticket_number} — {ticket.title}"), ("Status", "In Progress")],
            badge_text="Resumed",
            badge_tone="primary",
            event_tag="ticket_resumed",
        )
    if ticket.assignee_id:
        await _broadcast_mandatory_ack_sync(
            ticket.project.organization_id,
            [ticket.assignee_id],
            action="resumed",
            ticket_id=ticket.id,
            project_id=ticket.project_id,
        )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    workspace_id = ticket.project.organization_id
    await broadcast_project_ws(
        db,
        out_obj.project,
        workspace_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.post("/{ticket_id}/close", response_model=TicketRead)
async def close_ticket(
    ticket_id: str,
    payload: Optional[TicketCloseRequest] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    5. CLOSING / VERIFY & CLOSE:
       Authorized for organization Owner, Manager, and Team Lead within project scope, and only when:
       (a) ticket is currently passed to the verifier (status passed and verifier is assignee), or
       (b) verifier is the assignee in in_progress / wip.
       (7) If status is 'resolved', authorized Owner, Manager, or Team Lead can close.
       Closing from any other state or by unauthorized users returns 409 or 403 with clear message.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=False)
    org_id = ticket.project.organization_id

    allowed, denial_detail, reviewer_label = await check_verify_close_permission(db, current_user, ticket)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=denial_detail,
        )
    await ensure_project_write_access(db, ticket.project, current_user, action_label="close tickets")
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="close this ticket")

    old_status = ticket.status.lower()
    is_passed_to_verifier = (old_status == "passed" and ticket.assignee_id == current_user.id)
    is_active_in_progress = (old_status in ("in_progress", "wip") and ticket.assignee_id == current_user.id)
    is_resolved = (old_status == "resolved")

    if not (is_passed_to_verifier or is_active_in_progress or is_resolved):
        if old_status in ("in_progress", "wip") and ticket.assignee_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "owner_not_assignee", "message": "You can only close in-progress tickets if assigned to you."}
            )
        elif old_status == "open":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "invalid_closing_state", "message": "Cannot close an open ticket. Ticket must be in progress or passed to an authorized reviewer before closing."}
            )
        elif old_status == "passed" and ticket.assignee_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "not_passed_to_owner", "message": "You can only close a passed ticket if it is currently passed to you."}
            )
        elif old_status == "closed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "already_closed", "message": "Ticket is already closed."}
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "invalid_closing_state", "message": f"Cannot close ticket in '{ticket.status}' status."}
            )

    current_v = ticket.version or 0
    if payload and payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    close_msg = ""
    if payload:
        close_msg = (payload.message or payload.resolution_summary or "").strip()
    if not close_msg:
        close_msg = f"Closed by {reviewer_label}"

    new_v = current_v + 1
    now = datetime.now(timezone.utc)

    res_update = await db.execute(
        update(Ticket)
        .where(Ticket.id == ticket.id, Ticket.version == ticket.version)
        .values(
            status="closed",
            resolved_at=now,
            paused_at=None,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="closed",
        old_value=old_status,
        new_value=f"closed: {close_msg}",
        created_at=now,
    )
    db.add(act)

    audit = AuditLog(
        organization_id=org_id,
        actor_id=current_user.id,
        action="ticket_closed",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "close",
            "old_status": old_status,
            "new_status": "closed",
            "reason": close_msg,
            "actor_id": current_user.id,
        })
    )
    db.add(audit)

    close_body = f"Ticket {ticket.ticket_number} was closed: {close_msg}"
    close_email_recs = await _send_transition_notifications(
        db=db,
        ticket=ticket,
        actor=current_user,
        action="closed",
        title="Ticket Closed",
        body=close_body,
        recipient_ids=[ticket.reporter_id, ticket.assignee_id],
    )

    await db.commit()
    if close_email_recs:
        await dispatch_generic_notification_emails(
            close_email_recs,
            subject=f"[{ticket.ticket_number}] Ticket Closed",
            heading="Ticket Closed",
            summary_text=close_body,
            target_route=f"/workspace/tickets/{ticket.id}",
            action_label="View Ticket",
            details=[("Ticket", f"{ticket.ticket_number} — {ticket.title}"), ("Status", "Closed")],
            badge_text="Closed",
            badge_tone="success",
            event_tag="ticket_closed",
        )
    if ticket.assignee_id:
        await _broadcast_mandatory_ack_sync(
            org_id,
            [ticket.assignee_id],
            action="closed",
            ticket_id=ticket.id,
            project_id=ticket.project_id,
        )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    await broadcast_project_ws(
        db,
        out_obj.project,
        org_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = True
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.post("/{ticket_id}/reopen", response_model=TicketRead)
async def reopen_ticket(
    ticket_id: str,
    payload: TicketReopenRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    5. The organization owner, or the manager or team lead who created this ticket,
       may reopen (closed/resolved -> open) with a required message.
    """
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    org_id = ticket.project.organization_id

    allowed, denial_detail, actor_role_label = await check_ticket_creator_governance_permission(
        db, current_user, ticket, action_label="reopen"
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=denial_detail,
        )
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="reopen this ticket")

    old_status = ticket.status.lower()
    if old_status not in ("closed", "resolved"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "invalid_reopen_state", "message": f"Cannot reopen ticket in '{ticket.status}' status. Only closed or resolved tickets can be reopened."}
        )

    reopen_msg = (payload.message or payload.reason or payload.classification or "").strip()
    if not reopen_msg:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "missing_message", "message": "A message or reason is required to reopen a ticket."}
        )

    current_v = ticket.version or 0
    if payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    new_v = current_v + 1
    now = datetime.now(timezone.utc)

    new_cycle = (ticket.sla_cycle_version or 1) + 1
    res_update = await db.execute(
        update(Ticket)
        .where(Ticket.id == ticket.id, Ticket.version == ticket.version)
        .values(
            status="open",
            resolved_at=None,
            paused_at=None,
            sla_cycle_version=new_cycle,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="reopened",
        old_value=old_status,
        new_value=f"open (Reason: {reopen_msg})",
        created_at=now,
    )
    db.add(act)

    audit = AuditLog(
        organization_id=org_id,
        actor_id=current_user.id,
        action="ticket_reopened",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "reopen",
            "old_status": old_status,
            "new_status": "open",
            "reason": reopen_msg,
            "actor_id": current_user.id,
        })
    )
    db.add(audit)

    reopen_actor_role = "owner" if actor_role_label == "organization owner" else actor_role_label
    reopen_body = f"Ticket {ticket.ticket_number} was reopened by {reopen_actor_role}: {reopen_msg}"
    reopen_email_recs = await _send_transition_notifications(
        db=db,
        ticket=ticket,
        actor=current_user,
        action="reopened",
        title="Ticket Reopened",
        body=reopen_body,
        recipient_ids=[ticket.reporter_id, ticket.assignee_id],
    )

    await db.commit()
    if reopen_email_recs:
        await dispatch_generic_notification_emails(
            reopen_email_recs,
            subject=f"[{ticket.ticket_number}] Ticket Reopened",
            heading="Ticket Reopened",
            summary_text=reopen_body,
            target_route=f"/workspace/tickets/{ticket.id}",
            action_label="View Ticket",
            details=[("Ticket", f"{ticket.ticket_number} — {ticket.title}"), ("Status", "Open")],
            badge_text="Reopened",
            badge_tone="warning",
            event_tag="ticket_reopened",
        )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    await broadcast_project_ws(
        db,
        out_obj.project,
        org_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read



@router.post("/{ticket_id}/reassign", response_model=TicketRead)
async def reassign_ticket_endpoint(
    ticket_id: str,
    payload: TicketOwnerReassignRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    6. GOVERNANCE REASSIGN:
       The organization owner, the manager or team lead who created this ticket, or
       an authorized manager/lead/project lead on a declined ticket awaiting reassignment
       can assign/reassign any non-closed ticket to another active eligible member,
       with a REQUIRED message (10 to 1000 characters).
       Preserves 'open'/'passed' ticket status and existing SLA timers while opening a new
       pending acknowledgment cycle for non-self reassignments.
    """
    check_handoff_rate_limit(current_user.id)
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, require_write=True)
    org_id = ticket.project.organization_id

    allowed, denial_detail, actor_role_label = await check_ticket_creator_governance_permission(
        db,
        current_user,
        ticket,
        action_label="reassign",
        allow_manager_or_lead_on_declined=True,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=denial_detail,
        )
    ensure_ticket_acknowledged_for_mutation(ticket, current_user, action_label="reassign this ticket")

    old_status = ticket.status.lower()
    if old_status == "closed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "ticket_closed", "message": "Cannot reassign a closed ticket."}
        )

    target_id = payload.assignee_id.strip()
    target_res = await db.execute(
        select(User)
        .join(Membership, Membership.user_id == User.id)
        .where(
            User.id == target_id,
            Membership.organization_id == org_id,
        )
    )
    target_user = target_res.scalars().first()
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "invalid_target_user", "message": "Target user does not belong to this organization."}
        )
    if not target_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "target_user_inactive", "message": "Target user account is inactive."}
        )

    mem_res = await db.execute(
        select(Membership).where(
            Membership.user_id == target_id,
            Membership.organization_id == org_id,
        )
    )
    membership = mem_res.scalars().first()
    if not membership or (membership.status or "").lower() != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "target_user_suspended", "message": "Target user does not have active membership in this organization."}
        )

    await _verify_project_member(db, ticket.project, target_user.id)

    if await is_effective_project_viewer(db, ticket.project, target_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "target_user_viewer", "message": "Cannot reassign a ticket to a read-only viewer."},
        )

    if ticket.assignee_id and target_user.id == ticket.assignee_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "duplicate_reassignment", "message": "Ticket is already assigned to this member."},
        )

    msg = (payload.message or payload.reason or "").strip()
    if len(msg) < 10 or len(msg) > 1000:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_message", "message": "Reassignment message must be between 10 and 1000 characters."}
        )

    current_v = ticket.version or 0
    if payload.version is not None and payload.version != current_v:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    prev_holder_id = ticket.assignee_id
    prev_declined_id = ticket.declined_by_id
    new_v = current_v + 1
    now = datetime.now(timezone.utc)
    is_self_assign = target_user.id == current_user.id
    if old_status in ("open", "passed"):
        next_status = old_status
    else:
        next_status = "in_progress" if is_self_assign else "passed"
    next_ack_status = "accepted" if is_self_assign else "pending"
    next_ack_at = now if is_self_assign else None
    next_work_started_at = ticket.work_started_at
    if next_status == "in_progress" and next_work_started_at is None:
        next_work_started_at = now

    updated_deadline = ticket.deadline
    updated_response_deadline = ticket.response_deadline
    total_paused_accum = ticket.total_paused_seconds or 0
    if old_status == "on_hold":
        ws_setting_r = await _load_org_workspace_setting(db, org_id)
        proj_sla_r = (
            await db.execute(select(ProjectSLAPolicy).where(ProjectSLAPolicy.project_id == ticket.project_id))
        ).scalars().first()
        policy_r = resolve_effective_sla_policy_for_ticket(
            ticket,
            workspace_setting=ws_setting_r,
            project_sla_policy=proj_sla_r,
        )
        hold_start = _as_utc(ticket.paused_at)
        if policy_r.pause_on_hold and hold_start and now > hold_start:
            paused_working_sec = calculate_working_seconds_between(
                hold_start, now, sla_config=policy_r, workspace_setting=ws_setting_r
            )
            if paused_working_sec > 0:
                total_paused_accum += paused_working_sec
                if ticket.deadline:
                    dl_utc = _as_utc(ticket.deadline)
                    if dl_utc and hold_start < dl_utc:
                        updated_deadline = add_working_seconds(
                            dl_utc, paused_working_sec, sla_config=policy_r, workspace_setting=ws_setting_r
                        )
                if ticket.response_deadline and ticket.first_response_at is None:
                    resp_dl_utc = _as_utc(ticket.response_deadline)
                    if resp_dl_utc and hold_start < resp_dl_utc:
                        updated_response_deadline = add_working_seconds(
                            resp_dl_utc, paused_working_sec, sla_config=policy_r, workspace_setting=ws_setting_r
                        )

    legacy_pending_snap = _capture_legacy_pending_snapshot(ticket)
    res_update = await db.execute(
        update(Ticket)
        .where(Ticket.id == ticket.id, Ticket.version == ticket.version)
        .values(
            status=next_status,
            assignee_id=target_user.id,
            declined_by_id=None,
            ack_status=next_ack_status,
            assigned_at=now,
            assigned_by=current_user.id,
            ack_at=next_ack_at,
            work_started_at=next_work_started_at,
            decline_reason=None,
            ack_overdue_notified_at=None,
            paused_at=None,
            total_paused_seconds=total_paused_accum,
            deadline=updated_deadline,
            response_deadline=updated_response_deadline,
            version=new_v,
            updated_at=now,
        )
    )
    if res_update.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "concurrency_conflict", "message": "Ticket has been modified by another concurrent action. Please refresh and retry."}
        )

    await _close_pending_assignment_history_cycle(
        db,
        ticket,
        now=now,
        outcome="superseded",
        legacy_pending_snapshot=legacy_pending_snap,
    )
    from types import SimpleNamespace
    next_assignment_key = compute_ticket_assignment_key(
        SimpleNamespace(
            id=ticket.id,
            assignee_id=target_user.id,
            assigned_at=now,
            created_at=ticket.created_at,
            version=new_v,
        )
    )
    ack_min, ack_dl = await _resolve_ticket_ack_target(
        db, ticket, organization_id=org_id, now=now
    )
    await _open_assignment_history_cycle(
        db,
        ticket=ticket,
        organization_id=org_id,
        assignment_kind="self_assign" if is_self_assign else "reassign",
        assignee_id=target_user.id,
        assigned_by_id=current_user.id,
        assignment_key=next_assignment_key,
        assigned_at=now,
        outcome=next_ack_status,
        responded_at=next_ack_at,
        ack_limit_minutes=ack_min,
        ack_deadline=ack_dl,
    )

    handoff = TicketHandoff(
        id=str(uuid.uuid4()),
        ticket_id=ticket.id,
        from_user_id=current_user.id,
        to_user_id=target_user.id,
        message=msg,
        status_before=old_status,
        status_after=next_status,
        kind="reassign",
        created_at=now,
    )
    db.add(handoff)

    comment = TicketComment(
        id=str(uuid.uuid4()),
        ticket_id=ticket.id,
        author_id=current_user.id,
        content=msg,
        created_at=now,
    )
    db.add(comment)
    await db.flush()

    if payload.attachment_ids:
        verified_reassign_atts = await _validate_and_link_ticket_comment_attachments(
            db,
            ticket,
            payload.attachment_ids,
            current_user,
            is_internal=False,
        )
        for att_obj in verified_reassign_atts:
            att_obj.comment_id = comment.id
            att_obj.attachment_scope = "ticket_comment_public"

    act = TicketActivity(
        ticket_id=ticket.id,
        actor_id=current_user.id,
        action="owner_reassigned",
        old_value=old_status,
        new_value=f"Reassigned to {target_user.full_name or target_user.email}: {msg[:80]}",
        created_at=now,
    )
    db.add(act)

    audit = AuditLog(
        organization_id=org_id,
        actor_id=current_user.id,
        action="ticket_reassigned",
        details=json.dumps({
            "ticket_id": ticket.id,
            "ticket_number": ticket.ticket_number,
            "kind": "reassign",
            "from_user_id": current_user.id,
            "prev_holder_id": prev_holder_id,
            "to_user_id": target_user.id,
            "message": msg,
        })
    )
    db.add(audit)

    ws_notif_events = []
    if not is_self_assign:
        actor_name = current_user.display_name or current_user.full_name or current_user.email
        ws_notif_events = create_in_app_notifications(
            db,
            organization_id=org_id,
            recipient_ids=[target_user.id],
            notif_type="ticket_assigned",
            title="Ticket Reassigned to You",
            body=f"{actor_name} reassigned ticket {ticket.ticket_number} to you: {msg[:100]}",
            actor_id=current_user.id,
            target_id=ticket.id,
            target_type="ticket",
            target_route=f"/workspace/tickets/{ticket.id}",
        )

    reassign_actor_title = "Owner" if actor_role_label == "organization owner" else actor_role_label.title()
    other_recipients = [uid for uid in [prev_holder_id, ticket.reporter_id] if uid and uid not in (current_user.id, target_user.id)]
    reassign_other_body = f"{reassign_actor_title} reassigned ticket {ticket.ticket_number} to {target_user.full_name or target_user.email}: {msg[:100]}"
    reassign_other_email_recs: List[EmailRecipient] = []
    if other_recipients:
        reassign_other_email_recs = await _send_transition_notifications(
            db=db,
            ticket=ticket,
            actor=current_user,
            action="reassigned",
            title="Ticket Reassigned",
            body=reassign_other_body,
            recipient_ids=other_recipients,
        )

    reassign_target_email_recs: List[EmailRecipient] = []
    if not is_self_assign:
        reassign_target_email_recs = await resolve_authorized_email_recipients(
            db,
            organization_id=org_id,
            recipient_ids=[target_user.id],
            event_key="ticket_assigned",
            notif_type="ticket_assigned",
            project=ticket.project,
            exclude_user_id=current_user.id,
        )

    await db.commit()
    if ws_notif_events:
        await broadcast_notification_events(ws_notif_events)
    if reassign_target_email_recs or reassign_other_email_recs:
        actor_display = current_user.display_name or current_user.full_name or current_user.email
        background_tasks.add_task(
            _deliver_ticket_reassign_emails,
            ticket_id=ticket.id,
            ticket_number=ticket.ticket_number,
            title=ticket.title,
            severity=ticket.severity,
            project_name=ticket.project.name if ticket.project else "Workspace",
            actor_name=actor_display,
            reassign_actor_title=reassign_actor_title,
            msg=msg,
            due_label=ticket.deadline.isoformat() if ticket.deadline else None,
            target_email_recs=reassign_target_email_recs,
            other_email_recs=reassign_other_email_recs,
            other_body=reassign_other_body,
        )
    await _broadcast_mandatory_ack_sync(
        org_id,
        [prev_holder_id, prev_declined_id, None if is_self_assign else target_user.id],
        action="reassigned",
        ticket_id=ticket.id,
        project_id=ticket.project_id,
    )

    out_obj = await _load_ticket_detail_for_response(db, ticket.id)

    await broadcast_project_ws(
        db,
        out_obj.project,
        org_id,
        event_type="ticket_updated",
        data={"ticket": (await _build_ticket_read_with_sla(db, out_obj)).model_dump(mode="json")},
    )
    await broadcast_project_ws(
        db,
        out_obj.project,
        org_id,
        event_type="ticket_handoff",
        data={
            "ticket_id": ticket.id,
            "kind": "reassign",
            "from_user_id": current_user.id,
            "to_user_id": target_user.id,
            "status_before": old_status,
            "status_after": next_status,
        },
    )

    out_read = await _build_ticket_read_with_sla(db, out_obj, current_user=current_user)
    out_read.can_verify_close = await can_verify_close_ticket(db, current_user, out_obj)
    out_read.can_manage_ticket = await can_manage_ticket(db, current_user, out_obj)
    return out_read


@router.get("/{ticket_id}/handoffs", response_model=List[TicketHandoffRead])
async def list_ticket_handoffs(
    ticket_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """List all handoff records for this ticket with attached messages and files."""
    ticket = await _get_authorized_ticket(ticket_id, current_user, db, load_relations=False)

    res = await db.execute(
        select(TicketHandoff)
        .options(
            joinedload(TicketHandoff.from_user),
            joinedload(TicketHandoff.to_user),
        )
        .where(TicketHandoff.ticket_id == ticket.id)
        .order_by(desc(TicketHandoff.created_at))
    )
    handoffs = res.unique().scalars().all()

    comments: List[TicketComment] = []
    if handoffs:
        comments_res = await db.execute(
            select(TicketComment)
            .options(
                selectinload(TicketComment.attachments).joinedload(TicketAttachment.uploader)
            )
            .where(TicketComment.ticket_id == ticket.id)
        )
        comments = comments_res.unique().scalars().all()

    results = []
    for h in handoffs:
        matched_atts = []
        for c in comments:
            if c.author_id == h.from_user_id and c.content == h.message:
                matched_atts = c.attachments
                break

        results.append(
            TicketHandoffRead(
                id=h.id,
                ticket_id=h.ticket_id,
                from_user_id=h.from_user_id,
                to_user_id=h.to_user_id,
                from_user=UserRead.model_validate(h.from_user) if h.from_user else None,
                to_user=UserRead.model_validate(h.to_user) if h.to_user else None,
                message=h.message,
                status_before=h.status_before,
                status_after=h.status_after,
                kind=h.kind or "pass",
                created_at=h.created_at,
                attachments=[TicketAttachmentRead.model_validate(a) for a in matched_atts],
            )
        )
    return results


