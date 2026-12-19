from datetime import datetime, timezone
from typing import List, Optional, Callable, Dict, Set
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy import select, update as sa_update, and_, or_, exists, func
from sqlalchemy.orm import joinedload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.ext.asyncio import AsyncSession
from backend.app.core.config import settings
from backend.app.database import get_db
from backend.app.models import User, Membership, AuthSession, LegalPolicy, UserPolicyAcceptance
from backend.app.core.websockets import ws_manager
from backend.app.services.auth_sessions import _as_utc
from backend.app.services.legal_service import get_user_legal_status
from backend.app.services.membership_auth import normalize_org_role, resolve_user_membership_context

oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl=f"{settings.API_V1_PREFIX}/auth/login",
    auto_error=False
)

_last_active_updating_users: Set[str] = set()

# Standardized Enterprise RBAC Hierarchy (legacy aliases share canonical rank)
ROLE_HIERARCHY: Dict[str, int] = {
    "owner": 100,
    "admin": 80,
    "manager": 60,
    "project_manager": 60,
    "lead": 60,
    "member": 40,
    "employee": 40,
    "developer": 40,
    "viewer": 20,
}


def is_onboarding_or_profile_path(path: str, method: str) -> bool:
    clean_path = path.rstrip("/")
    api_prefix = settings.API_V1_PREFIX.rstrip("/")

    # Health checks & API docs
    if clean_path in ("/health", "/health/db", "/docs", "/openapi.json", "/redoc"):
        return True

    # Auth endpoints (/api/v1/auth/...)
    if clean_path.startswith(f"{api_prefix}/auth"):
        return True

    # Profile endpoints (/api/v1/users/me, /api/v1/users/me/avatar)
    if clean_path == f"{api_prefix}/users/me" or clean_path.startswith(f"{api_prefix}/users/me/"):
        return True

    # Onboarding: POST /api/v1/organizations (create organization)
    if method == "POST" and clean_path == f"{api_prefix}/organizations":
        return True

    # Onboarding: join endpoints & invitation acceptance
    if clean_path == f"{api_prefix}/organizations/join" or clean_path.startswith(f"{api_prefix}/organizations/join/"):
        return True
    if clean_path.startswith(f"{api_prefix}/organizations/join-requests/mine"):
        return True
    if clean_path.endswith("/cancel") and f"{api_prefix}/organizations/join-requests/" in clean_path:
        return True
    if method == "POST" and clean_path == f"{api_prefix}/users/invitations/accept":
        return True

    return False


def is_legal_policy_exempt_path(path: str, method: str) -> bool:
    clean_path = path.rstrip("/")
    api_prefix = settings.API_V1_PREFIX.rstrip("/")
    upper_method = (method or "GET").upper()

    if clean_path in ("/health", "/health/db", "/docs", "/openapi.json", "/redoc"):
        return True

    if clean_path in (
        f"{api_prefix}/auth/me",
        f"{api_prefix}/auth/logout",
        f"{api_prefix}/auth/logout-all",
        f"{api_prefix}/auth/refresh-token",
        f"{api_prefix}/auth/csrf",
        f"{api_prefix}/auth/resend-verification",
        f"{api_prefix}/auth/verify-email",
        f"{api_prefix}/auth/request-verification",
    ):
        return True

    if clean_path == f"{api_prefix}/auth/sessions" or clean_path.startswith(f"{api_prefix}/auth/sessions/"):
        return True

    if upper_method == "GET" and (
        clean_path == f"{api_prefix}/legal/policies"
        or clean_path.startswith(f"{api_prefix}/legal/policies/")
        or clean_path in (f"{api_prefix}/legal/status", f"{api_prefix}/legal/drafts")
    ):
        return True

    if upper_method == "POST" and clean_path == f"{api_prefix}/legal/accept":
        return True

    return False


async def get_current_active_user(
    request: Request = None,
    token: Optional[str] = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db)
) -> User:
    """
    Authoritative authentication dependency.
    Reads access JWT from Authorization Bearer header or HttpOnly cookie.
    Validates JWT signature, expiration, access purpose, token_version, active AuthSession (if sid present),
    user active status, and active organization membership.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    cookie_token = None
    if request is not None:
        cookie_token = request.cookies.get(settings.AUTH_COOKIE_ACCESS_NAME)

    effective_token = token if (token and token not in ("null", "undefined")) else cookie_token
    if not effective_token or effective_token in ("null", "undefined"):
        raise credentials_exception

    try:
        payload = jwt.decode(effective_token, settings.JWT_SECRET, algorithms=[settings.ALGORITHM])
        user_id: str = payload.get("sub")
        token_type: str = payload.get("type", "access")
        if user_id is None or token_type != "access":
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    legal_pending_expr = exists(
        select(LegalPolicy.id).where(
            LegalPolicy.is_active.is_(True),
            ~exists(
                select(UserPolicyAcceptance.id).where(
                    UserPolicyAcceptance.user_id == User.id,
                    or_(
                        UserPolicyAcceptance.policy_id == LegalPolicy.id,
                        and_(
                            LegalPolicy.requires_reacceptance.is_(False),
                            UserPolicyAcceptance.policy_type == LegalPolicy.policy_type,
                        ),
                    ),
                )
            ),
        )
    ).label("legal_acceptance_pending")
    legal_published_count_expr = (
        select(func.count(LegalPolicy.id))
        .where(LegalPolicy.is_active.is_(True))
        .scalar_subquery()
        .label("legal_published_count")
    )

    session_id = payload.get("sid")
    if session_id:
        res = await db.execute(
            select(
                User,
                AuthSession.revoked_at,
                AuthSession.expires_at,
                legal_pending_expr,
                legal_published_count_expr,
            )
            .outerjoin(
                AuthSession,
                and_(
                    AuthSession.id == str(session_id),
                    AuthSession.user_id == User.id,
                ),
            )
            .options(
                joinedload(User.organization),
                joinedload(User.memberships).joinedload(Membership.organization),
            )
            .where(User.id == user_id)
        )
        row = res.unique().first()
        user = row[0] if row else None
        sess_revoked_at = row[1] if row else None
        sess_expires_at = _as_utc(row[2]) if row and row[2] is not None else None
        legal_pending = bool(row[3]) if row else False
        legal_published_count = int(row[4] or 0) if row else 0
        now_auth = datetime.now(timezone.utc)
        if (
            not user
            or row[2] is None
            or sess_revoked_at is not None
            or sess_expires_at is None
            or sess_expires_at <= now_auth
        ):
            raise credentials_exception
        if request is not None:
            request.state.auth_session_id = str(session_id)
    else:
        res = await db.execute(
            select(User, legal_pending_expr, legal_published_count_expr)
            .options(
                joinedload(User.organization),
                joinedload(User.memberships).joinedload(Membership.organization),
            )
            .where(User.id == user_id)
        )
        row = res.unique().first()
        user = row[0] if row else None
        legal_pending = bool(row[1]) if row else False
        legal_published_count = int(row[2] or 0) if row else 0
        if not user:
            raise credentials_exception

    # Verify token_version (tv) for global password-change / logout-all invalidation
    token_tv = payload.get("tv")
    if token_tv is not None and int(token_tv) != int(getattr(user, "token_version", 0) or 0):
        raise credentials_exception

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Inactive user account. Contact your workspace administrator.",
        )

    if request is not None and not is_legal_policy_exempt_path(request.url.path, request.method):
        if settings.is_production and legal_published_count < 2:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": "legal_policies_unavailable",
                    "message": "Published legal policies are required before accessing Live Workspace in production.",
                },
            )
        if legal_pending:
            legal_status = await get_user_legal_status(user.id, db, settings)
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

    # Server-side authorization: resolve active membership authoritatively without falling back
    # to stale User.role or User.organization_id when an explicit non-active membership exists.
    resolved_org_id = user.organization_id
    resolved_role = user.role
    if request is not None and not is_onboarding_or_profile_path(request.url.path, request.method):
        requested_org_id = (request.headers.get("X-Organization-Id") or "").strip() or None
        auth_ctx = await resolve_user_membership_context(
            user,
            db=db,
            target_org_id=requested_org_id,
            check_pending_invite=True,
        )
        if not auth_ctx.authorized:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": auth_ctx.reason_code or "organization_required",
                    "message": auth_ctx.reason_message or "User has no active organization membership.",
                    "organization_id": user.organization_id,
                    "active_organizations": auth_ctx.active_organizations,
                },
            )
        resolved_org_id = auth_ctx.organization_id
        resolved_role = auth_ctx.role

    now = datetime.now(timezone.utc)
    ws_manager.touch_user_activity(user.id, now)
    prev_last = user.last_active_at
    if prev_last is not None and prev_last.tzinfo is None:
        prev_last = prev_last.replace(tzinfo=timezone.utc)
    should_update_dt = prev_last is None or (now - prev_last).total_seconds() >= 60

    target_uid = user.id
    if should_update_dt and target_uid not in _last_active_updating_users:
        _last_active_updating_users.add(target_uid)
        try:
            await db.execute(
                sa_update(User)
                .where(User.id == target_uid)
                .values(last_active_at=now)
                .execution_options(synchronize_session=False)
            )
            # Defer commit to outer get_db() so requests execute within a single DB transaction
            set_committed_value(user, "last_active_at", now)
        except Exception:
            await db.rollback()
        finally:
            _last_active_updating_users.discard(target_uid)

    # Bind authoritative normalized request-scoped context without marking ORM attributes dirty for DB flush
    if resolved_org_id is not None or resolved_role is not None:
        set_committed_value(user, "organization_id", resolved_org_id)
        set_committed_value(
            user,
            "role",
            normalize_org_role(resolved_role) if resolved_role is not None else None,
        )

    return user


async def get_current_user(
    current_user: User = Depends(get_current_active_user)
) -> User:
    """Alias for get_current_active_user for backward compatibility."""
    return current_user


async def get_current_user_id(
    current_user: User = Depends(get_current_active_user)
) -> str:
    """Extract authenticated user identifier."""
    return current_user.id


async def get_current_tenant_id(
    current_user: User = Depends(get_current_active_user)
) -> str:
    """
    Extract authenticated organization / tenant identifier.
    Guarantees tenant context is anchored strictly to the verified user membership.
    """
    if not current_user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "organization_required", "message": "User has no associated organization workspace"},
        )
    return current_user.organization_id


def require_roles(allowed_roles: List[str]) -> Callable:
    """
    Role-Based Access Control (RBAC) dependency factory.
    Enforces role privilege using both explicit role matching and hierarchy ranking.
    Elevated roles (such as Owner) automatically inherit downstream privileges.
    """
    clean_allowed = [normalize_org_role(r) for r in allowed_roles]
    # Compute the minimum rank required among specified roles
    min_required_rank = min(
        (ROLE_HIERARCHY.get(r, 0) for r in clean_allowed),
        default=40
    )

    async def role_checker(current_user: User = Depends(get_current_active_user)) -> User:
        user_role = normalize_org_role(current_user.role)
        user_rank = ROLE_HIERARCHY.get(user_role, 0)

        # Allow if exact role matched OR user outranks the required threshold (e.g. Owner)
        if user_role not in clean_allowed and user_rank < min_required_rank:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Operation requires one of the following roles: {', '.join(allowed_roles)} (Current role: {current_user.role})",
            )
        return current_user

    return role_checker


def require_min_role(min_role: str) -> Callable:
    """
    Enforce a minimum rank in the enterprise role hierarchy.
    Example: require_min_role("admin") allows both "admin" and "owner".
    """
    clean_min = normalize_org_role(min_role)
    target_rank = ROLE_HIERARCHY.get(clean_min, 40)

    async def min_role_checker(current_user: User = Depends(get_current_active_user)) -> User:
        user_role = normalize_org_role(current_user.role)
        user_rank = ROLE_HIERARCHY.get(user_role, 0)
        if user_rank < target_rank:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Operation requires minimum role privilege '{min_role}'",
            )
        return current_user

    return min_role_checker


require_owner = require_roles(["owner"])
require_admin = require_roles(["owner", "admin"])
require_manager = require_roles(["owner", "admin", "manager", "lead"])
