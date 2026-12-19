"""
Workspace Settings router — Enterprise Database Driven Implementation.
Persists workspace governance, SLA policies, notification channels, and appearance configs
in the WorkspaceSetting and Organization models, strictly isolated by tenant organization and protected by RBAC.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import settings
from backend.app.core.security import decode_jwt_token
from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user, oauth2_scheme, require_roles
from backend.app.models import AuditLog, Membership, Organization, Project, ProjectMember, User, WorkspaceSetting
from backend.app.services.auth_sessions import is_auth_session_active
from backend.app.services.legal_service import get_user_legal_status
from backend.app.services.membership_auth import (
    get_user_org_role_sync,
    normalize_org_role,
    resolve_user_membership_context,
)
from backend.app.utils.email_validation import validate_and_normalize_email
from backend.app.services.rbac_metadata import build_rbac_metadata_payload
from backend.app.services.sla import parse_and_validate_sla_thresholds
from backend.app.services.storage_service import (
    StorageError,
    build_binary_response,
    build_org_logo_key,
    build_org_logo_prefix,
    raise_post_commit_cleanup_failure,
    storage_service,
    validate_storage_configuration,
)
from backend.app.utils.address_builder import (
    build_public_url,
    generate_org_logo_signed_url,
    verify_org_logo_signature,
)
from backend.app.utils.image_validation import validate_image_signature

router = APIRouter()
logger = logging.getLogger("tronix.settings")

ORG_LOGOS_DIR = os.path.abspath(os.path.join(settings.UPLOAD_DIR, "org_logos"))
MAX_LOGO_BYTES = 2 * 1024 * 1024  # 2 MB
SLUG_REGEX = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
INDUSTRY_OTHER_REGEX = re.compile(r"^[A-Za-z0-9 &/'\.\-]+$")


class WorkspaceSettingsUpdate(BaseModel):
    name: Optional[str] = None
    slug: Optional[str] = None
    industry: Optional[str] = None
    industry_other: Optional[str] = None
    size_range: Optional[str] = None
    working_schedule: Optional[str] = None
    timezone: Optional[str] = None
    holidays_observed: Optional[int] = None
    pause_on_hold: Optional[bool] = None
    support_email: Optional[str] = None


def _require_org_id(current_user: User) -> str:
    if not current_user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "organization_required", "message": "User has no associated organization workspace."},
        )
    return current_user.organization_id


async def _delete_org_logo_files(org_id: str, exclude_key: Optional[str] = None) -> None:
    await storage_service.delete_prefix(
        build_org_logo_prefix(org_id),
        exclude_key=exclude_key,
        legacy_dir=ORG_LOGOS_DIR,
        legacy_prefix=f"logo_{org_id}_",
    )


def _validate_industry_other_value(raw: Optional[str]) -> str:
    if raw is None or not raw.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Specify your industry is required when 'Other' is selected.",
        )
    for ch in raw:
        code = ord(ch)
        if code < 32 or (127 <= code <= 159):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Industry contains invalid control characters.",
            )
    if raw.startswith(" ") or raw.endswith(" "):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Industry cannot have leading or trailing spaces.",
        )
    normalized = re.sub(r"[ \t]+", " ", raw)
    if not INDUSTRY_OTHER_REGEX.match(normalized):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Industry can only contain letters, numbers, spaces, and basic punctuation (&, -, /, ', .).",
        )
    if len(normalized) < 2 or len(normalized) > 60:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Industry must be between 2 and 60 characters.",
        )
    return normalized


async def _get_active_members_count(org_id: str, db: AsyncSession) -> int:
    res = await db.execute(
        select(func.count(Membership.id)).where(
            Membership.organization_id == org_id,
            Membership.status == "active",
        )
    )
    return int(res.scalar() or 0)


def _serialize_workspace_settings(
    org: Organization,
    setting: WorkspaceSetting,
    active_members_count: int,
    status_value: Optional[str] = None,
) -> Dict[str, Any]:
    updated = setting.updated_at or org.updated_at
    logo_url = generate_org_logo_signed_url(org.id) if org.logo_path else None
    payload: Dict[str, Any] = {
        "organization_id": org.id,
        "name": org.name,
        "slug": org.slug,
        "logo_path": logo_url,
        "industry": org.industry,
        "industry_other": org.industry_other,
        "size_range": org.size_range,
        "plan": org.plan,
        "active_members_count": active_members_count,
        "working_schedule": setting.working_schedule,
        "timezone": setting.timezone,
        "holidays_observed": setting.holidays_observed,
        "pause_on_hold": setting.pause_on_hold,
        "support_email": getattr(org, "support_email", None),
        "created_at": org.created_at.isoformat() if org.created_at else None,
        "updated_at": updated.isoformat() if updated else None,
    }
    if status_value is not None:
        payload["status"] = status_value
    return payload


async def _get_or_create_setting(org_id: str, db: AsyncSession) -> WorkspaceSetting:
    res = await db.execute(select(WorkspaceSetting).where(WorkspaceSetting.organization_id == org_id))
    setting = res.scalars().first()
    if not setting:
        setting = WorkspaceSetting(
            organization_id=org_id,
            working_schedule="24x7 Continuous Tier-1 Operations",
            timezone="UTC",
            holidays_observed=0,
            pause_on_hold=True,
            sla_config="{}",
            notification_config=json.dumps({
                "p0_created": {"email": True, "in_app": True, "slack": True},
                "sla_breached": {"email": True, "in_app": True, "slack": True},
            }),
            appearance_config=json.dumps({
                "theme": "light",
                "accent_color": "#6040F0",
                "density": "comfortable",
                "sidebar_mode": "expanded",
                "high_contrast": False,
                "compact_tables": False,
            }),
        )
        db.add(setting)
        await db.commit()
        await db.refresh(setting)
    return setting


@router.get("/workspace")
async def get_workspace_settings(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Retrieve persisted workspace configuration and organization identity for the active tenant."""
    org_id = _require_org_id(current_user)
    res = await db.execute(select(Organization).where(Organization.id == org_id))
    org = res.scalars().first()
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found.")

    setting = await _get_or_create_setting(org_id, db)
    active_members_count = await _get_active_members_count(org_id, db)
    return _serialize_workspace_settings(org, setting, active_members_count)


@router.patch("/workspace")
async def update_workspace_settings(
    payload: WorkspaceSettingsUpdate,
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Update workspace parameters for the active tenant (Requires Owner or Admin role)."""
    org_id = _require_org_id(current_user)
    res = await db.execute(select(Organization).where(Organization.id == org_id))
    org = res.scalars().first()
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found.")

    changed_fields = []

    if payload.name is not None:
        clean_name = payload.name.strip()
        if len(clean_name) < 2 or len(clean_name) > 100:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Workspace name must be between 2 and 100 characters.",
            )
        if any(ord(ch) < 32 or (127 <= ord(ch) <= 159) for ch in clean_name):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Workspace name contains invalid control characters.",
            )
        if clean_name != org.name:
            org.name = clean_name
            changed_fields.append("name")

    if payload.slug is not None:
        clean_slug = payload.slug.strip().lower()
        if len(clean_slug) < 2 or len(clean_slug) > 100 or not SLUG_REGEX.match(clean_slug):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Workspace slug must be 2–100 characters of lowercase letters, numbers, and single hyphens.",
            )
        existing_slug = await db.execute(
            select(Organization.id).where(Organization.slug == clean_slug, Organization.id != org.id)
        )
        if existing_slug.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This workspace URL slug is already in use by another organization.",
            )
        if clean_slug != org.slug:
            org.slug = clean_slug
            changed_fields.append("slug")

    if payload.industry is not None:
        clean_industry = payload.industry.strip().lower() or None
        if clean_industry != org.industry:
            org.industry = clean_industry
            changed_fields.append("industry")
        if clean_industry != "other" and org.industry_other is not None:
            org.industry_other = None
            changed_fields.append("industry_other")

    if (org.industry or "").lower() == "other":
        if payload.industry_other is not None or payload.industry is not None:
            validated_other = _validate_industry_other_value(
                payload.industry_other if payload.industry_other is not None else org.industry_other
            )
            if validated_other != org.industry_other:
                org.industry_other = validated_other
                changed_fields.append("industry_other")
    elif payload.industry_other is not None:
        org.industry_other = None

    if payload.size_range is not None:
        clean_size = payload.size_range.strip() or None
        if clean_size and len(clean_size) > 50:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Organization size range must not exceed 50 characters.",
            )
        if clean_size != org.size_range:
            org.size_range = clean_size
            changed_fields.append("size_range")

    setting = await _get_or_create_setting(org_id, db)

    if "support_email" in payload.model_fields_set:
        caller_org_role = normalize_org_role(get_user_org_role_sync(current_user, org_id))
        if caller_org_role != "owner":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the organization owner can configure the organization support email.",
            )
        raw_support_email = (payload.support_email or "").strip()
        if not raw_support_email:
            if org.support_email is not None:
                org.support_email = None
                changed_fields.append("support_email")
        else:
            try:
                normalized_support_email = validate_and_normalize_email(raw_support_email)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Organization support email must be a valid email address.",
                )
            if normalized_support_email != org.support_email:
                org.support_email = normalized_support_email
                changed_fields.append("support_email")

    if payload.working_schedule is not None:
        clean_schedule = payload.working_schedule.strip()
        if not clean_schedule or len(clean_schedule) > 255:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Working schedule must be between 1 and 255 characters.",
            )
        if clean_schedule != setting.working_schedule:
            setting.working_schedule = clean_schedule
            changed_fields.append("working_schedule")

    if payload.timezone is not None:
        clean_tz = payload.timezone.strip()
        if not clean_tz:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Timezone is required.",
            )
        try:
            ZoneInfo(clean_tz)
        except (ZoneInfoNotFoundError, Exception):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid IANA timezone: '{clean_tz}'.",
            )
        if clean_tz != setting.timezone:
            setting.timezone = clean_tz
            changed_fields.append("timezone")

    if payload.holidays_observed is not None:
        if payload.holidays_observed < 0 or payload.holidays_observed > 366:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Holidays observed must be between 0 and 366.",
            )
        if payload.holidays_observed != setting.holidays_observed:
            setting.holidays_observed = payload.holidays_observed
            changed_fields.append("holidays_observed")

    if payload.pause_on_hold is not None:
        if bool(payload.pause_on_hold) != bool(setting.pause_on_hold):
            setting.pause_on_hold = bool(payload.pause_on_hold)
            changed_fields.append("pause_on_hold")

    # Keep any existing sla_config JSON synchronized with canonical scheduler columns
    if setting.sla_config:
        try:
            sla_cfg = json.loads(setting.sla_config)
            if isinstance(sla_cfg, dict) and sla_cfg.get("configured"):
                sla_cfg["working_schedule"] = setting.working_schedule
                sla_cfg["timezone"] = setting.timezone
                sla_cfg["holidays_observed"] = setting.holidays_observed
                sla_cfg["pause_on_hold"] = setting.pause_on_hold
                setting.sla_config = json.dumps(sla_cfg)
        except Exception:
            pass

    now = datetime.now(timezone.utc)
    org.updated_at = now
    setting.updated_at = now

    if changed_fields:
        db.add(
            AuditLog(
                id=f"aud_{uuid.uuid4().hex[:8]}",
                organization_id=org.id,
                actor_id=current_user.id,
                action="workspace_settings_updated",
                details=f"Updated workspace settings fields: {', '.join(changed_fields)}",
                created_at=now,
            )
        )

    await db.commit()
    await db.refresh(org)
    await db.refresh(setting)

    active_members_count = await _get_active_members_count(org.id, db)
    return _serialize_workspace_settings(org, setting, active_members_count, status_value="updated")


@router.post("/workspace/logo")
async def upload_workspace_logo(
    file: UploadFile = File(...),
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Upload and re-encode workspace organization logo (Requires Owner or Admin role)."""
    org_id = _require_org_id(current_user)
    res = await db.execute(select(Organization).where(Organization.id == org_id))
    org = res.scalars().first()
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found.")

    content = await file.read()
    if len(content) > MAX_LOGO_BYTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Logo file size exceeds the maximum allowed 2MB limit.",
        )

    img_fmt = validate_image_signature(content)

    try:
        from PIL import Image, ImageOps
        image = Image.open(io.BytesIO(content))
        image.verify()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Corrupted or invalid image data.",
        )

    image = Image.open(io.BytesIO(content))
    try:
        image = ImageOps.exif_transpose(image)
    except Exception:
        pass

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
    else:
        image.save(out_buffer, format="WEBP", quality=85)

    reencoded = out_buffer.getvalue()
    ts_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    filename = f"logo_{org.id}_{ts_ms:013d}{uuid.uuid4().hex[:8]}.{ext}"
    object_key = build_org_logo_key(org.id, filename)
    content_type = "image/jpeg" if ext in ("jpg", "jpeg") else ("image/png" if ext == "png" else "image/webp")

    try:
        await storage_service.put_bytes(
            object_key,
            reencoded,
            content_type=content_type,
        )
    except StorageError as exc:
        raise exc.to_http_exception()

    now = datetime.now(timezone.utc)
    org.logo_path = generate_org_logo_signed_url(org.id)
    org.updated_at = now
    setting = await _get_or_create_setting(org.id, db)

    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=org.id,
            actor_id=current_user.id,
            action="workspace_logo_updated",
            details="Updated workspace organization logo",
            created_at=now,
        )
    )
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        try:
            await storage_service.delete(object_key)
        except Exception:
            pass
        raise
    await db.refresh(org)

    try:
        await _delete_org_logo_files(org.id, exclude_key=object_key)
    except StorageError as exc:
        logger.warning("Failed to clean up previous workspace logo object(s) for org %s: %s", org.id, exc.code)

    active_members_count = await _get_active_members_count(org.id, db)
    return _serialize_workspace_settings(org, setting, active_members_count, status_value="updated")


@router.delete("/workspace/logo")
async def delete_workspace_logo(
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Remove workspace organization logo and revert to initials emblem (Requires Owner or Admin role)."""
    org_id = _require_org_id(current_user)
    res = await db.execute(select(Organization).where(Organization.id == org_id))
    org = res.scalars().first()
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found.")

    try:
        validate_storage_configuration()
    except StorageError as exc:
        raise exc.to_http_exception() from exc
    now = datetime.now(timezone.utc)
    org.logo_path = None
    org.updated_at = now
    setting = await _get_or_create_setting(org.id, db)

    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=org.id,
            actor_id=current_user.id,
            action="workspace_logo_removed",
            details="Removed workspace organization logo",
            created_at=now,
        )
    )
    await db.commit()
    await db.refresh(org)

    try:
        await _delete_org_logo_files(org.id)
    except StorageError as exc:
        raise_post_commit_cleanup_failure("Workspace logo", org.id, exc)

    active_members_count = await _get_active_members_count(org.id, db)
    return _serialize_workspace_settings(org, setting, active_members_count, status_value="updated")


@router.get("/workspace/logo/{org_id}")
async def get_workspace_logo_file(
    org_id: str,
    request: Request,
    sig: Optional[str] = None,
    exp: Optional[int] = None,
    bearer_token: Optional[str] = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
):
    """Serve organization logo through an expiring signed URL or active tenant-verified access session."""
    authorized = False
    cookie_token = request.cookies.get(settings.AUTH_COOKIE_ACCESS_NAME)
    effective_token = bearer_token if (bearer_token and bearer_token not in ("null", "undefined")) else cookie_token

    if sig and verify_org_logo_signature(org_id, sig, exp=exp):
        authorized = True
    elif effective_token:
        try:
            payload = decode_jwt_token(effective_token, expected_type="access")
            uid = payload.get("sub")
            if uid:
                u_res = await db.execute(select(User).where(User.id == uid))
                logo_user = u_res.scalars().first()
                if logo_user and logo_user.is_active:
                    token_tv = payload.get("tv")
                    sid = payload.get("sid")
                    tv_ok = token_tv is None or int(token_tv) == int(getattr(logo_user, "token_version", 0) or 0)
                    sid_ok = (not sid) or await is_auth_session_active(db, str(sid), logo_user.id)
                    if tv_ok and sid_ok:
                        legal_status = await get_user_legal_status(logo_user.id, db, settings)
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
                        auth_ctx = await resolve_user_membership_context(
                            logo_user,
                            db=db,
                            target_org_id=org_id,
                            check_pending_invite=True,
                        )
                        if auth_ctx.authorized:
                            authorized = True
        except HTTPException:
            raise
        except Exception:
            authorized = False

    if not authorized:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid signature required to access workspace logo.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    logo_path_val = (
        await db.execute(select(Organization.logo_path).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if not logo_path_val:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace logo not found.")

    try:
        obj = await storage_service.get_latest_by_prefix(
            build_org_logo_prefix(org_id),
            legacy_dir=ORG_LOGOS_DIR,
            legacy_prefix=f"logo_{org_id}_",
        )
    except StorageError as exc:
        raise exc.to_http_exception()

    if not obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace logo not found.")

    ext = os.path.splitext(obj.key)[1].lower()
    media_type = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/png" if ext == ".png" else "image/webp")

    return build_binary_response(
        obj,
        inline=True,
        media_type_override=media_type,
        cache_control="private, max-age=3600",
    )


@router.get("/sla")
async def get_sla_configuration(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Retrieve current SLA policy engine and threshold settings scoped to user's organization."""
    res = await db.execute(
        select(WorkspaceSetting).where(WorkspaceSetting.organization_id == current_user.organization_id)
    )
    setting = res.scalars().first()
    if not setting or not setting.sla_config:
        return {"configured": False}

    try:
        cfg = json.loads(setting.sla_config)
    except Exception:
        cfg = {}

    if not cfg or not cfg.get("configured", False):
        return {"configured": False}

    cfg["working_schedule"] = cfg.get("working_schedule") or setting.working_schedule
    cfg["timezone"] = cfg.get("timezone") or setting.timezone
    cfg["holidays_observed"] = cfg.get("holidays_observed") if "holidays_observed" in cfg else setting.holidays_observed
    cfg["pause_on_hold"] = cfg.get("pause_on_hold") if "pause_on_hold" in cfg else setting.pause_on_hold
    warn_c, urg_c, is_def_t = parse_and_validate_sla_thresholds(cfg.get("thresholds"), strict=False)
    cfg["thresholds"] = {
        "warning_consumed_pct": warn_c,
        "urgent_consumed_pct": urg_c,
        "breach_consumed_pct": 100,
        "is_default": is_def_t,
    }
    return cfg


@router.patch("/sla")
async def update_sla_configuration(
    payload: Dict[str, Any],
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Update SLA policy engine configuration (Requires Admin or Owner role)."""
    res = await db.execute(
        select(WorkspaceSetting).where(WorkspaceSetting.organization_id == current_user.organization_id)
    )
    setting = res.scalars().first()
    if not setting:
        setting = WorkspaceSetting(organization_id=current_user.organization_id)
        db.add(setting)

    try:
        cfg = json.loads(setting.sla_config or "{}")
    except Exception:
        cfg = {}

    # Extract and update top-level scheduler fields if present
    if "working_schedule" in payload and payload["working_schedule"] is not None:
        setting.working_schedule = str(payload.pop("working_schedule")).strip()
    if "timezone" in payload and payload["timezone"] is not None:
        tz_val = str(payload.pop("timezone")).strip()
        try:
            ZoneInfo(tz_val)
        except (ZoneInfoNotFoundError, Exception):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid IANA timezone '{tz_val}'.",
            )
        setting.timezone = tz_val
    if "holidays_observed" in payload and payload["holidays_observed"] is not None:
        setting.holidays_observed = int(payload.pop("holidays_observed"))
    if "pause_on_hold" in payload and payload["pause_on_hold"] is not None:
        setting.pause_on_hold = bool(payload.pop("pause_on_hold"))
    if "thresholds" in payload and payload["thresholds"] is not None:
        try:
            warn_c, urg_c, is_def_t = parse_and_validate_sla_thresholds(payload["thresholds"], strict=True)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            )
        payload["thresholds"] = {
            "warning_consumed_pct": warn_c,
            "urgent_consumed_pct": urg_c,
            "breach_consumed_pct": 100,
            "is_default": is_def_t,
        }

    payload["configured"] = True
    cfg.update(payload)
    if isinstance(cfg.get("holidays"), list):
        setting.holidays_observed = len(cfg["holidays"])
    now = datetime.now(timezone.utc)
    setting.sla_config = json.dumps(cfg)
    setting.updated_at = now
    eff_warn, eff_urg, eff_is_def = parse_and_validate_sla_thresholds(cfg.get("thresholds"), strict=False)
    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=current_user.organization_id,
            actor_id=current_user.id,
            action="sla_policy_updated",
            details=json.dumps({
                "working_schedule": setting.working_schedule,
                "timezone": setting.timezone,
                "pause_on_hold": setting.pause_on_hold,
                "holidays_observed": setting.holidays_observed,
                "warning_consumed_pct": eff_warn,
                "urgent_consumed_pct": eff_urg,
                "thresholds_is_default": eff_is_def,
            }),
            created_at=now,
        )
    )
    await db.commit()

    cfg["working_schedule"] = setting.working_schedule
    cfg["timezone"] = setting.timezone
    cfg["holidays_observed"] = setting.holidays_observed
    cfg["pause_on_hold"] = setting.pause_on_hold
    return {"status": "success", "config": cfg}


@router.post("/sla")
async def create_sla_configuration(
    payload: Dict[str, Any],
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Create or initialize SLA policy (Requires Admin or Owner role)."""
    return await update_sla_configuration(payload, current_user, db)


@router.delete("/sla")
async def delete_sla_configuration(
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Delete/reset SLA policy configuration (Requires Admin or Owner role)."""
    res = await db.execute(
        select(WorkspaceSetting).where(WorkspaceSetting.organization_id == current_user.organization_id)
    )
    setting = res.scalars().first()
    if setting:
        now = datetime.now(timezone.utc)
        setting.sla_config = "{}"
        setting.updated_at = now
        db.add(
            AuditLog(
                id=f"aud_{uuid.uuid4().hex[:8]}",
                organization_id=current_user.organization_id,
                actor_id=current_user.id,
                action="sla_policy_deleted",
                details="Reset organization SLA policy configuration",
                created_at=now,
            )
        )
        await db.commit()
    return {"status": "success", "message": "SLA policy deleted."}


@router.get("/notifications")
async def get_notification_preferences(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Retrieve omnichannel notification and broadcast rules."""
    setting = await _get_or_create_setting(current_user.organization_id, db)
    try:
        return json.loads(setting.notification_config or "{}")
    except Exception:
        return {}


@router.patch("/notifications")
async def update_notification_preferences(
    payload: Dict[str, Any],
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Update notification preferences (Requires Admin or Owner role)."""
    setting = await _get_or_create_setting(current_user.organization_id, db)
    try:
        cfg = json.loads(setting.notification_config or "{}")
    except Exception:
        cfg = {}

    cfg.update(payload)
    setting.notification_config = json.dumps(cfg)
    setting.updated_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": "success", "config": cfg}


@router.get("/appearance")
async def get_appearance_settings(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Retrieve theme and visual display preferences."""
    setting = await _get_or_create_setting(current_user.organization_id, db)
    try:
        return json.loads(setting.appearance_config or "{}")
    except Exception:
        return {}


@router.patch("/appearance")
async def update_appearance_settings(
    payload: Dict[str, Any],
    current_user: User = Depends(require_roles(["owner", "admin"])),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Update organization appearance and theme settings (Requires Admin or Owner role)."""
    org_id = _require_org_id(current_user)
    setting = await _get_or_create_setting(org_id, db)
    try:
        cfg = json.loads(setting.appearance_config or "{}")
    except Exception:
        cfg = {}

    cfg.update(payload)
    setting.appearance_config = json.dumps(cfg)
    now = datetime.now(timezone.utc)
    setting.updated_at = now
    db.add(
        AuditLog(
            id=f"aud_{uuid.uuid4().hex[:8]}",
            organization_id=org_id,
            actor_id=current_user.id,
            action="workspace_appearance_updated",
            details="Updated workspace appearance preferences",
            created_at=now,
        )
    )
    await db.commit()
    return {"status": "success", "config": cfg}


@router.get("/rbac")
async def get_rbac_metadata(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Read-only RBAC metadata endpoint for the caller's active organization.
    Returns canonical organization/project role definitions, the verified 11-module permission matrix,
    and real active member counts scoped strictly to the caller's organization.
    """
    org_id = _require_org_id(current_user)

    # Verify active organization membership via shared helper (never rely on stale User.role if suspended)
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

    org_res = await db.execute(select(Organization).where(Organization.id == org_id))
    org = org_res.scalars().first()
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found.")

    # Aggregate real active member counts by role (excluding suspended memberships & inactive users)
    mem_rows = await db.execute(
        select(Membership.user_id, Membership.role, Membership.status, User.is_active)
        .join(User, Membership.user_id == User.id)
        .where(Membership.organization_id == org_id)
    )
    seen_user_ids = set()
    raw_role_counts: Dict[str, int] = {}
    for uid, m_role, m_status, user_active in mem_rows.all():
        seen_user_ids.add(uid)
        if m_status == "active" and user_active:
            role_key = (m_role or "member").strip().lower()
            raw_role_counts[role_key] = raw_role_counts.get(role_key, 0) + 1

    # Include legacy users bound to org_id who have no Membership row yet
    legacy_rows = await db.execute(
        select(User.id, User.role).where(
            User.organization_id == org_id,
            User.is_active.is_(True),
        )
    )
    for uid, u_role in legacy_rows.all():
        if uid not in seen_user_ids:
            seen_user_ids.add(uid)
            role_key = (u_role or "member").strip().lower()
            raw_role_counts[role_key] = raw_role_counts.get(role_key, 0) + 1

    # Aggregate real project-level role assignment counts scoped strictly to org_id
    pm_rows = await db.execute(
        select(ProjectMember.role, func.count(ProjectMember.id))
        .join(Project, ProjectMember.project_id == Project.id)
        .where(Project.organization_id == org_id)
        .group_by(ProjectMember.role)
    )
    project_role_counts: Dict[str, int] = {}
    for p_role, cnt in pm_rows.all():
        key = (p_role or "developer").strip().lower()
        project_role_counts[key] = project_role_counts.get(key, 0) + int(cnt or 0)

    return build_rbac_metadata_payload(
        organization_id=org.id,
        organization_name=org.name,
        caller_role=caller_role,
        raw_role_counts=raw_role_counts,
        project_role_counts=project_role_counts,
    )
