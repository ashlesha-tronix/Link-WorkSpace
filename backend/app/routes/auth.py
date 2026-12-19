import hmac
import re
import uuid
import time
import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional
from urllib.parse import quote, urlencode
from fastapi import APIRouter, Depends, HTTPException, status, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from jose import jwt, JWTError

from backend.app.core.config import settings
from backend.app.core.security import verify_session_csrf_token
from backend.app.utils.db_errors import is_unique_constraint_violation
from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user
from backend.app.models import AuthRefreshToken, AuthSession, OAuthLoginState, User, Organization, Membership
from backend.app.schemas import (
    UserCreate, UserRead, RegistrationResponse, Token, TokenRefreshRequest,
    OnboardingCompleteResponse, UserMembershipRead, OrganizationSummary,
    SwitchOrganizationRequest,
)
from backend.app.services.google_oauth import (
    GoogleOAuthError,
    build_google_authorization_url,
    generate_pkce_pair,
    google_oauth_service,
    sanitize_post_auth_redirect,
    validate_google_oauth_config,
)
from backend.app.services.email_service import email_service, validate_brevo_config
from backend.app.services.email_templates import (
    build_frontend_url,
    render_password_reset_email,
    render_verification_email,
)
from backend.app.services.auth_sessions import (
    build_http_exception_response,
    clear_auth_cookies,
    create_auth_session_and_tokens,
    ensure_session_csrf_cookie_and_header,
    resolve_active_session_id_for_csrf,
    revoke_all_user_sessions,
    revoke_session,
    rotate_refresh_token,
    set_access_cookie,
    set_auth_cookies,
)
from backend.app.middleware.csrf import is_trusted_origin
from backend.app.services.membership_auth import resolve_user_membership_context
from backend.app.services.legal_service import (
    LegalAcceptanceValidationError,
    get_active_legal_policies,
    get_user_legal_status,
    persist_policy_acceptances,
    validate_policy_acceptance_submission,
)
from backend.app.utils.address_builder import generate_org_logo_signed_url
from backend.app.utils.email_validation import TrimmedEmailStr, normalize_email_for_lookup
from backend.app.utils.user_prefs import extract_user_bio, extract_user_appearance
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import selectinload, joinedload 
from backend.app.middleware.query_counter import get_current_query_count
from backend.app.middleware.rate_limiter import login_attempt_throttle

logger = logging.getLogger("api.auth")
from backend.app.core.security import (
    get_password_hash,
    verify_password,
    create_access_token,
    create_refresh_token,
    decode_jwt_token,
    create_password_reset_token,
    create_email_verification_token,
    generate_opaque_token,
    hash_token_sha256,
    verify_password_fingerprint,
    validate_password_strength,
)

router = APIRouter()

_VERIFICATION_RESEND_COOLDOWN_SECONDS = 30
_verification_resend_timestamps: Dict[str, float] = {}


def _check_verification_resend_cooldown(user_id: str) -> Optional[int]:
    if getattr(settings, "is_testing", False):
        return None
    now_ts = time.time()
    last_ts = _verification_resend_timestamps.get(user_id)
    if last_ts is not None:
        elapsed = now_ts - last_ts
        if elapsed < _VERIFICATION_RESEND_COOLDOWN_SECONDS:
            return max(1, int(_VERIFICATION_RESEND_COOLDOWN_SECONDS - elapsed))
    return None


def _record_verification_resend(user_id: str) -> None:
    if len(_verification_resend_timestamps) > 5000:
        _verification_resend_timestamps.clear()
    _verification_resend_timestamps[user_id] = time.time()


async def _issue_and_send_verification_email(user: User, db: AsyncSession) -> tuple[bool, str, Optional[str]]:
    """
    Generate a single-use expiring verification token, persist its SHA-256 hash
    before external I/O, and dispatch via Brevo after DB commit.
    Returns (accepted_by_provider, delivery_state, provider_message_id).
    """
    brevo_cfg = validate_brevo_config()
    if not brevo_cfg.valid:
        return False, brevo_cfg.error_code or "email_delivery_unavailable", None

    frontend_base = settings.resolve_frontend_base_url()
    if not frontend_base:
        return False, "frontend_url_unconfigured", None

    now = datetime.now(timezone.utc)
    expires_delta = timedelta(hours=24)
    raw_token = create_email_verification_token(
        user.id,
        email=user.email,
        expires_delta=expires_delta,
    )
    user.verification_token_hash = hash_token_sha256(raw_token)
    user.verification_token_expires_at = now + expires_delta
    await db.commit()

    verify_url = f"{frontend_base.rstrip('/')}/auth/verify-email?token={quote(raw_token, safe='')}"
    rendered = render_verification_email(
        recipient_name=user.display_name or user.full_name,
        verify_url=verify_url,
        expires_hours=24,
    )
    send_res = await email_service.send_email(
        to_email=user.email,
        to_name=user.display_name or user.full_name,
        subject=rendered.subject,
        html_content=rendered.html_content,
        text_content=rendered.text_content,
        tags=["email_verification"],
        event_tag="email_verification",
    )
    if send_res.accepted:
        _record_verification_resend(user.id)
        return True, send_res.delivery_state, send_res.provider_message_id

    return False, send_res.error_code or send_res.delivery_state, None


class LoginRequest(BaseModel):
    email: TrimmedEmailStr
    password: str


class LoginResponse(BaseModel):
    token_type: str = "cookie"
    session_id: Optional[str] = None
    expires_in: Optional[int] = None
    csrf_token: Optional[str] = None
    user: UserRead


async def build_user_auth_response(user: User, db: AsyncSession) -> UserRead:
    """
    Build standardized user auth response using authoritative Membership resolution.
    Ensures suspended/revoked memberships never surface stale User.role or unauthorized org context.
    """
    insp = sa_inspect(user)
    auth_ctx = await resolve_user_membership_context(user, db=db, check_pending_invite=True)

    user_memberships = [
        UserMembershipRead(
            id=org_item["id"],
            name=org_item["name"],
            role=org_item["role"],
            plan=org_item.get("plan"),
        )
        for org_item in auth_ctx.active_organizations
    ]

    effective_org_id = auth_ctx.organization_id if auth_ctx.authorized else None
    effective_role = auth_ctx.role if auth_ctx.authorized else "member"
    org_required = not auth_ctx.authorized

    org_summary = None
    if effective_org_id:
        org = None
        if "organization" not in insp.unloaded and user.organization is not None and user.organization.id == effective_org_id:
            org = user.organization
        elif auth_ctx.active_memberships:
            for m in auth_ctx.active_memberships:
                if m.organization_id == effective_org_id and m.organization:
                    org = m.organization
                    break

        if not org:
            org_res = await db.execute(select(Organization).where(Organization.id == effective_org_id))
            org = org_res.scalars().first()

        if org:
            org_summary = OrganizationSummary(
                id=org.id,
                name=org.name,
                slug=getattr(org, "slug", None),
                logo_path=generate_org_logo_signed_url(org.id) if getattr(org, "logo_path", None) else None,
                plan=org.plan,
                industry=getattr(org, "industry", None),
                industry_other=getattr(org, "industry_other", None),
            )

    legal_status = await get_user_legal_status(user.id, db, settings)

    return UserRead(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        display_name=user.display_name,
        role=effective_role,
        title=user.title,
        avatar_url=user.avatar_url,
        department=user.department,
        phone=user.phone,
        slack_handle=user.slack_handle,
        is_active=user.is_active,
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
        legal_acceptance_required=bool(legal_status.get("requires_acceptance")),
        legal_policies_published=bool(legal_status.get("policies_published")),
        legal_acceptance_reason=legal_status.get("reason"),
        memberships=user_memberships,
        created_at=user.created_at,
        organization_summary=org_summary,
    )


@router.post("/register", response_model=RegistrationResponse, status_code=status.HTTP_201_CREATED)
async def register(user_in: UserCreate, db: AsyncSession = Depends(get_db)):
    """Register a new user account with hashed password. User has organization_required until onboarding."""
    normalized_email = normalize_email_for_lookup(user_in.email)
    existing_user_res = await db.execute(
        select(User).where(func.lower(User.email) == normalized_email)
    )
    if existing_user_res.scalars().all():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email address already exists.",
        )

    if user_in.organization_name and user_in.organization_name.strip():
        org_name = user_in.organization_name.strip()
        legacy_slug = org_name.lower().replace(" ", "-")
        canonical_slug = re.sub(r"[^a-z0-9]+", "-", org_name.lower()).strip("-") or legacy_slug
        org_conflict_res = await db.execute(
            select(Organization.id).where(
                or_(
                    Organization.slug.in_([legacy_slug, canonical_slug]),
                    func.lower(Organization.name) == org_name.lower(),
                )
            )
        )
        if org_conflict_res.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "organization_conflict",
                    "message": "An organization with this name already exists. Existing organizations can only be joined through an authorized invitation or join request.",
                },
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "onboarding_required_for_organization",
                "message": "Organizations must be created through the authenticated onboarding flow after registration.",
            },
        )

    try:
        accepted_policies = await validate_policy_acceptance_submission(
            db,
            accept_terms=user_in.accept_terms,
            acknowledge_privacy=user_in.acknowledge_privacy,
            terms_version=user_in.terms_version,
            privacy_version=user_in.privacy_version,
            terms_policy_id=user_in.terms_policy_id,
            privacy_policy_id=user_in.privacy_policy_id,
            cfg_settings=settings,
        )
    except LegalAcceptanceValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message, **exc.extra},
        )

    now = datetime.now(timezone.utc)
    new_user = User(
        id=f"usr_{uuid.uuid4().hex[:8]}",
        email=normalized_email,
        hashed_password=get_password_hash(user_in.password),
        full_name=user_in.full_name.strip(),
        role="member",
        title=user_in.title or "Software Engineer",
        department=user_in.department or "Engineering",
        avatar_url=user_in.avatar_url,
        is_active=True,
        email_verified=False,
        onboarding_completed=False,
        organization_id=None,
        created_at=now,
    )
    try:
        db.add(new_user)
        await db.flush()
        if accepted_policies is not None:
            terms_pol, privacy_pol = accepted_policies
            await persist_policy_acceptances(
                db,
                user_id=new_user.id,
                terms_policy=terms_pol,
                privacy_policy=privacy_pol,
                acceptance_source="registration",
                commit=False,
            )
        await db.commit()
        await db.refresh(new_user)
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_constraint_violation(
            exc,
            constraint_names=("uq_users_email_lower", "users_email_key", "ix_users_email"),
            column_tokens=("users.email", "lower(email)"),
        ):
            logger.warning("Registration IntegrityError rolled back safely.")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A user with this email address already exists.",
            )
        raise

    user_payload = await build_user_auth_response(new_user, db)

    email_sent = False
    delivery_status = "not_configured"
    msg = "Account created. Email verification delivery is currently unavailable; please request a verification email after signing in."
    try:
        email_sent, delivery_status, _ = await _issue_and_send_verification_email(new_user, db)
        if email_sent:
            msg = "Account created. Please check your inbox for a verification link."
        elif delivery_status not in ("email_delivery_unavailable", "email_configuration_invalid", "frontend_url_unconfigured"):
            msg = "Account created, but the verification email could not be delivered right now. You can sign in and resend the verification email."
    except Exception as exc:
        logger.warning("Post-registration verification email failed safely: err=%s", type(exc).__name__)
        email_sent = False
        delivery_status = "email_delivery_failed"
        msg = "Account created, but the verification email could not be delivered right now. You can sign in and resend the verification email."

    return RegistrationResponse(
        **user_payload.model_dump(),
        verification_email_sent=email_sent,
        verification_delivery_status=delivery_status,
        message=msg,
    )


@router.post("/login", response_model=LoginResponse)
async def login(request: Request, response: Response, login_data: LoginRequest, db: AsyncSession = Depends(get_db)):
    """Authenticate with email and password to retrieve a secure JWT access token."""
    normalized_email = normalize_email_for_lookup(str(login_data.email))
    await login_attempt_throttle.ensure_allowed(request, normalized_email)

    res = await db.execute(
        select(User)
        .options(joinedload(User.organization), joinedload(User.memberships).joinedload(Membership.organization))
        .where(func.lower(User.email) == normalized_email)
    )
    matched_users = res.unique().scalars().all()
    if len(matched_users) > 1:
        logger.error(
            "Ambiguous legacy email lookup blocked during login (matched_count=%d).",
            len(matched_users),
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "ambiguous_account_email",
                "message": "Authentication cannot proceed because multiple legacy records share this normalized email. Contact your workspace administrator for account remediation.",
            },
        )

    user = matched_users[0] if matched_users else None
    if not user or not verify_password(login_data.password, user.hashed_password):
        await login_attempt_throttle.record_failure(request, normalized_email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        await login_attempt_throttle.record_failure(request, normalized_email)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user account. Contact your workspace administrator.",
        )

    await login_attempt_throttle.clear_failures(request, normalized_email)

    auth_ctx = await resolve_user_membership_context(user, db=db, check_pending_invite=True)
    token_role = auth_ctx.role if auth_ctx.authorized else None
    token_org_id = auth_ctx.organization_id if auth_ctx.authorized else None

    session, access_jwt, raw_refresh, csrf_token = await create_auth_session_and_tokens(
        db,
        user,
        request,
        role=token_role,
        org_id=token_org_id,
    )
    set_auth_cookies(
        response,
        access_jwt=access_jwt,
        raw_refresh_token=raw_refresh,
        csrf_token=csrf_token,
    )

    return LoginResponse(
        token_type="cookie",
        session_id=session.id,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        csrf_token=csrf_token,
        user=await build_user_auth_response(user, db),
    )


@router.get("/csrf")
async def bootstrap_csrf_token(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Bootstrap a session-bound CSRF token for separate frontend/API origins after page
    reload or access-token expiry without exposing HttpOnly authentication tokens.
    """
    origin_header = request.headers.get("origin")
    referer_header = request.headers.get("referer")
    if origin_header and not is_trusted_origin(origin_header, request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "untrusted_origin", "message": "Request origin is not trusted."},
        )
    if not origin_header and referer_header and not is_trusted_origin(referer_header, request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "untrusted_origin", "message": "Request referer origin is not trusted."},
        )

    session_id = await resolve_active_session_id_for_csrf(db, request)
    if not session_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Active authentication session required to issue CSRF token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    csrf_token = ensure_session_csrf_cookie_and_header(request, response, session_id)
    return {"csrf_token": csrf_token, "session_id": session_id}


@router.post("/refresh-token", response_model=LoginResponse)
async def refresh_access_token(
    request: Request,
    response: Response,
    payload: Optional[TokenRefreshRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Atomic refresh token rotation backed by PostgreSQL AuthSession & AuthRefreshToken.
    Reads refresh token from HttpOnly cookie, detects replay of previously consumed tokens
    (immediately revoking the affected session), and rotates cookies.
    """
    cookie_refresh = request.cookies.get(settings.AUTH_COOKIE_REFRESH_NAME)
    raw_refresh = cookie_refresh
    if not raw_refresh and payload and payload.refresh_token:
        raw_refresh = payload.refresh_token.strip() or None

    if not raw_refresh:
        err_resp = build_http_exception_response(
            HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing refresh token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        )
        clear_auth_cookies(err_resp)
        return err_resp

    expected_csrf = (
        (request.cookies.get(settings.AUTH_COOKIE_CSRF_NAME) or "").strip()
        if cookie_refresh
        else None
    )

    try:
        user, session, new_access_jwt, new_raw_refresh, new_csrf = await rotate_refresh_token(
            db, raw_refresh, request, expected_csrf_token=expected_csrf
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            raise
        err_resp = build_http_exception_response(exc)
        clear_auth_cookies(err_resp)
        return err_resp

    set_auth_cookies(
        response,
        access_jwt=new_access_jwt,
        raw_refresh_token=new_raw_refresh,
        csrf_token=new_csrf,
    )

    return LoginResponse(
        token_type="cookie",
        session_id=session.id,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        csrf_token=new_csrf,
        user=await build_user_auth_response(user, db),
    )


@router.post("/switch-organization", response_model=LoginResponse)
async def switch_organization(
    payload: SwitchOrganizationRequest,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Explicitly switch the caller's active organization context to another organization
    where they hold an active membership. Rejects suspended, revoked, or non-member organizations.
    """
    target_org_id = (payload.organization_id or "").strip()
    if not target_org_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "organization_id_required", "message": "Target organization ID is required."},
        )

    auth_ctx = await resolve_user_membership_context(
        current_user,
        db=db,
        target_org_id=target_org_id,
        check_pending_invite=True,
    )
    if not auth_ctx.authorized:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": auth_ctx.reason_code or "cross_org_denied",
                "message": auth_ctx.reason_message or "You do not have an active membership in this organization.",
                "active_organizations": auth_ctx.active_organizations,
            },
        )

    current_user.organization_id = auth_ctx.organization_id
    current_user.role = auth_ctx.role
    await db.commit()
    await db.refresh(current_user)

    res = await db.execute(
        select(User)
        .options(joinedload(User.organization), joinedload(User.memberships).joinedload(Membership.organization))
        .where(User.id == current_user.id)
    )
    refreshed_user = res.unique().scalars().first() or current_user

    session_id = getattr(request.state, "auth_session_id", None)
    if session_id:
        access_jwt = create_access_token(
            subject=refreshed_user.id,
            role=auth_ctx.role,
            org_id=auth_ctx.organization_id,
            email=refreshed_user.email,
            session_id=session_id,
            token_version=int(getattr(refreshed_user, "token_version", 0) or 0),
        )
        # Preserve existing refresh cookie while updating access + session-bound CSRF cookies cleanly
        cookie_refresh = request.cookies.get(settings.AUTH_COOKIE_REFRESH_NAME)
        csrf_token = ensure_session_csrf_cookie_and_header(request, response, str(session_id))
        if cookie_refresh:
            set_auth_cookies(
                response,
                access_jwt=access_jwt,
                raw_refresh_token=cookie_refresh,
                csrf_token=csrf_token,
            )
        else:
            set_access_cookie(response, access_jwt)
    else:
        session, access_jwt, raw_refresh, csrf_token = await create_auth_session_and_tokens(
            db,
            refreshed_user,
            request,
            role=auth_ctx.role,
            org_id=auth_ctx.organization_id,
        )
        session_id = session.id
        set_auth_cookies(
            response,
            access_jwt=access_jwt,
            raw_refresh_token=raw_refresh,
            csrf_token=csrf_token,
        )

    return LoginResponse(
        token_type="cookie",
        session_id=session_id,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        csrf_token=csrf_token,
        user=await build_user_auth_response(refreshed_user, db),
    )


@router.post("/logout")
async def logout_current_session(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Server-side logout for the current device session and clear auth cookies."""
    session_id = None
    access_cookie = request.cookies.get(settings.AUTH_COOKIE_ACCESS_NAME)
    if access_cookie:
        try:
            decoded = decode_jwt_token(access_cookie, expected_type="access")
            session_id = decoded.get("sid")
        except ValueError:
            session_id = None

    if not session_id:
        refresh_cookie = request.cookies.get(settings.AUTH_COOKIE_REFRESH_NAME)
        if refresh_cookie:
            tok_res = await db.execute(
                select(AuthRefreshToken.session_id).where(
                    AuthRefreshToken.token_hash == hash_token_sha256(refresh_cookie)
                )
            )
            session_id = tok_res.scalar_one_or_none()

    if session_id:
        has_auth_cookie = bool(
            request.cookies.get(settings.AUTH_COOKIE_ACCESS_NAME)
            or request.cookies.get(settings.AUTH_COOKIE_REFRESH_NAME)
        )
        if has_auth_cookie:
            cookie_csrf = (request.cookies.get(settings.AUTH_COOKIE_CSRF_NAME) or "").strip()
            if not verify_session_csrf_token(cookie_csrf, str(session_id)):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "csrf_validation_failed",
                        "message": "CSRF token is not bound to the active session.",
                    },
                )
        await revoke_session(db, str(session_id), reason="logout")

    clear_auth_cookies(response)
    return {"success": True, "message": "Signed out successfully."}


@router.post("/logout-all")
async def logout_all_sessions(
    response: Response,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Invalidate all device sessions and active access tokens for the current user."""
    await revoke_all_user_sessions(db, current_user, reason="logout_all")
    clear_auth_cookies(response)
    return {"success": True, "message": "All active sessions have been signed out."}


@router.get("/sessions")
async def list_active_sessions(
    request: Request,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """List active non-revoked device sessions for the authenticated user."""
    now = datetime.now(timezone.utc)
    current_sid = getattr(request.state, "auth_session_id", None)
    res = await db.execute(
        select(AuthSession)
        .where(
            AuthSession.user_id == current_user.id,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > now,
        )
        .order_by(AuthSession.last_used_at.desc())
    )
    sessions = res.scalars().all()
    return [
        {
            "id": s.id,
            "device_label": s.device_label or "Browser / Client",
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "last_used_at": s.last_used_at.isoformat() if s.last_used_at else None,
            "expires_at": s.expires_at.isoformat() if s.expires_at else None,
            "is_current": bool(current_sid and s.id == current_sid),
        }
        for s in sessions
    ]


@router.delete("/sessions/{session_id}")
async def revoke_specific_session(
    session_id: str,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Revoke a specific device session owned by the authenticated user."""
    revoked = await revoke_session(db, session_id, user_id=current_user.id, reason="session_revoked_by_user")
    if not revoked:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active session not found.",
        )
    if getattr(request.state, "auth_session_id", None) == session_id:
        clear_auth_cookies(response)
    return {"success": True, "message": "Session revoked."}


@router.get("/me", response_model=UserRead)
async def get_current_authenticated_user(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve verified profile of currently authenticated user session including onboarding status."""
    start_time = time.perf_counter()
    auth_sid = getattr(request.state, "auth_session_id", None)
    if auth_sid:
        ensure_session_csrf_cookie_and_header(request, response, str(auth_sid))
    user_payload = await build_user_auth_response(current_user, db)
    if settings.ENVIRONMENT == "development" or settings.DEBUG:
        duration_ms = (time.perf_counter() - start_time) * 1000
        query_count = get_current_query_count()
        logger.info(
            f"[DEV] GET /auth/me finished in {duration_ms:.2f}ms with {query_count} DB queries"
        )
    return user_payload


@router.post("/onboarding/complete", response_model=OnboardingCompleteResponse)
async def complete_onboarding(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Mark onboarding tour completed for the currently authenticated user in database."""
    current_user.onboarding_completed = True
    await db.commit()
    await db.refresh(current_user)
    return OnboardingCompleteResponse(
        success=True,
        message="Onboarding marked as completed",
        onboarding_completed=True,
        user=await build_user_auth_response(current_user, db),
    )
class ForgotPasswordRequest(BaseModel):
    email: TrimmedEmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str = Field(..., min_length=8, description="New password with minimum 8 characters")

    @field_validator("new_password")
    @classmethod
    def validate_new_pwd(cls, v: str) -> str:
        validate_password_strength(v)
        return v


class VerifyEmailRequest(BaseModel):
    token: str


class RequestVerificationEmail(BaseModel):
    email: TrimmedEmailStr


@router.post("/forgot-password")
async def forgot_password(payload: ForgotPasswordRequest, db: AsyncSession = Depends(get_db)):
    """
    Password recovery endpoint.
    Never exposes raw reset tokens or reveals account registration status,
    including during email provider failures.
    """
    normalized_email = normalize_email_for_lookup(str(payload.email))
    brevo_cfg = validate_brevo_config()
    frontend_base = settings.resolve_frontend_base_url()
    if not brevo_cfg.valid or not frontend_base:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": brevo_cfg.error_code or "email_delivery_unavailable",
                "message": "Password reset email delivery is currently unavailable because outbound email delivery is not configured in this environment. Please contact your workspace administrator.",
            },
        )

    generic_response = {
        "success": True,
        "message": "If an account exists for this email address, password reset instructions have been sent.",
    }

    res = await db.execute(select(User).where(func.lower(User.email) == normalized_email))
    matched_users = res.scalars().all()
    if len(matched_users) != 1:
        return generic_response

    user = matched_users[0]
    if not user.is_active or not user.hashed_password:
        return generic_response

    now = datetime.now(timezone.utc)
    expires_delta = timedelta(hours=1)
    raw_token = create_password_reset_token(
        user.id,
        user.hashed_password,
        expires_delta=expires_delta,
    )
    user.reset_token_hash = hash_token_sha256(raw_token)
    user.reset_token_expires_at = now + expires_delta
    await db.commit()

    reset_url = f"{frontend_base.rstrip('/')}/auth/reset-password?token={quote(raw_token, safe='')}"
    rendered = render_password_reset_email(
        recipient_name=user.display_name or user.full_name,
        reset_url=reset_url,
        expires_minutes=60,
    )
    send_res = await email_service.send_email(
        to_email=user.email,
        to_name=user.display_name or user.full_name,
        subject=rendered.subject,
        html_content=rendered.html_content,
        text_content=rendered.text_content,
        tags=["password_reset"],
        event_tag="password_reset",
    )
    if not send_res.accepted:
        # Never expose provider failures selectively per email to prevent account enumeration
        logger.warning(
            "Password reset email delivery failed: user_id=%s state=%s code=%s",
            user.id,
            send_res.delivery_state,
            send_res.error_code,
        )

    return generic_response


@router.post("/reset-password")
async def reset_password(payload: ResetPasswordRequest, db: AsyncSession = Depends(get_db)):
    """Cryptographically verify single-use reset token and securely update password in database."""
    try:
        decoded = decode_jwt_token(payload.token, expected_type="password_reset")
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or malformed password reset token.",
        )

    user_id = decoded.get("sub")
    token_pwd_fp = decoded.get("pwd_fp")
    if not user_id or not token_pwd_fp:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or malformed password reset token.",
        )

    res = await db.execute(select(User).where(User.id == user_id))
    user = res.scalars().first()
    if not user or not user.is_active or not user.hashed_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or already used password reset token.",
        )

    if not verify_password_fingerprint(user.hashed_password, token_pwd_fp):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password reset token is invalid or has already been used.",
        )

    if user.reset_token_hash:
        provided_hash = hash_token_sha256(payload.token)
        if not hmac.compare_digest(user.reset_token_hash, provided_hash):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Password reset token is invalid or has been superseded.",
            )
        if user.reset_token_expires_at is not None:
            exp_dt = (
                user.reset_token_expires_at
                if user.reset_token_expires_at.tzinfo
                else user.reset_token_expires_at.replace(tzinfo=timezone.utc)
            )
            if exp_dt <= datetime.now(timezone.utc):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Password reset token has expired.",
                )

    user.hashed_password = get_password_hash(payload.new_password)
    user.reset_token_hash = None
    user.reset_token_expires_at = None
    await revoke_all_user_sessions(db, user, reason="password_reset")
    return {"message": "Password successfully reset. You may now log in with your new credentials."}


@router.post("/verify-email")
async def verify_email(payload: VerifyEmailRequest, db: AsyncSession = Depends(get_db)):
    """Cryptographically verify single-use email verification token bound to user ID and normalized email."""
    try:
        decoded = decode_jwt_token(payload.token, expected_type="email_verification")
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or malformed email verification token.",
        )

    user_id = decoded.get("sub")
    token_email = decoded.get("email")
    if not user_id or not token_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or malformed email verification token.",
        )

    res = await db.execute(select(User).where(User.id == user_id))
    user = res.scalars().first()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or mismatched email verification token.",
        )

    if normalize_email_for_lookup(user.email) != normalize_email_for_lookup(str(token_email)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or mismatched email verification token.",
        )

    if user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "verification_token_already_used",
                "already_verified": True,
                "message": "This verification link has already been used. Your email address is already verified.",
            },
        )

    if user.verification_token_hash:
        provided_hash = hash_token_sha256(payload.token)
        if not hmac.compare_digest(user.verification_token_hash, provided_hash):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "verification_token_invalid",
                    "message": "Verification token is invalid or has been superseded by a newer link.",
                },
            )
        if user.verification_token_expires_at is not None:
            exp_dt = (
                user.verification_token_expires_at
                if user.verification_token_expires_at.tzinfo
                else user.verification_token_expires_at.replace(tzinfo=timezone.utc)
            )
            if exp_dt <= datetime.now(timezone.utc):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "verification_token_expired",
                        "message": "Email verification token has expired. Please request a new verification email.",
                    },
                )

    user.email_verified = True
    user.verification_token_hash = None
    user.verification_token_expires_at = None
    await db.commit()

    return {
        "verified": True,
        "email": user.email,
        "message": "Email address verified.",
    }


@router.post("/resend-verification")
async def resend_verification(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Request email verification delivery for the authenticated user via Brevo.
    Never exposes raw verification tokens in API responses and distinguishes
    provider acceptance from confirmed email verification.
    """
    if current_user.email_verified:
        return {
            "verified": True,
            "email": current_user.email,
            "message": "Email address is already verified.",
        }

    brevo_cfg = validate_brevo_config()
    frontend_base = settings.resolve_frontend_base_url()
    if not brevo_cfg.valid or not frontend_base:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": brevo_cfg.error_code or "email_delivery_unavailable",
                "message": "Email verification delivery is currently unavailable because outbound email delivery is not configured in this environment.",
            },
        )

    retry_after = _check_verification_resend_cooldown(current_user.id)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "verification_resend_cooldown",
                "message": f"A verification email was just sent. Please wait {retry_after} seconds before requesting another.",
            },
            headers={"Retry-After": str(retry_after)},
        )

    accepted, delivery_state, msg_id = await _issue_and_send_verification_email(current_user, db)
    if not accepted:
        http_status = (
            status.HTTP_429_TOO_MANY_REQUESTS
            if delivery_state == "email_rate_limited"
            else status.HTTP_503_SERVICE_UNAVAILABLE
        )
        raise HTTPException(
            status_code=http_status,
            detail={
                "code": delivery_state,
                "message": "Unable to deliver verification email at this moment. Please try again shortly.",
            },
        )

    return {
        "sent": True,
        "accepted_by_provider": True,
        "provider_message_id": msg_id,
        "verified": False,
        "email": current_user.email,
        "message": "Verification email sent. Please check your inbox and click the verification link.",
    }


@router.post("/request-verification")
async def request_verification_by_email(
    payload: RequestVerificationEmail,
    db: AsyncSession = Depends(get_db),
):
    """
    Public enumeration-safe endpoint to request a verification link by email address.
    Always returns a generic response when Brevo is configured so account status is not revealed.
    """
    normalized_email = normalize_email_for_lookup(str(payload.email))
    brevo_cfg = validate_brevo_config()
    frontend_base = settings.resolve_frontend_base_url()
    if not brevo_cfg.valid or not frontend_base:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": brevo_cfg.error_code or "email_delivery_unavailable",
                "message": "Email verification delivery is currently unavailable because outbound email delivery is not configured in this environment.",
            },
        )

    generic_res = {
        "success": True,
        "message": "If an unverified account exists for this email address, a verification link has been sent.",
    }

    res = await db.execute(select(User).where(func.lower(User.email) == normalized_email))
    matched_users = res.scalars().all()
    if len(matched_users) != 1:
        return generic_res

    user = matched_users[0]
    if not user.is_active or user.email_verified:
        return generic_res

    if _check_verification_resend_cooldown(user.id) is not None:
        return generic_res

    try:
        await _issue_and_send_verification_email(user, db)
    except Exception as exc:
        logger.warning("Public request-verification failed: user_id=%s err=%s", user.id, type(exc).__name__)

    return generic_res


# ---------------------------------------------------------------------------
# Google OAuth 2.0 / OpenID Connect Endpoints (Batch 17)
# ---------------------------------------------------------------------------

OAUTH_STATE_COOKIE_NAME = "lw_oauth_state"
GOOGLE_LINK_COOKIE_NAME = "lw_google_link"
_OAUTH_STATE_TTL_SECONDS = 600
_GOOGLE_LINK_TTL_SECONDS = 300
_MAX_LINK_PASSWORD_ATTEMPTS = 5


class GoogleAuthStartRequest(BaseModel):
    intent: str = "login"
    redirect: Optional[str] = None
    accept_terms: bool = False
    acknowledge_privacy: bool = False
    terms_version: Optional[str] = None
    privacy_version: Optional[str] = None
    terms_policy_id: Optional[str] = None
    privacy_policy_id: Optional[str] = None

    @field_validator("intent")
    @classmethod
    def validate_intent(cls, v: str) -> str:
        cleaned = (v or "login").strip().lower()
        if cleaned not in ("login", "register"):
            return "login"
        return cleaned


class GoogleLinkConfirmRequest(BaseModel):
    challenge: str = Field(..., min_length=16, max_length=256)
    password: str = Field(..., min_length=1, max_length=128)


def _oauth_cookie_samesite() -> str:
    cfg_ss = (settings.AUTH_COOKIE_SAMESITE or "lax").strip().lower()
    return "none" if cfg_ss == "none" and settings.cookie_secure else "lax"


def _set_ephemeral_oauth_cookie(
    resp: Response,
    *,
    name: str,
    value: str,
    max_age: int,
) -> None:
    kwargs: Dict[str, object] = {
        "key": name,
        "value": value,
        "httponly": True,
        "secure": settings.cookie_secure,
        "samesite": _oauth_cookie_samesite(),
        "path": "/",
        "max_age": max_age,
    }
    if settings.AUTH_COOKIE_DOMAIN:
        kwargs["domain"] = settings.AUTH_COOKIE_DOMAIN
    resp.set_cookie(**kwargs)


def _delete_ephemeral_oauth_cookie(resp: Response, name: str) -> None:
    kwargs: Dict[str, object] = {
        "key": name,
        "path": "/",
    }
    if settings.AUTH_COOKIE_DOMAIN:
        kwargs["domain"] = settings.AUTH_COOKIE_DOMAIN
    resp.delete_cookie(**kwargs)


def _build_frontend_oauth_redirect(
    frontend_base: str,
    route_path: str,
    params: Dict[str, Optional[str]],
) -> str:
    clean_params = {k: v for k, v in params.items() if v}
    base = frontend_base.rstrip("/")
    target = f"{base}{route_path}"
    if clean_params:
        return f"{target}?{urlencode(clean_params)}"
    return target


async def _start_google_oauth_flow(
    *,
    response: Response,
    db: AsyncSession,
    purpose: str,
    target_user_id: Optional[str] = None,
    post_auth_redirect: Optional[str] = None,
    accepted_terms_policy_id: Optional[str] = None,
    accepted_privacy_policy_id: Optional[str] = None,
) -> dict:
    cfg = validate_google_oauth_config()
    if not cfg.enabled or not cfg.redirect_uri:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": cfg.error_code or "google_oauth_unconfigured",
                "message": "Google Sign-In is not configured in this environment.",
            },
        )

    raw_state = generate_opaque_token(32)
    raw_nonce = generate_opaque_token(32)
    raw_binding = generate_opaque_token(32)
    code_verifier, code_challenge = generate_pkce_pair()

    now = datetime.now(timezone.utc)
    state_row = OAuthLoginState(
        id=f"oas_{uuid.uuid4().hex[:12]}",
        state_hash=hash_token_sha256(raw_state),
        nonce_hash=hash_token_sha256(raw_nonce),
        code_verifier=code_verifier,
        browser_binding_hash=hash_token_sha256(raw_binding),
        purpose=purpose,
        target_user_id=target_user_id,
        post_auth_redirect=sanitize_post_auth_redirect(post_auth_redirect),
        accepted_terms_policy_id=accepted_terms_policy_id,
        accepted_privacy_policy_id=accepted_privacy_policy_id,
        expires_at=now + timedelta(seconds=_OAUTH_STATE_TTL_SECONDS),
        created_at=now,
    )
    db.add(state_row)
    await db.commit()

    _set_ephemeral_oauth_cookie(
        response,
        name=OAUTH_STATE_COOKIE_NAME,
        value=raw_binding,
        max_age=_OAUTH_STATE_TTL_SECONDS,
    )

    auth_url = build_google_authorization_url(
        state=raw_state,
        nonce=raw_nonce,
        code_challenge=code_challenge,
        redirect_uri=cfg.redirect_uri,
    )
    return {"authorization_url": auth_url}


@router.get("/providers")
async def get_auth_providers():
    """Public capability metadata for enabled SSO authentication providers (no secrets)."""
    cfg = validate_google_oauth_config()
    return {
        "google": {
            "enabled": cfg.enabled,
            "error_code": None if cfg.enabled else cfg.error_code,
        }
    }


@router.post("/google/start")
async def start_google_oauth(
    payload: GoogleAuthStartRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Initialize state/nonce/PKCE-protected Google Sign-In or Sign-Up flow."""
    accepted_terms_id: Optional[str] = None
    accepted_privacy_id: Optional[str] = None
    if payload.intent == "register":
        try:
            validated_policies = await validate_policy_acceptance_submission(
                db,
                accept_terms=payload.accept_terms,
                acknowledge_privacy=payload.acknowledge_privacy,
                terms_version=payload.terms_version,
                privacy_version=payload.privacy_version,
                terms_policy_id=payload.terms_policy_id,
                privacy_policy_id=payload.privacy_policy_id,
                cfg_settings=settings,
            )
            if validated_policies is not None:
                accepted_terms_id = validated_policies[0].id
                accepted_privacy_id = validated_policies[1].id
        except LegalAcceptanceValidationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message, **exc.extra},
            )

    return await _start_google_oauth_flow(
        response=response,
        db=db,
        purpose=payload.intent,
        post_auth_redirect=payload.redirect,
        accepted_terms_policy_id=accepted_terms_id,
        accepted_privacy_policy_id=accepted_privacy_id,
    )


@router.post("/google/link/start")
async def start_google_account_link(
    response: Response,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Initiate CSRF-protected Google account linking for an already authenticated user."""
    if current_user.google_sub:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "google_already_linked",
                "message": "A Google identity is already linked to this account.",
            },
        )
    return await _start_google_oauth_flow(
        response=response,
        db=db,
        purpose="link",
        target_user_id=current_user.id,
        post_auth_redirect="/workspace/settings/profile",
    )


@router.get("/google/callback")
async def google_oauth_callback(
    request: Request,
    db: AsyncSession = Depends(get_db),
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    """
    Validate browser-bound single-use state, consume PKCE/nonce record atomically,
    exchange authorization code on the backend, verify Google ID token & verified email,
    and establish standard HttpOnly sessions (or prompt explicit password confirmation
    before linking an existing password-based account).
    """
    cfg = validate_google_oauth_config()
    if not cfg.enabled or not cfg.redirect_uri or not cfg.frontend_base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": cfg.error_code or "google_oauth_unconfigured",
                "message": "Google Sign-In is not configured in this environment.",
            },
        )

    frontend_base = cfg.frontend_base_url

    def error_redirect(err_code: str, redirect_path: Optional[str] = None) -> RedirectResponse:
        url = _build_frontend_oauth_redirect(
            frontend_base,
            "/auth/login",
            {"oauth_error": err_code, "redirect": redirect_path},
        )
        resp = RedirectResponse(url=url, status_code=status.HTTP_302_FOUND)
        _delete_ephemeral_oauth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        return resp

    if error:
        err_clean = error.strip().lower()
        return error_redirect("cancelled" if err_clean == "access_denied" else "provider_error")

    if not code or not state:
        return error_redirect("invalid_callback_request")

    binding_cookie = request.cookies.get(OAUTH_STATE_COOKIE_NAME)
    if not binding_cookie:
        return error_redirect("oauth_state_mismatch")

    now = datetime.now(timezone.utc)
    state_hash = hash_token_sha256(state)
    state_res = await db.execute(
        select(OAuthLoginState).where(OAuthLoginState.state_hash == state_hash)
    )
    state_row = state_res.scalars().first()
    if not state_row or state_row.purpose not in ("login", "register", "link"):
        return error_redirect("invalid_or_expired_state")

    provided_binding_hash = hash_token_sha256(binding_cookie)
    if not hmac.compare_digest(provided_binding_hash, state_row.browser_binding_hash):
        return error_redirect("oauth_state_mismatch")

    exp_dt = (
        state_row.expires_at
        if state_row.expires_at.tzinfo
        else state_row.expires_at.replace(tzinfo=timezone.utc)
    )
    if state_row.consumed_at is not None or exp_dt <= now:
        return error_redirect("invalid_or_expired_state", state_row.post_auth_redirect)

    # Atomic single-use state consumption before calling external Google token endpoint
    consume_res = await db.execute(
        update(OAuthLoginState)
        .where(
            OAuthLoginState.id == state_row.id,
            OAuthLoginState.consumed_at.is_(None),
            OAuthLoginState.expires_at > now,
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    if consume_res.rowcount != 1:
        return error_redirect("invalid_or_expired_state", state_row.post_auth_redirect)

    purpose = state_row.purpose
    target_user_id = state_row.target_user_id
    expected_nonce_hash = state_row.nonce_hash
    code_verifier = state_row.code_verifier
    post_auth_redirect = state_row.post_auth_redirect

    # Keep link-flow strictly bound to the authenticated session that initiated it
    if purpose == "link":
        session_id = await resolve_active_session_id_for_csrf(db, request)
        if not session_id or not target_user_id:
            return error_redirect("oauth_link_session_invalid")
        sess_res = await db.execute(select(AuthSession).where(AuthSession.id == session_id))
        active_sess = sess_res.scalars().first()
        if not active_sess or active_sess.user_id != target_user_id or active_sess.revoked_at is not None:
            return error_redirect("oauth_link_session_invalid")

    try:
        identity = await google_oauth_service.exchange_code_and_verify_id_token(
            code=code,
            code_verifier=code_verifier,
            redirect_uri=cfg.redirect_uri,
            expected_nonce_hash=expected_nonce_hash,
        )
    except GoogleOAuthError as exc:
        return error_redirect(exc.code, post_auth_redirect)
    except Exception as exc:
        logger.warning("Unexpected Google OAuth verification failure: err=%s", type(exc).__name__)
        return error_redirect("google_provider_unavailable", post_auth_redirect)

    sub_res = await db.execute(
        select(User)
        .options(joinedload(User.organization), joinedload(User.memberships).joinedload(Membership.organization))
        .where(User.google_sub == identity.sub)
    )
    user_by_sub = sub_res.unique().scalars().first()

    email_res = await db.execute(
        select(User)
        .options(joinedload(User.organization), joinedload(User.memberships).joinedload(Membership.organization))
        .where(func.lower(User.email) == identity.email)
    )
    matched_by_email = email_res.unique().scalars().all()

    if len(matched_by_email) > 1:
        return error_redirect("oauth_account_conflict", post_auth_redirect)

    user_by_email = matched_by_email[0] if matched_by_email else None

    if purpose == "link":
        target_res = await db.execute(select(User).where(User.id == target_user_id))
        target_user = target_res.scalars().first()
        if not target_user or not target_user.is_active:
            return error_redirect("oauth_account_inactive")
        if normalize_email_for_lookup(target_user.email) != identity.email:
            return error_redirect("oauth_email_mismatch")
        if user_by_sub and user_by_sub.id != target_user.id:
            return error_redirect("google_identity_conflict")
        if target_user.google_sub and target_user.google_sub != identity.sub:
            return error_redirect("google_identity_conflict")

        target_user.google_sub = identity.sub
        target_user.google_linked_at = now
        target_user.email_verified = True
        if target_user.hashed_password:
            target_user.auth_provider = "linked"
        await db.commit()

        url = _build_frontend_oauth_redirect(
            frontend_base,
            "/workspace/settings/profile",
            {"google_linked": "1"},
        )
        resp = RedirectResponse(url=url, status_code=status.HTTP_302_FOUND)
        _delete_ephemeral_oauth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        return resp

    if user_by_sub is not None:
        if user_by_email and user_by_email.id != user_by_sub.id:
            return error_redirect("oauth_account_conflict", post_auth_redirect)
        if not user_by_sub.is_active:
            return error_redirect("oauth_account_inactive", post_auth_redirect)

        if not user_by_sub.email_verified:
            user_by_sub.email_verified = True
            await db.commit()

        user = user_by_sub
    elif user_by_email is not None:
        if not user_by_email.is_active:
            return error_redirect("oauth_account_inactive", post_auth_redirect)
        if user_by_email.google_sub and user_by_email.google_sub != identity.sub:
            return error_redirect("google_identity_conflict", post_auth_redirect)

        # Require explicit existing-account password verification before linking email-matched accounts
        raw_challenge = generate_opaque_token(32)
        raw_link_binding = generate_opaque_token(32)
        link_state = OAuthLoginState(
            id=f"oas_{uuid.uuid4().hex[:12]}",
            state_hash=hash_token_sha256(raw_challenge),
            nonce_hash=hash_token_sha256(identity.sub),
            code_verifier="pending_link",
            browser_binding_hash=hash_token_sha256(raw_link_binding),
            purpose="pending_link",
            target_user_id=user_by_email.id,
            post_auth_redirect=post_auth_redirect,
            pending_google_sub=identity.sub,
            pending_google_email=identity.email,
            accepted_terms_policy_id=state_row.accepted_terms_policy_id,
            accepted_privacy_policy_id=state_row.accepted_privacy_policy_id,
            expires_at=now + timedelta(seconds=_GOOGLE_LINK_TTL_SECONDS),
            created_at=now,
        )
        db.add(link_state)
        await db.commit()

        link_url = _build_frontend_oauth_redirect(
            frontend_base,
            "/auth/google/callback",
            {
                "status": "link_required",
                "challenge": raw_challenge,
                "email": identity.email,
                "redirect": post_auth_redirect,
            },
        )
        resp = RedirectResponse(url=link_url, status_code=status.HTTP_302_FOUND)
        _delete_ephemeral_oauth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
        _set_ephemeral_oauth_cookie(
            resp,
            name=GOOGLE_LINK_COOKIE_NAME,
            value=raw_link_binding,
            max_age=_GOOGLE_LINK_TTL_SECONDS,
        )
        return resp
    else:
        active_legal = await get_active_legal_policies(db)
        active_terms = active_legal["terms"]
        active_privacy = active_legal["privacy"]
        if settings.is_production and (not active_terms or not active_privacy):
            return error_redirect("legal_policies_unavailable", post_auth_redirect)

        # Brand new passwordless Google user (never auto-grants organization or project membership)
        user = User(
            id=f"usr_{uuid.uuid4().hex[:8]}",
            email=identity.email,
            hashed_password=None,
            auth_provider="google",
            google_sub=identity.sub,
            google_linked_at=now,
            full_name=identity.full_name,
            role="member",
            avatar_url=identity.avatar_url,
            is_active=True,
            email_verified=True,
            onboarding_completed=False,
            organization_id=None,
            created_at=now,
        )
        try:
            db.add(user)
            await db.flush()
            if (
                active_terms is not None
                and active_privacy is not None
                and state_row.accepted_terms_policy_id == active_terms.id
                and state_row.accepted_privacy_policy_id == active_privacy.id
            ):
                await persist_policy_acceptances(
                    db,
                    user_id=user.id,
                    terms_policy=active_terms,
                    privacy_policy=active_privacy,
                    acceptance_source="google_signup",
                    commit=False,
                )
            await db.commit()
            await db.refresh(user)
        except IntegrityError as exc:
            await db.rollback()
            if is_unique_constraint_violation(
                exc,
                constraint_names=("uq_users_email_lower", "users_email_key", "ix_users_email", "uq_users_google_sub", "ix_users_google_sub"),
                column_tokens=("users.email", "lower(email)", "google_sub"),
            ):
                return error_redirect("oauth_account_conflict", post_auth_redirect)
            raise

    auth_ctx = await resolve_user_membership_context(user, db=db, check_pending_invite=True)
    token_role = auth_ctx.role if auth_ctx.authorized else None
    token_org_id = auth_ctx.organization_id if auth_ctx.authorized else None

    _, access_jwt, raw_refresh, csrf_token = await create_auth_session_and_tokens(
        db,
        user,
        request,
        role=token_role,
        org_id=token_org_id,
    )

    callback_url = _build_frontend_oauth_redirect(
        frontend_base,
        "/auth/google/callback",
        {"status": "success", "redirect": post_auth_redirect},
    )
    resp = RedirectResponse(url=callback_url, status_code=status.HTTP_302_FOUND)
    _delete_ephemeral_oauth_cookie(resp, OAUTH_STATE_COOKIE_NAME)
    set_auth_cookies(
        resp,
        access_jwt=access_jwt,
        raw_refresh_token=raw_refresh,
        csrf_token=csrf_token,
    )
    return resp


@router.post("/google/link/confirm", response_model=LoginResponse)
async def confirm_google_account_link(
    payload: GoogleLinkConfirmRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Complete verified Google identity linking for an existing password account by verifying
    the existing account's current password and browser-bound single-use link challenge.
    """
    link_binding_cookie = request.cookies.get(GOOGLE_LINK_COOKIE_NAME)
    if not link_binding_cookie:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "oauth_link_expired",
                "message": "Google account linking session expired. Please try continuing with Google again.",
            },
        )

    now = datetime.now(timezone.utc)
    challenge_hash = hash_token_sha256(payload.challenge)
    res = await db.execute(
        select(OAuthLoginState).where(OAuthLoginState.state_hash == challenge_hash)
    )
    link_row = res.scalars().first()
    if (
        not link_row
        or link_row.purpose != "pending_link"
        or link_row.consumed_at is not None
        or not link_row.target_user_id
        or not link_row.pending_google_sub
    ):
        _delete_ephemeral_oauth_cookie(response, GOOGLE_LINK_COOKIE_NAME)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "oauth_link_expired",
                "message": "Invalid or expired Google account linking request.",
            },
        )

    exp_dt = (
        link_row.expires_at
        if link_row.expires_at.tzinfo
        else link_row.expires_at.replace(tzinfo=timezone.utc)
    )
    if exp_dt <= now or link_row.failed_attempts >= _MAX_LINK_PASSWORD_ATTEMPTS:
        _delete_ephemeral_oauth_cookie(response, GOOGLE_LINK_COOKIE_NAME)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "oauth_link_expired",
                "message": "Google account linking challenge expired or exceeded attempts.",
            },
        )

    if not hmac.compare_digest(hash_token_sha256(link_binding_cookie), link_row.browser_binding_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "oauth_state_mismatch",
                "message": "Google account linking verification does not match your browser session.",
            },
        )

    user_res = await db.execute(
        select(User)
        .options(joinedload(User.organization), joinedload(User.memberships).joinedload(Membership.organization))
        .where(User.id == link_row.target_user_id)
    )
    user = user_res.unique().scalars().first()
    if not user or not user.is_active:
        _delete_ephemeral_oauth_cookie(response, GOOGLE_LINK_COOKIE_NAME)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "oauth_account_inactive",
                "message": "Inactive user account. Contact your workspace administrator.",
            },
        )

    lookup_email = normalize_email_for_lookup(user.email)
    await login_attempt_throttle.ensure_allowed(request, lookup_email)

    if not user.hashed_password or not verify_password(payload.password, user.hashed_password):
        await login_attempt_throttle.record_failure(request, lookup_email)
        link_row.failed_attempts += 1
        if link_row.failed_attempts >= _MAX_LINK_PASSWORD_ATTEMPTS:
            link_row.consumed_at = now
            _delete_ephemeral_oauth_cookie(response, GOOGLE_LINK_COOKIE_NAME)
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "invalid_credentials",
                "message": "Incorrect password for your existing account.",
            },
        )

    await login_attempt_throttle.clear_failures(request, lookup_email)

    # Atomically consume single-use pending_link challenge
    consume_res = await db.execute(
        update(OAuthLoginState)
        .where(
            OAuthLoginState.id == link_row.id,
            OAuthLoginState.consumed_at.is_(None),
            OAuthLoginState.expires_at > now,
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if consume_res.rowcount != 1:
        await db.rollback()
        _delete_ephemeral_oauth_cookie(response, GOOGLE_LINK_COOKIE_NAME)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "oauth_link_expired",
                "message": "Google account linking challenge has already been used.",
            },
        )

    sub_conflict_res = await db.execute(
        select(User.id).where(User.google_sub == link_row.pending_google_sub, User.id != user.id)
    )
    if sub_conflict_res.scalars().first():
        await db.commit()
        _delete_ephemeral_oauth_cookie(response, GOOGLE_LINK_COOKIE_NAME)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "google_identity_conflict",
                "message": "This Google identity is already linked to another account.",
            },
        )

    if user.google_sub and user.google_sub != link_row.pending_google_sub:
        await db.commit()
        _delete_ephemeral_oauth_cookie(response, GOOGLE_LINK_COOKIE_NAME)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "google_identity_conflict",
                "message": "This account is already linked to a different Google identity.",
            },
        )

    user.google_sub = link_row.pending_google_sub
    user.google_linked_at = now
    user.email_verified = True
    user.auth_provider = "linked"
    if link_row.accepted_terms_policy_id and link_row.accepted_privacy_policy_id:
        active_legal = await get_active_legal_policies(db)
        active_terms = active_legal["terms"]
        active_privacy = active_legal["privacy"]
        if (
            active_terms is not None
            and active_privacy is not None
            and link_row.accepted_terms_policy_id == active_terms.id
            and link_row.accepted_privacy_policy_id == active_privacy.id
        ):
            await persist_policy_acceptances(
                db,
                user_id=user.id,
                terms_policy=active_terms,
                privacy_policy=active_privacy,
                acceptance_source="google_link",
                commit=False,
            )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_constraint_violation(
            exc,
            constraint_names=("uq_users_google_sub", "ix_users_google_sub"),
            column_tokens=("google_sub",),
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "google_identity_conflict",
                    "message": "This Google identity is already linked to another account.",
                },
            )
        raise

    auth_ctx = await resolve_user_membership_context(user, db=db, check_pending_invite=True)
    token_role = auth_ctx.role if auth_ctx.authorized else None
    token_org_id = auth_ctx.organization_id if auth_ctx.authorized else None

    session, access_jwt, raw_refresh, csrf_token = await create_auth_session_and_tokens(
        db,
        user,
        request,
        role=token_role,
        org_id=token_org_id,
    )
    _delete_ephemeral_oauth_cookie(response, GOOGLE_LINK_COOKIE_NAME)
    set_auth_cookies(
        response,
        access_jwt=access_jwt,
        raw_refresh_token=raw_refresh,
        csrf_token=csrf_token,
    )

    return LoginResponse(
        token_type="cookie",
        session_id=session.id,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        csrf_token=csrf_token,
        user=await build_user_auth_response(user, db),
    )
