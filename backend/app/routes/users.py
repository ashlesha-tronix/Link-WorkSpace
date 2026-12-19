import html
import os
import io
import uuid
import hmac
import hashlib
import logging
import secrets
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status, UploadFile, File, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import select, func, or_, and_, update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import settings
from backend.app.utils.db_errors import is_unique_constraint_violation
from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user, get_current_user_id, require_roles, oauth2_scheme
from backend.app.core.security import decode_jwt_token, verify_password, get_password_hash, generate_opaque_token, hash_token_sha256
from backend.app.services.auth_sessions import clear_auth_cookies, is_auth_session_active, revoke_all_user_sessions
from backend.app.services.legal_service import get_user_legal_status
from backend.app.services.email_service import email_service, validate_brevo_config
from backend.app.services.email_templates import render_invitation_email
from backend.app.services.storage_service import (
    StorageError,
    build_avatar_key,
    build_avatar_prefix,
    build_binary_response,
    raise_post_commit_cleanup_failure,
    storage_service,
    validate_storage_configuration,
)
from backend.app.models import (
    AuditLog, User, Ticket, Task, ProjectMember, Project, UserInvitation,
    ProjectActivity, Organization, RCARecord, Membership, WorkspaceSetting
)
from backend.app.schemas import (
    UserRead, UserUpdateProfile, UserChangePassword, UserInviteRequest, UserUpdateRole,
    UserAppearanceUpdate,
    OperationalVelocity, ActiveOperationalQueue, QueueItem, OrganizationSummary, UserMembershipRead
)
from backend.app.core.websockets import ws_manager
from backend.app.services.membership_auth import (
    get_loaded_memberships_sync,
    normalize_org_role,
    resolve_user_membership_context,
)
from backend.app.services.project_auth import get_accessible_project_ids
from backend.app.utils.address_builder import (
    generate_avatar_signed_url,
    verify_avatar_signature,
    build_public_url,
    generate_org_logo_signed_url,
    refresh_avatar_url,
)
from backend.app.utils.email_validation import normalize_email_for_lookup
from backend.app.utils.image_validation import validate_image_signature
from backend.app.utils.user_prefs import (
    extract_user_bio,
    merge_user_bio,
    extract_user_appearance,
    merge_user_appearance,
    resolve_effective_appearance,
)
from backend.app.services.workforce import (
    get_organization_workforce_data,
    compute_user_presence,
    is_member_available,
    normalize_department,
    compute_team_capacity,
    DEFAULT_CAPACITY_THRESHOLD,
    PER_MEMBER_CAPACITY,
)

logger = logging.getLogger("tronix.users")

router = APIRouter()

AVATARS_DIR = os.path.abspath(os.path.join(settings.UPLOAD_DIR, "avatars"))


async def delete_user_avatar_file(user_id: str, exclude_key: Optional[str] = None) -> None:
    """Delete avatar objects in configured storage (and any legacy local files) for user_id."""
    await storage_service.delete_prefix(
        build_avatar_prefix(user_id),
        exclude_key=exclude_key,
        legacy_dir=AVATARS_DIR,
        legacy_prefix=f"avatar_{user_id}_",
    )




async def build_user_profile_response(user: User, db: AsyncSession) -> UserRead:
    """Build complete user profile response with real scoped operational velocity and queue items."""
    now = datetime.now(timezone.utc)
    quarter = (now.month - 1) // 3 + 1
    quarter_label = f"Q{quarter} {now.year}"
    quarter_start = datetime(now.year, 3 * quarter - 2, 1, tzinfo=timezone.utc)

    auth_ctx = await resolve_user_membership_context(user, db=db, check_pending_invite=True)
    effective_org_id = auth_ctx.organization_id if auth_ctx.authorized else None
    effective_role = auth_ctx.role if auth_ctx.authorized else "member"

    # 1. Organization info
    org_summary = None
    if effective_org_id:
        org_res = await db.execute(select(Organization).where(Organization.id == effective_org_id))
        org = org_res.scalars().first()
        if org:
            org_summary = OrganizationSummary(
                id=org.id,
                name=org.name,
                slug=getattr(org, "slug", None),
                logo_path=generate_org_logo_signed_url(org.id) if getattr(org, "logo_path", None) else None,
                plan=getattr(org, "plan", None),
                industry=getattr(org, "industry", None),
                industry_other=getattr(org, "industry_other", None),
            )

    # 1b. Active Memberships
    user_memberships = [
        UserMembershipRead(
            id=org_item["id"],
            name=org_item["name"],
            role=org_item["role"],
            plan=org_item.get("plan"),
        )
        for org_item in auth_ctx.active_organizations
    ]
    org_required = not auth_ctx.authorized

    accessible_project_ids = (
        await get_accessible_project_ids(
            db,
            user,
            organization_id=effective_org_id,
            allow_org_admin=False,
        )
        if effective_org_id
        else []
    )

    # 2. Operational Velocity (assigned or resolved by user in current quarter within authorized org & accessible projects)
    if effective_org_id and accessible_project_ids:
        tk_res = await db.execute(
            select(Ticket)
            .join(Project, Ticket.project_id == Project.id)
            .where(
                Ticket.assignee_id == user.id,
                Project.organization_id == effective_org_id,
                Ticket.project_id.in_(accessible_project_ids),
            )
        )
        user_tickets = tk_res.scalars().all()
    else:
        user_tickets = []

    # Resolved in current quarter
    resolved_in_q = [
        t for t in user_tickets
        if (t.status or "").lower() in ("resolved", "closed")
        and t.updated_at
        and (t.updated_at if t.updated_at.tzinfo else t.updated_at.replace(tzinfo=timezone.utc)) >= quarter_start
    ]

    # SLA adherence in current quarter
    tickets_with_deadline_in_q = [t for t in resolved_in_q if t.deadline]
    if tickets_with_deadline_in_q:
        met_count = 0
        for t in tickets_with_deadline_in_q:
            t_updated = t.updated_at if t.updated_at.tzinfo else t.updated_at.replace(tzinfo=timezone.utc)
            t_deadline = t.deadline if t.deadline.tzinfo else t.deadline.replace(tzinfo=timezone.utc)
            if t_updated <= t_deadline:
                met_count += 1
        sla_adherence = round((met_count / len(tickets_with_deadline_in_q)) * 100, 1)
    else:
        sla_adherence = None

    # MTTR in current quarter
    if resolved_in_q:
        total_seconds = 0
        valid_res_count = 0
        for t in resolved_in_q:
            t_created = t.created_at if t.created_at.tzinfo else t.created_at.replace(tzinfo=timezone.utc)
            t_updated = t.updated_at if t.updated_at.tzinfo else t.updated_at.replace(tzinfo=timezone.utc)
            dur = (t_updated - t_created).total_seconds()
            if dur >= 0:
                total_seconds += dur
                valid_res_count += 1
        if valid_res_count > 0:
            avg_minutes = int((total_seconds / valid_res_count) / 60)
            hrs = avg_minutes // 60
            mins = avg_minutes % 60
            mttr_formatted = f"{hrs}h {mins}m"
        else:
            mttr_formatted = None
            avg_minutes = None
    else:
        mttr_formatted = None
        avg_minutes = None

    # Incidents resolved (P1/P2)
    incidents_resolved_count = sum(
        1 for t in resolved_in_q
        if (t.severity or "").lower() in ("blocker", "critical")
    )

    op_velocity = OperationalVelocity(
        quarter_label=quarter_label,
        sla_adherence=sla_adherence,
        sla_adherence_trend=None,  # Never show fake trend without real previous period
        mttr_minutes=avg_minutes,
        mttr_formatted=mttr_formatted,
        mttr_trend=None,
        mttr_target="< 2h 00m",
        incidents_resolved_count=incidents_resolved_count,
        incidents_label="P1 / P2"
    )

    # 3. Active Operational Queue
    open_tickets = [t for t in user_tickets if (t.status or "").lower() not in ("resolved", "closed")]
    high_priority_tickets = [t for t in open_tickets if (t.severity or "").lower() in ("blocker", "critical")]

    # Tasks & RCAs assigned to user within authorized organization and accessible projects
    if effective_org_id:
        task_project_clause = (
            or_(Task.project_id.is_(None), Task.project_id.in_(accessible_project_ids))
            if accessible_project_ids
            else Task.project_id.is_(None)
        )
        task_res = await db.execute(
            select(Task).where(
                Task.assignee_id == user.id,
                Task.organization_id == effective_org_id,
                task_project_clause,
            )
        )
        user_tasks = task_res.scalars().all()
        open_tasks = [t for t in user_tasks if (t.status or "").lower() not in ("done", "cancelled")]

        if accessible_project_ids:
            rca_res = await db.execute(
                select(RCARecord)
                .join(Ticket, RCARecord.ticket_id == Ticket.id)
                .where(
                    RCARecord.author_id == user.id,
                    RCARecord.organization_id == effective_org_id,
                    Ticket.project_id.in_(accessible_project_ids),
                )
            )
            user_rcas = rca_res.scalars().all()
            active_rcas = [r for r in user_rcas if (r.status or "").lower() in ("draft", "under_review")]
        else:
            active_rcas = []
    else:
        open_tasks = []
        active_rcas = []

    # Top items across queue
    top_items: List[QueueItem] = []
    for t in open_tickets[:3]:
        top_items.append(QueueItem(
            id=t.id,
            item_number=t.ticket_number,
            title=t.title,
            item_type="ticket",
            severity=(t.severity or "major").upper(),
            status=(t.status or "open").replace("_", " ").title(),
            url=f"/workspace/tickets/{t.id}"
        ))
    for r in active_rcas[:2]:
        top_items.append(QueueItem(
            id=r.id,
            item_number=f"RCA-{r.id[:4].upper()}",
            title=r.title,
            item_type="rca",
            severity=(r.severity or "critical").upper(),
            status=(r.status or "under_review").replace("_", " ").title(),
            url="/workspace/rca"
        ))
    for tk in open_tasks[:2]:
        if len(top_items) >= 5:
            break
        top_items.append(QueueItem(
            id=tk.id,
            item_number=tk.task_number,
            title=tk.title,
            item_type="task",
            severity=(tk.priority or "medium").upper(),
            status=(tk.status or "todo").replace("_", " ").title(),
            url="/workspace/tasks"
        ))

    total_queue_items = len(open_tickets) + len(active_rcas) + len(open_tasks)
    active_queue = ActiveOperationalQueue(
        total_assigned=total_queue_items,
        open_tickets_count=len(open_tickets),
        high_priority_tickets_count=len(high_priority_tickets),
        rcas_count=len(active_rcas),
        tasks_count=len(open_tasks),
        top_items=top_items
    )

    return UserRead(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        display_name=user.display_name,
        is_active=user.is_active,
        role=effective_role,
        title=user.title,
        avatar_url=user.avatar_url,
        department=user.department,
        phone=user.phone,
        slack_handle=user.slack_handle,
        email_verified=user.email_verified,
        onboarding_completed=user.onboarding_completed,
        timezone=user.timezone,
        last_active_at=user.last_active_at,
        on_call_role=user.on_call_role,
        bio=extract_user_bio(user),
        appearance_preferences=extract_user_appearance(user),
        organization_id=effective_org_id,
        organization_required=org_required,
        membership_status=auth_ctx.membership_status,
        access_revoked_reason=None if auth_ctx.authorized else auth_ctx.reason_code,
        memberships=user_memberships,
        created_at=user.created_at,
        operational_velocity=op_velocity,
        active_queue=active_queue,
        organization_summary=org_summary
    )


@router.get("/me", response_model=UserRead)
async def get_my_profile(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Retrieve profile of currently authenticated user with real operational velocity and active queue metrics."""
    return await build_user_profile_response(current_user, db)


@router.patch("/me", response_model=UserRead)
async def update_my_profile(
    payload: UserUpdateProfile,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Update profile details of currently authenticated user."""
    return await _process_user_profile_update(current_user, payload, db)


@router.patch("/{user_id}", response_model=UserRead)
async def update_user_by_id(
    user_id: str,
    payload: UserUpdateProfile,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Update profile details for specified user ID.
    Enforces authorization: another user's id cannot be edited.
    """
    if user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to update another user's profile."
        )
    return await _process_user_profile_update(current_user, payload, db)


async def _process_user_profile_update(
    current_user: User,
    payload: UserUpdateProfile,
    db: AsyncSession
) -> UserRead:
    fields_set = payload.model_fields_set
    if payload.full_name is not None:
        clean_name = payload.full_name.strip()
        if clean_name:
            current_user.full_name = clean_name
    if "display_name" in fields_set:
        current_user.display_name = payload.display_name.strip() if payload.display_name else None
    if "title" in fields_set:
        current_user.title = payload.title.strip() if payload.title else None
    if "department" in fields_set:
        current_user.department = payload.department.strip() if payload.department else None
    if "phone" in fields_set:
        current_user.phone = payload.phone.strip() if payload.phone else None
    if "slack_handle" in fields_set:
        current_user.slack_handle = payload.slack_handle.strip().lstrip("@") if payload.slack_handle else None
    cleared_avatar = False
    if "avatar_url" in fields_set:
        clean_avatar = payload.avatar_url.strip() if payload.avatar_url else ""
        if not clean_avatar:
            try:
                validate_storage_configuration()
            except StorageError as exc:
                raise exc.to_http_exception() from exc
            current_user.avatar_url = None
            cleared_avatar = True
        else:
            current_user.avatar_url = clean_avatar
    if "timezone" in fields_set:
        current_user.timezone = payload.timezone.strip() if payload.timezone else None
    if "on_call_role" in fields_set:
        current_user.on_call_role = payload.on_call_role.strip() if payload.on_call_role else None
    if "bio" in fields_set:
        merge_user_bio(current_user, payload.bio)

    await db.commit()
    await db.refresh(current_user)
    if cleared_avatar:
        try:
            await delete_user_avatar_file(current_user.id)
        except StorageError as exc:
            raise_post_commit_cleanup_failure("User avatar", current_user.id, exc)
    return await build_user_profile_response(current_user, db)


@router.post("/me/avatar", response_model=UserRead)
async def upload_my_avatar(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Upload and re-encode avatar for currently authenticated user."""
    return await _process_avatar_upload(current_user, file, db)


@router.post("/{user_id}/avatar", response_model=UserRead)
async def upload_user_avatar_by_id(
    user_id: str,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Upload and re-encode avatar for specified user ID.
    Enforces authorization: another user's id cannot be edited.
    """
    if user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to update another user's avatar."
        )
    return await _process_avatar_upload(current_user, file, db)


MAX_AVATAR_BYTES = 5 * 1024 * 1024


async def _process_avatar_upload(current_user: User, file: UploadFile, db: AsyncSession) -> UserRead:
    content = await file.read(MAX_AVATAR_BYTES + 1)
    if len(content) > MAX_AVATAR_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File size exceeds maximum allowed 5MB limit."
        )

    # Validate file signature by magic bytes (rejects SVG and disguised files)
    img_fmt = validate_image_signature(content)

    # Verify and process with Pillow
    try:
        from PIL import Image, ImageOps
        image = Image.open(io.BytesIO(content))
        image.verify()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Corrupted or invalid image data."
        )

    # Re-open after verify
    image = Image.open(io.BytesIO(content))
    try:
        image = ImageOps.exif_transpose(image)
    except Exception:
        pass

    # Bound size to 512x512
    image.thumbnail((512, 512), Image.Resampling.LANCZOS)

    out_buffer = io.BytesIO()
    ext = "jpg" if img_fmt == "jpeg" else ("png" if img_fmt == "png" else "webp")
    save_fmt = "JPEG" if img_fmt == "jpeg" else ("PNG" if img_fmt == "png" else "WEBP")

    if save_fmt == "JPEG":
        if image.mode in ("RGBA", "P"):
            image = image.convert("RGB")
        image.save(out_buffer, format="JPEG", quality=85, optimize=True)
    elif save_fmt == "PNG":
        image.save(out_buffer, format="PNG", optimize=True)
    elif save_fmt == "WEBP":
        image.save(out_buffer, format="WEBP", quality=85)

    reencoded = out_buffer.getvalue()

    # Upload new avatar first, commit DB update, then remove previous objects
    ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    random_hex = uuid.uuid4().hex[:8]
    filename = f"avatar_{current_user.id}_{ts_ms:013d}{random_hex}.{ext}"
    object_key = build_avatar_key(current_user.id, filename)
    content_type = "image/jpeg" if ext in ("jpg", "jpeg") else ("image/png" if ext == "png" else "image/webp")

    try:
        await storage_service.put_bytes(
            object_key,
            reencoded,
            content_type=content_type,
        )
    except StorageError as exc:
        raise exc.to_http_exception()

    current_user.avatar_url = generate_avatar_signed_url(current_user.id)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        try:
            await storage_service.delete(object_key)
        except Exception:
            pass
        raise
    await db.refresh(current_user)

    try:
        await delete_user_avatar_file(current_user.id, exclude_key=object_key)
    except StorageError as exc:
        logger.warning("Failed to clean up previous avatar object(s) for user %s: %s", current_user.id, exc.code)

    return await build_user_profile_response(current_user, db)


@router.delete("/me/avatar", response_model=UserRead)
async def delete_my_avatar(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Remove user avatar and reset to initials."""
    try:
        validate_storage_configuration()
    except StorageError as exc:
        raise exc.to_http_exception() from exc
    current_user.avatar_url = None
    await db.commit()
    await db.refresh(current_user)
    try:
        await delete_user_avatar_file(current_user.id)
    except StorageError as exc:
        raise_post_commit_cleanup_failure("User avatar", current_user.id, exc)
    return await build_user_profile_response(current_user, db)


@router.delete("/{user_id}/avatar", response_model=UserRead)
async def delete_user_avatar_by_id(
    user_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Remove avatar for specified user ID.
    Enforces authorization: another user's id cannot be edited.
    """
    if user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to delete another user's avatar."
        )
    try:
        validate_storage_configuration()
    except StorageError as exc:
        raise exc.to_http_exception() from exc
    current_user.avatar_url = None
    await db.commit()
    await db.refresh(current_user)
    try:
        await delete_user_avatar_file(current_user.id)
    except StorageError as exc:
        raise_post_commit_cleanup_failure("User avatar", current_user.id, exc)
    return await build_user_profile_response(current_user, db)


@router.get("/{user_id}/avatar")
async def get_user_avatar_file(
    user_id: str,
    request: Request,
    sig: Optional[str] = None,
    exp: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    bearer_token: Optional[str] = Depends(oauth2_scheme),
):
    """
    Serve user avatar through a valid access-token (Bearer header or HttpOnly cookie,
    same user or active same-organization member) or an expiring HMAC-signed media URL.
    Rejects refresh, password-reset, and email-verification tokens as credentials.
    """
    authorized = False
    used_signed_url = False

    cookie_token = request.cookies.get(settings.AUTH_COOKIE_ACCESS_NAME)
    effective_token = bearer_token if (bearer_token and bearer_token not in ("null", "undefined")) else cookie_token

    if sig and verify_avatar_signature(user_id, sig, exp=exp):
        authorized = True
        used_signed_url = True
    elif effective_token:
        try:
            payload = decode_jwt_token(effective_token, expected_type="access")
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication or valid signature required to access avatar",
                headers={"WWW-Authenticate": "Bearer"},
            )

        caller_id = payload.get("sub")
        if not caller_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication or valid signature required to access avatar",
                headers={"WWW-Authenticate": "Bearer"},
            )

        caller_res = await db.execute(
            select(User)
            .options(joinedload(User.memberships))
            .where(User.id == caller_id)
        )
        caller = caller_res.unique().scalars().first()
        if not caller or not caller.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication or valid signature required to access avatar",
                headers={"WWW-Authenticate": "Bearer"},
            )

        token_tv = payload.get("tv")
        if token_tv is not None and int(token_tv) != int(getattr(caller, "token_version", 0) or 0):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication or valid signature required to access avatar",
                headers={"WWW-Authenticate": "Bearer"},
            )
        sid = payload.get("sid")
        if sid and not await is_auth_session_active(db, str(sid), caller.id):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication or valid signature required to access avatar",
                headers={"WWW-Authenticate": "Bearer"},
            )

        legal_status = await get_user_legal_status(caller.id, db, settings)
        if settings.is_production and legal_status.get("production_blocked"):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "legal_policies_unavailable",
                    "message": "Published legal policies are required before accessing Live Workspace in production.",
                },
            )
        if legal_status.get("requires_acceptance"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "legal_acceptance_required",
                    "reason": legal_status.get("reason") or "acceptance_required",
                    "message": "You must accept the active Terms & Conditions and acknowledge the Privacy Policy before continuing.",
                    "missing_policies": legal_status.get("missing_policies", []),
                    "terms_version": (legal_status.get("terms") or {}).get("version"),
                    "privacy_version": (legal_status.get("privacy") or {}).get("version"),
                },
            )

        if caller.id == user_id:
            if not caller.avatar_url:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar image not found")
            authorized = True
        else:
            caller_ctx = await resolve_user_membership_context(caller, db=db, check_pending_invite=True)
            if not caller_ctx.authorized or not caller_ctx.organization_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You are not authorized to access this user's avatar.",
                )

            target_res = await db.execute(
                select(User)
                .options(joinedload(User.memberships))
                .where(User.id == user_id)
            )
            target_user = target_res.unique().scalars().first()
            if not target_user or not target_user.is_active:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar image not found")

            target_ctx = await resolve_user_membership_context(
                target_user,
                db=db,
                target_org_id=caller_ctx.organization_id,
                check_pending_invite=True,
            )
            if not target_ctx.authorized:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You are not authorized to access avatars outside your active organization.",
                )
            if not target_user.avatar_url:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar image not found")
            authorized = True

    if not authorized:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid signature required to access avatar",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if used_signed_url:
        target_row = (
            await db.execute(select(User.is_active, User.avatar_url).where(User.id == user_id))
        ).first()
        if not target_row or not target_row[0] or not target_row[1]:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar image not found")

    try:
        obj = await storage_service.get_latest_by_prefix(
            build_avatar_prefix(user_id),
            legacy_dir=AVATARS_DIR,
            legacy_prefix=f"avatar_{user_id}_",
        )
    except StorageError as exc:
        raise exc.to_http_exception()

    if not obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Avatar image not found")

    ext = os.path.splitext(obj.key)[1].lower()
    media_type = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/png" if ext == ".png" else "image/webp")

    return build_binary_response(
        obj,
        inline=True,
        media_type_override=media_type,
        cache_control="private, max-age=3600",
    )


async def _resolve_user_appearance_payload(user: User, db: AsyncSession) -> Dict[str, Any]:
    """Return resolved personal appearance preferences, falling back to active org default only if unset."""
    ws_appearance_config = None
    if user.organization_id:
        res = await db.execute(
            select(WorkspaceSetting.appearance_config).where(
                WorkspaceSetting.organization_id == user.organization_id
            )
        )
        ws_appearance_config = res.scalar_one_or_none()
    return resolve_effective_appearance(user, ws_appearance_config)


@router.get("/me/appearance")
async def get_my_appearance_preferences(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Retrieve personal appearance preferences for the authenticated user."""
    return await _resolve_user_appearance_payload(current_user, db)


@router.patch("/me/appearance")
async def update_my_appearance_preferences(
    payload: UserAppearanceUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Persist personal appearance preferences for the authenticated user only."""
    patch = payload.model_dump(exclude_unset=True)
    updated = merge_user_appearance(current_user, patch)
    await db.commit()
    await db.refresh(current_user)
    return {**updated, "source": "personal"}


@router.get("/{user_id}/appearance")
async def get_user_appearance_by_id(
    user_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Retrieve appearance preferences for own user ID only."""
    if user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to view another user's personal appearance preferences.",
        )
    return await _resolve_user_appearance_payload(current_user, db)


@router.patch("/{user_id}/appearance")
async def update_user_appearance_by_id(
    user_id: str,
    payload: UserAppearanceUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Persist appearance preferences for own user ID only."""
    if user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You are not authorized to modify another user's personal appearance preferences.",
        )
    patch = payload.model_dump(exclude_unset=True)
    updated = merge_user_appearance(current_user, patch)
    await db.commit()
    await db.refresh(current_user)
    return {**updated, "source": "personal"}


@router.post("/change-password")
async def change_password(
    payload: UserChangePassword,
    response: Response,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Change authenticated user password and invalidate all active sessions."""
    if not current_user.hashed_password or not verify_password(payload.current_password, current_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password verification failed",
        )

    if len(payload.new_password) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be at least 8 characters",
        )

    current_user.hashed_password = get_password_hash(payload.new_password)
    await revoke_all_user_sessions(db, current_user, reason="password_changed")
    clear_auth_cookies(response)
    return {"success": True, "message": "Password credentials updated successfully. Please sign in again."}


async def _verify_caller_org_admin_or_owner(current_user: User, db: AsyncSession) -> tuple[str, str]:
    """
    Verify caller belongs to an active organization and holds Owner or Admin authority
    via active Membership (never falling back to stale User.role when membership is suspended).
    """
    org_id = current_user.organization_id
    if not org_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "organization_required", "message": "User has no associated organization workspace."},
        )

    auth_ctx = await resolve_user_membership_context(
        current_user,
        db=db,
        target_org_id=org_id,
        check_pending_invite=True,
    )
    if not auth_ctx.authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": auth_ctx.reason_code or "membership_suspended",
                "message": auth_ctx.reason_message or "Your organization membership is suspended or inactive.",
            },
        )
    caller_role = auth_ctx.role or "member"

    if caller_role not in ("owner", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Operation requires Owner or Administrator permissions in this organization.",
        )
    return org_id, caller_role


class InvitationAcceptRequest(BaseModel):
    token: str


@router.post("/invite")
async def invite_member(
    payload: UserInviteRequest,
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a single-use, hashed workspace invitation.
    Protected by RBAC: only active Owner or Admin can invite (and only Owner may invite Owner).
    Outbound email delivery remains pending Brevo integration, and manual invitation links
    remain disabled unless explicitly enabled by MANUAL_INVITATION_LINKS_ENABLED.
    """
    org_id, caller_role = await _verify_caller_org_admin_or_owner(current_user, db)
    raw_role = (payload.role or "member").strip().lower()
    allowed_invite_roles = {
        "owner", "admin", "manager", "lead", "member", "viewer",
        "employee", "developer", "project_manager",
    }
    if raw_role not in allowed_invite_roles:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid invitation role '{payload.role}'.",
        )
    invite_role = normalize_org_role(raw_role)
    if invite_role == "owner" and caller_role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only workspace owners can invite members with the Owner role.",
        )

    email_clean = normalize_email_for_lookup(str(payload.email))
    now = datetime.now(timezone.utc)

    # Check duplicate active pending invitation in this organization
    dup_inv_res = await db.execute(
        select(UserInvitation).where(
            UserInvitation.organization_id == org_id,
            func.lower(UserInvitation.email) == email_clean,
            UserInvitation.status == "pending",
            UserInvitation.revoked_at.is_(None),
            UserInvitation.expires_at > now,
        )
    )
    if dup_inv_res.scalars().first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "duplicate_pending_invitation",
                "message": "An active pending invitation for this email address already exists in this organization.",
            },
        )

    # Check existing user & membership state (never auto-reactivate revoked memberships)
    u_res = await db.execute(select(User).where(func.lower(User.email) == email_clean))
    matched_users = u_res.scalars().all()
    if len(matched_users) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ambiguous_account_email",
                "message": "Multiple legacy account records share this normalized email.",
            },
        )
    existing_user = matched_users[0] if matched_users else None
    if existing_user:
        mem_res = await db.execute(
            select(Membership).where(
                Membership.user_id == existing_user.id,
                Membership.organization_id == org_id,
            )
        )
        existing_mem = mem_res.scalars().first()
        if existing_mem:
            mem_status = (existing_mem.status or "").strip().lower()
            if mem_status == "revoked":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "membership_revoked",
                        "message": "Revoked memberships cannot be reactivated through invitations.",
                    },
                )
            if mem_status == "active":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "already_member",
                        "message": "This user is already an active member of this organization.",
                    },
                )
            if mem_status in ("suspended", "inactive"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "membership_suspended",
                        "message": "This user has a suspended membership in this organization.",
                    },
                )

    validated_project_id: Optional[str] = None
    project_name: Optional[str] = None
    if payload.project_id:
        p_res = await db.execute(
            select(Project).where(
                Project.id == payload.project_id,
                Project.organization_id == org_id,
            )
        )
        proj = p_res.scalars().first()
        if not proj:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Target project not found in this organization.",
            )
        validated_project_id = proj.id
        project_name = proj.name

    brevo_cfg = validate_brevo_config()
    frontend_base = settings.resolve_frontend_base_url()
    can_send_email = bool(brevo_cfg.valid and frontend_base)
    manual_links_enabled = bool(getattr(settings, "MANUAL_INVITATION_LINKS_ENABLED", False))

    if not can_send_email and not manual_links_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": brevo_cfg.error_code or "email_delivery_unavailable",
                "message": "Outbound invitation email delivery is currently unavailable and manual invitation links are not enabled.",
            },
        )

    org_res = await db.execute(select(Organization.name).where(Organization.id == org_id))
    org_name = org_res.scalar_one_or_none() or "Live Workspace"

    raw_token = generate_opaque_token(32)
    token_hash = hash_token_sha256(raw_token)
    expires_at = now + timedelta(days=7)
    clean_note = html.escape(payload.note.strip()[:500]) if payload.note and payload.note.strip() else None

    invitation = UserInvitation(
        email=email_clean,
        organization_id=org_id,
        role=invite_role,
        token=None,
        token_hash=token_hash,
        invited_by_id=current_user.id,
        status="pending",
        expires_at=expires_at,
        project_id=validated_project_id,
        note=clean_note,
        delivery_channel="pending_email" if can_send_email else "manual_link",
        verifies_email_on_accept=False,
        created_at=now,
    )
    db.add(invitation)
    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=org_id,
            actor_id=current_user.id,
            action="invitation_created",
            details=f"Created invitation for {email_clean} with role '{invite_role}'",
            created_at=now,
        )
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_constraint_violation(
            exc,
            constraint_names=("uq_user_invitations_active_pending",),
            column_tokens=("user_invitations.organization_id",),
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "duplicate_pending_invitation",
                    "message": "An active pending invitation for this email address already exists in this organization.",
                },
            )
        raise
    await db.refresh(invitation)

    role_labels = {
        "owner": "Organization Owner",
        "admin": "Administrator",
        "manager": "Manager",
        "lead": "Team Lead",
        "member": "Member",
        "viewer": "Viewer",
    }
    role_label = role_labels.get(invite_role, invite_role.title())
    inviter_name = (current_user.display_name or current_user.full_name or current_user.email).strip()

    if can_send_email:
        invite_url = f"{frontend_base.rstrip('/')}/auth/accept-invitation?token={quote(raw_token, safe='')}"
        rendered = render_invitation_email(
            organization_name=org_name,
            inviter_name=inviter_name,
            role_label=role_label,
            invite_url=invite_url,
            expires_days=7,
            project_name=project_name,
            note=payload.note.strip()[:500] if payload.note and payload.note.strip() else None,
        )
        send_res = await email_service.send_email(
            to_email=email_clean,
            subject=rendered.subject,
            html_content=rendered.html_content,
            text_content=rendered.text_content,
            tags=["org_invitation"],
            event_tag="org_invitation",
        )
        if send_res.accepted:
            invitation.delivery_channel = "email" if not manual_links_enabled else "email_and_manual_link"
            invitation.verifies_email_on_accept = not manual_links_enabled
            await db.commit()
            resp: Dict[str, Any] = {
                "success": True,
                "delivery_mode": "email",
                "email_accepted": True,
                "provider_message_id": send_res.provider_message_id,
                "message": f"Invitation created and sent to {email_clean}.",
                "invitation_id": invitation.id,
                "expires_at": expires_at.isoformat(),
                "email": email_clean,
                "role": invite_role,
            }
            if manual_links_enabled:
                resp["manual_invite_token"] = raw_token
                resp["manual_invite_link"] = f"/auth/accept-invitation?token={raw_token}"
            return resp

        invitation.delivery_channel = "manual_link_fallback" if manual_links_enabled else "delivery_failed"
        invitation.verifies_email_on_accept = False
        await db.commit()

        if manual_links_enabled:
            return {
                "success": True,
                "delivery_mode": "manual_link_fallback",
                "email_accepted": False,
                "delivery_state": send_res.delivery_state,
                "error_code": send_res.error_code,
                "message": "Invitation created, but email delivery failed. Use the manual link below or resend later.",
                "invitation_id": invitation.id,
                "manual_invite_token": raw_token,
                "manual_invite_link": f"/auth/accept-invitation?token={raw_token}",
                "expires_at": expires_at.isoformat(),
                "email": email_clean,
                "role": invite_role,
            }

        return {
            "success": True,
            "delivery_mode": "delivery_failed",
            "email_accepted": False,
            "delivery_state": send_res.delivery_state,
            "error_code": send_res.error_code,
            "message": "Invitation record was created, but email delivery failed. Use Resend from Pending Invitations to retry without duplicating the invitation.",
            "invitation_id": invitation.id,
            "expires_at": expires_at.isoformat(),
            "email": email_clean,
            "role": invite_role,
        }

    return {
        "success": True,
        "delivery_mode": "manual_link",
        "email_accepted": False,
        "message": "Invitation created for manual sharing. Outbound email delivery is not configured.",
        "invitation_id": invitation.id,
        "manual_invite_token": raw_token,
        "manual_invite_link": f"/auth/accept-invitation?token={raw_token}",
        "expires_at": expires_at.isoformat(),
        "email": email_clean,
        "role": invite_role,
    }


@router.post("/invitations/accept")
async def accept_invitation(
    payload: InvitationAcceptRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Single-use acceptance of a hashed organization invitation by the authenticated matching recipient.
    Verifies the recipient's email atomically only when the redeemed token was delivered exclusively via email
    (never via manual links), and never reactivates revoked memberships.
    """
    raw_token = (payload.token or "").strip()
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invitation token is required.",
        )

    now = datetime.now(timezone.utc)
    token_hash = hash_token_sha256(raw_token)

    inv_res = await db.execute(select(UserInvitation).where(UserInvitation.token_hash == token_hash))
    inv = inv_res.scalars().first()
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or unknown invitation token.",
        )

    if inv.revoked_at is not None or (inv.status or "").strip().lower() == "revoked":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invitation has been revoked.",
        )

    if inv.accepted_at is not None or (inv.status or "").strip().lower() == "accepted":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invitation has already been used.",
        )

    exp_dt = inv.expires_at if inv.expires_at.tzinfo else inv.expires_at.replace(tzinfo=timezone.utc)
    if exp_dt <= now:
        inv.status = "expired"
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invitation has expired.",
        )

    if normalize_email_for_lookup(current_user.email) != normalize_email_for_lookup(inv.email):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This invitation was issued for a different email address.",
        )

    # Check existing membership in target org (never reactivate revoked/suspended)
    mem_res = await db.execute(
        select(Membership).where(
            Membership.user_id == current_user.id,
            Membership.organization_id == inv.organization_id,
        )
    )
    existing_mem = mem_res.scalars().first()
    if existing_mem:
        mem_status = (existing_mem.status or "").strip().lower()
        if mem_status == "revoked":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Revoked memberships cannot be reactivated via invitations.",
            )
        if mem_status in ("suspended", "inactive"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Suspended memberships cannot be reactivated via invitations.",
            )
        if mem_status == "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="You are already an active member of this organization.",
            )

    # Atomic single-use update on UserInvitation
    consume_res = await db.execute(
        sa_update(UserInvitation)
        .where(
            UserInvitation.id == inv.id,
            UserInvitation.status == "pending",
            UserInvitation.accepted_at.is_(None),
            UserInvitation.revoked_at.is_(None),
        )
        .values(
            status="accepted",
            accepted_at=now,
            accepted_by_user_id=current_user.id,
        )
    )
    if (consume_res.rowcount or 0) != 1:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This invitation is no longer available.",
        )

    canonical_role = normalize_org_role(inv.role)
    if existing_mem:
        existing_mem.status = "active"
        existing_mem.role = canonical_role
        existing_mem.joined_at = now
    else:
        db.add(
            Membership(
                id=f"mem_{uuid.uuid4().hex[:8]}",
                user_id=current_user.id,
                organization_id=inv.organization_id,
                role=canonical_role,
                status="active",
                joined_at=now,
            )
        )

    if not current_user.organization_id:
        current_user.organization_id = inv.organization_id
        current_user.role = canonical_role

    if inv.project_id:
        p_res = await db.execute(
            select(Project).where(
                Project.id == inv.project_id,
                Project.organization_id == inv.organization_id,
            )
        )
        proj = p_res.scalars().first()
        if proj:
            pm_res = await db.execute(
                select(ProjectMember).where(
                    ProjectMember.project_id == proj.id,
                    ProjectMember.user_id == current_user.id,
                )
            )
            if not pm_res.scalars().first():
                proj_role = "viewer" if canonical_role == "viewer" else "developer"
                db.add(
                    ProjectMember(
                        project_id=proj.id,
                        user_id=current_user.id,
                        role=proj_role,
                        access_scope="Read-Only Access" if proj_role == "viewer" else "Full Repository Access",
                    )
                )

    email_ownership_proven = bool(
        getattr(inv, "verifies_email_on_accept", False)
        and (getattr(inv, "delivery_channel", None) or "").strip().lower() == "email"
    )
    verified_by_invitation = False
    if email_ownership_proven and not current_user.email_verified:
        current_user.email_verified = True
        current_user.verification_token_hash = None
        current_user.verification_token_expires_at = None
        verified_by_invitation = True

    audit_detail = f"Accepted invitation {inv.id} with role '{canonical_role}'"
    if verified_by_invitation:
        audit_detail = f"{audit_detail} (email verified via email invitation)"

    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=inv.organization_id,
            actor_id=current_user.id,
            action="invitation_accepted",
            details=audit_detail,
            created_at=now,
        )
    )
    await db.commit()
    await db.refresh(current_user)

    return {
        "success": True,
        "organization_id": inv.organization_id,
        "role": canonical_role,
        "email_verified": bool(current_user.email_verified),
        "email_verified_by_invitation": verified_by_invitation,
        "message": "Invitation accepted. Workspace membership is now active.",
    }


@router.post("/invitations/{invitation_id}/revoke")
async def revoke_invitation(
    invitation_id: str,
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db),
):
    """Revoke a pending organization invitation within the caller's active organization."""
    org_id, _ = await _verify_caller_org_admin_or_owner(current_user, db)
    res = await db.execute(
        select(UserInvitation).where(
            UserInvitation.id == invitation_id,
            UserInvitation.organization_id == org_id,
        )
    )
    inv = res.scalars().first()
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invitation not found in this organization.",
        )

    if (inv.status or "").strip().lower() != "pending" or inv.revoked_at is not None or inv.accepted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot revoke invitation with status '{inv.status}'.",
        )

    now = datetime.now(timezone.utc)
    inv.status = "revoked"
    inv.revoked_at = now
    inv.revoked_by_id = current_user.id

    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=org_id,
            actor_id=current_user.id,
            action="invitation_revoked",
            details=f"Revoked invitation {inv.id} for {inv.email}",
            created_at=now,
        )
    )
    await db.commit()
    return {"success": True, "invitation_id": inv.id, "status": "revoked"}


@router.post("/invitations/{invitation_id}/resend")
async def resend_org_invitation(
    invitation_id: str,
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db),
):
    """
    Rotate token hash & expiration on an existing pending organization invitation
    and resend the invitation email via Brevo without creating duplicate invitation rows.
    """
    org_id, caller_role = await _verify_caller_org_admin_or_owner(current_user, db)
    res = await db.execute(
        select(UserInvitation).where(
            UserInvitation.id == invitation_id,
            UserInvitation.organization_id == org_id,
        )
    )
    inv = res.scalars().first()
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invitation not found in this organization.",
        )

    if (inv.status or "").strip().lower() != "pending" or inv.revoked_at is not None or inv.accepted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot resend invitation with status '{inv.status}'.",
        )

    invite_role = normalize_org_role(inv.role)
    if invite_role == "owner" and caller_role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only workspace owners can resend invitations with the Owner role.",
        )

    brevo_cfg = validate_brevo_config()
    frontend_base = settings.resolve_frontend_base_url()
    manual_links_enabled = bool(getattr(settings, "MANUAL_INVITATION_LINKS_ENABLED", False))
    if not (brevo_cfg.valid and frontend_base) and not manual_links_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": brevo_cfg.error_code or "email_delivery_unavailable",
                "message": "Outbound invitation email delivery is currently unavailable.",
            },
        )

    org_res = await db.execute(select(Organization.name).where(Organization.id == org_id))
    org_name = org_res.scalar_one_or_none() or "Live Workspace"
    project_name: Optional[str] = None
    if inv.project_id:
        p_res = await db.execute(
            select(Project.name).where(
                Project.id == inv.project_id,
                Project.organization_id == org_id,
            )
        )
        project_name = p_res.scalar_one_or_none()

    now = datetime.now(timezone.utc)
    raw_token = generate_opaque_token(32)
    inv.token = None
    inv.token_hash = hash_token_sha256(raw_token)
    inv.expires_at = now + timedelta(days=7)
    inv.verifies_email_on_accept = False
    inv.delivery_channel = "pending_email" if (brevo_cfg.valid and frontend_base) else "manual_link"
    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=org_id,
            actor_id=current_user.id,
            action="invitation_resent",
            details=f"Resent invitation {inv.id} for {inv.email}",
            created_at=now,
        )
    )
    await db.commit()

    if brevo_cfg.valid and frontend_base:
        role_labels = {
            "owner": "Organization Owner",
            "admin": "Administrator",
            "manager": "Manager",
            "lead": "Team Lead",
            "member": "Member",
            "viewer": "Viewer",
        }
        role_label = role_labels.get(invite_role, invite_role.title())
        inviter_name = (current_user.display_name or current_user.full_name or current_user.email).strip()
        invite_url = f"{frontend_base.rstrip('/')}/auth/accept-invitation?token={quote(raw_token, safe='')}"
        rendered = render_invitation_email(
            organization_name=org_name,
            inviter_name=inviter_name,
            role_label=role_label,
            invite_url=invite_url,
            expires_days=7,
            project_name=project_name,
            note=html.unescape(inv.note) if inv.note else None,
        )
        send_res = await email_service.send_email(
            to_email=inv.email,
            subject=rendered.subject,
            html_content=rendered.html_content,
            text_content=rendered.text_content,
            tags=["org_invitation_resend"],
            event_tag="org_invitation_resend",
        )
        if not send_res.accepted:
            inv.verifies_email_on_accept = False
            inv.delivery_channel = "delivery_failed"
            await db.commit()
            http_status = (
                status.HTTP_429_TOO_MANY_REQUESTS
                if send_res.error_code == "email_rate_limited"
                else status.HTTP_503_SERVICE_UNAVAILABLE
            )
            raise HTTPException(
                status_code=http_status,
                detail={
                    "code": send_res.error_code or "email_delivery_failed",
                    "message": "Invitation could not be delivered via email right now. No duplicate invitation was created.",
                    "invitation_id": inv.id,
                },
            )
        inv.delivery_channel = "email" if not manual_links_enabled else "email_and_manual_link"
        inv.verifies_email_on_accept = not manual_links_enabled
        await db.commit()
        resp: Dict[str, Any] = {
            "success": True,
            "delivery_mode": "email",
            "email_accepted": True,
            "provider_message_id": send_res.provider_message_id,
            "invitation_id": inv.id,
            "email": inv.email,
            "expires_at": inv.expires_at.isoformat(),
            "message": f"Invitation resent to {inv.email}.",
        }
        if manual_links_enabled:
            resp["manual_invite_token"] = raw_token
            resp["manual_invite_link"] = f"/auth/accept-invitation?token={raw_token}"
        return resp

    return {
        "success": True,
        "delivery_mode": "manual_link",
        "email_accepted": False,
        "invitation_id": inv.id,
        "email": inv.email,
        "manual_invite_token": raw_token,
        "manual_invite_link": f"/auth/accept-invitation?token={raw_token}",
        "expires_at": inv.expires_at.isoformat(),
        "message": "Invitation token refreshed for manual sharing.",
    }


async def get_organization_team_members(
    db: AsyncSession,
    organization_id: str,
    department: Optional[str] = None
) -> List[User]:
    """
    Returns deduplicated users for an organization:
    1. Reads users with an active membership in the organization.
    2. Reads users that exist only in users.organization_id (not yet in memberships).
    3. Merges and deduplicates safely by User.id, assigning membership role where available.
    4. Applies optional department/team filtering.
    """
    # 1. Fetch active memberships with associated User objects
    mem_stmt = (
        select(User, Membership.role.label("membership_role"))
        .join(Membership, Membership.user_id == User.id)
        .where(
            Membership.organization_id == organization_id,
            Membership.status == "active"
        )
    )
    mem_res = await db.execute(mem_stmt)
    users_by_id: Dict[str, User] = {}
    membership_roles: Dict[str, str] = {}
    for u, m_role in mem_res.all():
        users_by_id[u.id] = u
        if m_role:
            membership_roles[u.id] = m_role

    # 2. Optional legacy fallback (disabled by default post-027 migration)
    if getattr(settings, "LEGACY_MEMBERSHIP_FALLBACK_ENABLED", False):
        non_active_ids = set(
            (
                await db.execute(
                    select(Membership.user_id).where(
                        Membership.organization_id == organization_id,
                        Membership.status != "active",
                    )
                )
            ).scalars().all()
        )
        legacy_stmt = select(User).where(User.organization_id == organization_id)
        legacy_res = await db.execute(legacy_stmt)
        for u in legacy_res.scalars().all():
            if u.id not in users_by_id and u.id not in non_active_ids:
                users_by_id[u.id] = u

    # 3. Create user list reflecting active membership role (normalized for API without mutating DB)
    result_users = []
    for uid, u in users_by_id.items():
        effective_role = normalize_org_role(membership_roles.get(uid) or u.role)
        set_committed_value(u, "role", effective_role)
        result_users.append(u)

    # 4. Department filter
    if department and department.lower().strip() != "all":
        search_term = department.strip().lower()
        result_users = [
            u for u in result_users
            if u.department and search_term in u.department.lower()
        ]

    # 5. Sort by full_name
    result_users.sort(key=lambda u: (u.full_name or "").lower())
    return result_users


@router.get("", response_model=List[UserRead])
@router.get("/", response_model=List[UserRead], include_in_schema=False)
async def list_team_members(
    department: Optional[str] = Query(None, description="Filter by department / team"),
    team: Optional[str] = Query(None, description="Alias for department filter"),
    status: Optional[str] = Query(None, description="Filter by account status (active, inactive, pending)"),
    presence: Optional[str] = Query(None, description="Filter by presence (online, away, busy, offline)"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """List team members strictly within the authenticated user's organization."""
    org_id = current_user.organization_id
    if not org_id:
        active_m = next(
            (m for m in get_loaded_memberships_sync(current_user) if getattr(m, "status", None) == "active"),
            None,
        )
        if active_m:
            org_id = getattr(active_m, "organization_id", None)
    if not org_id:
        return [current_user]

    eff_dept = department or team
    wf_data = await get_organization_workforce_data(db, org_id, department=eff_dept)
    members = wf_data["members"]

    if status and status.lower() != "all":
        stat_lower = status.strip().lower()
        if stat_lower == "active":
            members = [m for m in members if m.get("account_state") == "active"]
        elif stat_lower == "inactive":
            members = [m for m in members if m.get("account_state") == "inactive"]

    if presence and presence.lower() != "all":
        pres_lower = presence.strip().lower()
        members = [m for m in members if m.get("presence") == pres_lower]

    return members


class TeamWorkloadSummaryItem(BaseModel):
    name: str
    key: str
    member_count: int
    available_members: int
    active_items: int
    capacity: Optional[int] = None
    availability: Optional[int] = None
    utilization: Optional[int] = None
    status: str
    color: str
    desc: str
    threshold: int = 80


class TeamSummaryResponse(BaseModel):
    total_members: int
    active_count: int
    inactive_count: int
    pending_count: int = 0
    pending_invitations_count: int
    online_count: int = 0
    department_counts: Dict[str, int]
    role_counts: Dict[str, int]
    average_workload: Optional[float] = None
    workload_status: Optional[str] = None
    departments: List[TeamWorkloadSummaryItem] = []


class UserInvitationItem(BaseModel):
    id: str
    email: str
    role: str
    status: str
    created_at: datetime
    expires_at: datetime


@router.get("/summary", response_model=TeamSummaryResponse)
async def get_team_members_summary(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Calculated workforce summary scoped strictly to user's verified organization."""
    if not current_user.organization_id:
        return TeamSummaryResponse(
            total_members=1,
            active_count=1,
            inactive_count=0,
            pending_count=0,
            pending_invitations_count=0,
            online_count=1,
            department_counts={current_user.department or "General": 1},
            role_counts={current_user.role or "member": 1},
            average_workload=None,
            workload_status=None,
            departments=[],
        )

    wf_data = await get_organization_workforce_data(db, current_user.organization_id)
    return TeamSummaryResponse(
        total_members=wf_data["total_members"],
        active_count=wf_data["active_count"],
        inactive_count=wf_data["inactive_count"],
        pending_count=wf_data["pending_count"],
        pending_invitations_count=wf_data["pending_invitations_count"],
        online_count=wf_data["online_count"],
        department_counts=wf_data["department_counts"],
        role_counts=wf_data["role_counts"],
        average_workload=wf_data["average_workload"],
        workload_status=wf_data["workload_status"],
        departments=[
            TeamWorkloadSummaryItem(
                name=d["name"],
                key=d["key"],
                member_count=d["member_count"],
                available_members=d["available_members"],
                active_items=d["active_items"],
                capacity=d["capacity"],
                availability=d["availability"],
                utilization=d["utilization"],
                status=d["status"],
                color=d["color"],
                desc=d["desc"],
                threshold=d.get("threshold", 80),
            )
            for d in wf_data["departments"]
        ],
    )


class UserPresenceUpdateRequest(BaseModel):
    presence: str


@router.patch("/me/presence")
async def update_my_presence(
    payload: UserPresenceUpdateRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Update caller's live presence status (online, away, busy, offline).
    User-set status overrides online; away and busy reduce available capacity.
    Throttles last_active_at update to at most once per minute.
    Broadcasts real-time presence change event strictly across caller's organization.
    """
    clean_presence = (payload.presence or "").strip().lower()
    if clean_presence not in ("online", "away", "busy", "offline"):
        raise HTTPException(
            status_code=400,
            detail="Invalid presence. Allowed values: online, away, busy, offline"
        )

    ws_manager.set_user_status(current_user.id, clean_presence)
    now = datetime.now(timezone.utc)
    ws_manager.touch_user_activity(current_user.id, now)

    # Throttled update of last_active_at (at most once per minute)
    should_update_dt = False
    if not current_user.last_active_at:
        should_update_dt = True
    else:
        last_dt = current_user.last_active_at if current_user.last_active_at.tzinfo else current_user.last_active_at.replace(tzinfo=timezone.utc)
        if (now - last_dt).total_seconds() >= 60:
            should_update_dt = True

    if should_update_dt:
        current_user.last_active_at = now
        try:
            await db.commit()
        except Exception:
            await db.rollback()

    if current_user.organization_id:
        await ws_manager.broadcast(
            current_user.organization_id,
            "presence_updated",
            {
                "user_id": current_user.id,
                "presence": clean_presence,
                "last_active_at": current_user.last_active_at.isoformat() if current_user.last_active_at else None,
            }
        )

    return {
        "status": "success",
        "user_id": current_user.id,
        "presence": clean_presence,
        "last_active_at": current_user.last_active_at.isoformat() if current_user.last_active_at else None,
    }


@router.get("/invitations", response_model=List[UserInvitationItem])
async def list_pending_invitations(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """List active non-expired pending invitations for the caller's organization."""
    if not current_user.organization_id:
        return []

    now = datetime.now(timezone.utc)
    res = await db.execute(
        select(UserInvitation).where(
            UserInvitation.organization_id == current_user.organization_id,
            UserInvitation.status == "pending",
            UserInvitation.revoked_at.is_(None),
            UserInvitation.expires_at > now,
        ).order_by(UserInvitation.created_at.desc())
    )
    invs = res.scalars().all()
    return [
        UserInvitationItem(
            id=i.id,
            email=i.email,
            role=i.role,
            status=i.status,
            created_at=i.created_at,
            expires_at=i.expires_at,
        )
        for i in invs
    ]


DEFAULT_WORKLOAD_THRESHOLD = 80


def compute_member_workload(open_tickets_count: int, open_tasks_count: int, blockers_count: int = 0) -> Optional[int]:
    """
    Computes real member workload capacity percentage based on assigned active tickets and tasks:
    - 0 active items: 0% capacity allocated.
    - Each open task: 10 points.
    - Each open ticket: 15 points.
    - Each critical/blocker ticket: +10 points (incident severity penalty).
    Bounded between 5% and 100% when active items exist. Threshold for overloaded state is 80%.
    """
    total_items = open_tickets_count + open_tasks_count
    if total_items == 0:
        return 0
    raw_points = (open_tasks_count * 10) + (open_tickets_count * 15) + (blockers_count * 10)
    return min(100, max(5, raw_points))


def compute_ticket_sla_state(deadline: Optional[datetime], status: str, now: datetime) -> Dict[str, Any]:
    """
    Computes real-time SLA breach / time-remaining status from ticket deadline.
    Returns status ('breached', 'breaching_soon', 'healthy', or None) and human-readable label.
    """
    if not deadline or (status or "").lower() in ("closed", "resolved"):
        return {"status": None, "label": None, "remaining_minutes": None}

    d = deadline if deadline.tzinfo else deadline.replace(tzinfo=timezone.utc)
    n = now if now.tzinfo else now.replace(tzinfo=timezone.utc)

    diff_seconds = (d - n).total_seconds()
    diff_minutes = int(diff_seconds / 60)

    if diff_seconds < 0:
        return {
            "status": "breached",
            "label": "SLA Breached",
            "remaining_minutes": diff_minutes,
        }
    elif diff_seconds <= 2 * 3600:  # within 2 hours
        if diff_minutes < 60:
            time_str = f"{diff_minutes}m"
        else:
            time_str = f"{diff_minutes // 60}h {diff_minutes % 60}m"
        return {
            "status": "breaching_soon",
            "label": f"SLA Breaching in {time_str}",
            "remaining_minutes": diff_minutes,
        }
    else:
        return {
            "status": "healthy",
            "label": "SLA Healthy",
            "remaining_minutes": diff_minutes,
        }


@router.get("/{user_id}")
async def get_user_member_detail(
    user_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Retrieve full user profile with live workload and aggregations, strictly scoped to caller's organization."""
    org_users = await get_organization_team_members(db, current_user.organization_id)
    user = next((u for u in org_users if u.id == user_id), None)
    if not user:
        raise HTTPException(status_code=404, detail="User not found in this organization")

    accessible_project_ids = await get_accessible_project_ids(
        db,
        current_user,
        organization_id=current_user.organization_id,
    )

    # Fetch assigned tickets scoped to caller's accessible projects in the organization
    tk_res = await db.execute(
        select(Ticket)
        .join(Project, Ticket.project_id == Project.id)
        .where(
            Ticket.assignee_id == user_id,
            Project.organization_id == current_user.organization_id,
            Ticket.project_id.in_(accessible_project_ids),
        )
        .order_by(Ticket.updated_at.desc())
    )
    all_tickets = tk_res.scalars().all()

    # Fetch assigned tasks scoped to caller's accessible projects in the organization
    ts_res = await db.execute(
        select(Task)
        .where(
            Task.assignee_id == user_id,
            Task.organization_id == current_user.organization_id,
            or_(Task.project_id.is_(None), Task.project_id.in_(accessible_project_ids)),
        )
        .order_by(Task.created_at.desc())
    )
    all_tasks = ts_res.scalars().all()

    # Fetch project memberships scoped to caller's accessible projects
    pm_res = await db.execute(
        select(ProjectMember)
        .join(Project, ProjectMember.project_id == Project.id)
        .options(selectinload(ProjectMember.project))
        .where(
            ProjectMember.user_id == user_id,
            Project.organization_id == current_user.organization_id,
            ProjectMember.project_id.in_(accessible_project_ids),
        )
    )
    memberships = pm_res.scalars().all()
    projects = [
        {
            "id": m.project.id,
            "name": m.project.name,
            "key": m.project.key,
            "role": m.role,
            "status": m.project.status,
        }
        for m in memberships if m.project
    ]

    now = datetime.now(timezone.utc)

    # Filter tickets
    open_tickets = [t for t in all_tickets if (t.status or "").lower() not in ("closed", "resolved")]
    blockers = [t for t in open_tickets if (t.severity or "").lower() in ("blocker", "critical")]

    # Tasks breakdown
    open_tasks = [t for t in all_tasks if (t.status or "").lower() not in ("done", "cancelled")]
    due_soon_cutoff = now + timedelta(days=2)
    due_soon_count = 0
    overdue_count = 0
    task_counts_by_status: Dict[str, int] = {}

    for t in open_tasks:
        s = (t.status or "todo").lower()
        task_counts_by_status[s] = task_counts_by_status.get(s, 0) + 1
        if t.due_date:
            due_dt = t.due_date if t.due_date.tzinfo else t.due_date.replace(tzinfo=timezone.utc)
            if due_dt < now:
                overdue_count += 1
            elif due_dt <= due_soon_cutoff:
                due_soon_count += 1

    workload_val = compute_member_workload(len(open_tickets), len(open_tasks), len(blockers))

    # Evaluate presence & availability using unified domain definitions
    has_ws = ws_manager.is_user_connected(user_id)
    user_set = ws_manager.get_user_status(user_id)
    presence = compute_user_presence(user, has_ws, now, user_set_status=user_set)
    is_active_account = bool(user.is_active)
    is_avail = is_member_available(is_active_account, presence, user_set_status=user_set)
    account_state = "active" if is_active_account else "inactive"

    return {
        "id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "display_name": user.display_name,
        "phone": user.phone,
        "slack_handle": user.slack_handle,
        "role": user.role,
        "title": user.title,  # Real value or None, no demo fallbacks
        "department": user.department,  # Real value or None
        "avatar_url": None if (user.avatar_url and "dicebear.com" in user.avatar_url.lower()) else refresh_avatar_url(user.avatar_url),
        "is_active": is_active_account,
        "account_state": account_state,
        "presence": presence.value,
        "user_set_status": user_set,
        "is_available": is_avail,
        "timezone": user.timezone,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "joined_date": user.created_at.isoformat() if user.created_at else None,
        "last_active": user.last_active_at.isoformat() if user.last_active_at else None,
        "last_active_at": user.last_active_at.isoformat() if user.last_active_at else None,
        "on_call_role": user.on_call_role,
        "bio": extract_user_bio(user),
        "workload_percentage": workload_val,
        "workload": {
            "percentage": workload_val,
            "threshold": DEFAULT_WORKLOAD_THRESHOLD,
            "is_overloaded": (workload_val > DEFAULT_WORKLOAD_THRESHOLD) if workload_val is not None else False,
            "active_incidents": len(blockers),
        },
        "projects": projects,
        "active_tickets_count": len(open_tickets),
        "blockers_count": len(blockers),
        "tasks_count": len(open_tasks),
        "tasks_summary": {
            "total_open": len(open_tasks),
            "counts_by_status": task_counts_by_status,
            "due_soon": due_soon_count,
            "overdue": overdue_count,
        },
        "tickets": [
            {
                "id": t.id,
                "ticket_number": t.ticket_number,
                "title": t.title,
                "status": t.status,
                "severity": t.severity,
                "deadline": t.deadline.isoformat() if t.deadline else None,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
                "sla_state": compute_ticket_sla_state(t.deadline, t.status, now),
            }
            for t in open_tickets[:10]
        ],
        "tasks": [
            {
                "id": tk.id,
                "task_number": tk.task_number,
                "title": tk.title,
                "status": tk.status,
                "priority": tk.priority,
                "due_date": tk.due_date.isoformat() if tk.due_date else None,
                "created_at": tk.created_at.isoformat() if tk.created_at else None,
            }
            for tk in open_tasks[:10]
        ],
    }


@router.patch("/{user_id}/role")
async def update_member_role(
    user_id: str,
    payload: UserUpdateRole,
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
):
    """
    Update a team member's role with strict RBAC rules:
    - Caller must have an active Owner or Admin membership in the organization.
    - Target user must belong actively to the same organization.
    - Self-escalation is blocked (admin cannot change their own role or promote themselves).
    - Only an 'owner' can assign the 'owner' role or modify an existing owner's role.
    - Demoting the last active owner of the organization is strictly forbidden.
    - An AuditLog record is written and a workspace WebSocket event is broadcast.
    """
    org_id, caller_role = await _verify_caller_org_admin_or_owner(current_user, db)

    new_role = (payload.role or "").strip().lower()
    valid_roles = {"owner", "admin", "manager", "lead", "developer", "member", "viewer", "employee", "project_manager"}
    if new_role not in valid_roles:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role '{payload.role}'. Must be one of: {', '.join(sorted(valid_roles))}"
        )

    # Fetch target user in same organization (via Membership or legacy User.organization_id)
    u_res = await db.execute(
        select(User).where(
            User.id == user_id,
            or_(
                User.organization_id == org_id,
                User.id.in_(
                    select(Membership.user_id).where(
                        Membership.organization_id == org_id,
                    )
                )
            )
        )
    )
    target_user = u_res.scalars().first()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found in this organization")

    # Verify target membership status in this organization
    m_all_res = await db.execute(
        select(Membership).where(
            Membership.user_id == target_user.id,
            Membership.organization_id == org_id,
        )
    )
    target_memberships = m_all_res.scalars().all()
    if target_memberships:
        target_membership = next((m for m in target_memberships if m.status == "active"), None)
        if not target_membership:
            raise HTTPException(
                status_code=400,
                detail="Cannot update role for a suspended or inactive organization membership.",
            )
        old_role = (target_membership.role or "member").strip().lower()
    else:
        if target_user.organization_id != org_id:
            raise HTTPException(status_code=404, detail="User not found in this organization")
        target_membership = None
        old_role = (target_user.role or "member").strip().lower()

    if not target_user.is_active:
        raise HTTPException(
            status_code=400,
            detail="Cannot update role for an inactive user account.",
        )

    # Disallow non-owners from promoting anyone to owner or modifying an existing owner's role
    if new_role == "owner" and caller_role != "owner":
        raise HTTPException(status_code=403, detail="Only workspace owners can promote members to owner")

    if old_role == "owner" and caller_role != "owner":
        raise HTTPException(status_code=403, detail="Only workspace owners can modify an owner's role")

    # Disallow self-escalation / self role changes by admin
    if current_user.id == target_user.id and caller_role != "owner":
        raise HTTPException(status_code=403, detail="Self-escalation of roles is forbidden")

    # Prevent demoting the last owner (lock active owner memberships to guard against concurrent races)
    if old_role == "owner" and new_role != "owner":
        other_owner_mem_res = await db.execute(
            select(Membership.id)
            .where(
                Membership.organization_id == org_id,
                Membership.role == "owner",
                Membership.status == "active",
                Membership.user_id != target_user.id,
            )
            .with_for_update()
        )
        other_active_owners = other_owner_mem_res.scalars().all()
        if len(other_active_owners) == 0:
            # Also check legacy owners without Membership rows excluding target_user
            other_legacy_res = await db.execute(
                select(User.id).where(
                    User.organization_id == org_id,
                    User.role == "owner",
                    User.is_active.is_(True),
                    User.id != target_user.id,
                    ~User.id.in_(
                        select(Membership.user_id).where(Membership.organization_id == org_id)
                    ),
                )
            )
            if len(other_legacy_res.scalars().all()) == 0:
                raise HTTPException(status_code=400, detail="Cannot demote the last organization owner")

    if target_membership:
        target_membership.role = new_role
    if target_user.organization_id == org_id:
        target_user.role = new_role

    now = datetime.now(timezone.utc)

    # Audit logging
    logger.info(
        "AUDIT: Member role changed. Target user: %s, Org: %s, Old role: %s, New role: %s, Actor: %s (%s)",
        target_user.id, org_id, old_role, new_role, current_user.id, current_user.email
    )

    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=org_id,
            actor_id=current_user.id,
            action="member_role_updated",
            details=(
                f"Role changed for {target_user.full_name} ({target_user.email}) "
                f"from '{old_role}' to '{new_role}'"
            ),
            created_at=now,
        )
    )

    # If there is a project in the organization, record ProjectActivity
    p_res = await db.execute(
        select(Project.id).where(Project.organization_id == org_id).limit(1)
    )
    proj_id = p_res.scalars().first()
    if proj_id:
        act = ProjectActivity(
            project_id=proj_id,
            actor_id=current_user.id,
            action="role_change",
            category="members",
            target_type="member",
            target_id=target_user.id,
            target_title=target_user.full_name,
            details=f"Role changed from '{old_role}' to '{new_role}' by {current_user.full_name}",
        )
        db.add(act)

    await db.commit()
    await db.refresh(target_user)

    await ws_manager.broadcast(
        org_id,
        "member_role_updated",
        {
            "user_id": target_user.id,
            "old_role": old_role,
            "new_role": new_role,
            "actor_id": current_user.id,
            "updated_at": now.isoformat(),
        },
    )

    return {
        "success": True,
        "message": f"Updated role to {new_role}",
        "previous_role": old_role,
        "updated_role": new_role,
        "user": {
            "id": target_user.id,
            "full_name": target_user.full_name,
            "email": target_user.email,
            "role": new_role,
        }
    }
