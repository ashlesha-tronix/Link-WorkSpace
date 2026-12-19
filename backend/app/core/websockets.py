import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Dict, Set, Optional, Tuple
from urllib.parse import urlparse
from fastapi import WebSocket, status
from jose import jwt, JWTError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from sqlalchemy.orm.attributes import set_committed_value
from backend.app.core.config import settings
from backend.app.database import get_db
from backend.app.models import Membership, Organization, User
from backend.app.enums import PresenceStatus
from backend.app.services.auth_sessions import is_auth_session_active
from backend.app.services.legal_service import get_user_legal_status
from backend.app.services.membership_auth import normalize_org_role, resolve_user_membership_context

logger = logging.getLogger(__name__)


class WorkspaceWebSocketManager:
    """Manages real-time WebSocket connections partitioned by workspace/organization and user."""

    def __init__(self):
        self._active_connections: Dict[str, Set[WebSocket]] = {}
        self._user_connections: Dict[str, Set[WebSocket]] = {}
        self._socket_meta: Dict[WebSocket, Tuple[str, Optional[str]]] = {}
        self._user_statuses: Dict[str, str] = {}  # In-memory store for user-set status (online, away, busy, offline)
        self._last_active_cached: Dict[str, datetime] = {}
        self._user_workspace: Dict[str, str] = {}
        self._last_revalidated: Dict[WebSocket, datetime] = {}
        self._socket_sessions: Dict[WebSocket, Tuple[str, int, float]] = {}

    def set_user_status(self, user_id: str, status_val: str) -> str:
        clean = (status_val or "").strip().lower()
        if clean not in ("online", "away", "busy", "offline"):
            clean = "online"
        self._user_statuses[user_id] = clean
        return clean

    def get_user_status(self, user_id: str) -> Optional[str]:
        return self._user_statuses.get(user_id)

    def is_user_connected(self, user_id: str) -> bool:
        return bool(self._user_connections.get(user_id))

    def touch_user_activity(self, user_id: str, dt: Optional[datetime] = None) -> None:
        self._last_active_cached[user_id] = dt or datetime.now(timezone.utc)

    def get_cached_last_active(self, user_id: str) -> Optional[datetime]:
        return self._last_active_cached.get(user_id)

    async def connect(self, websocket: WebSocket, workspace_id: str, user_id: Optional[str] = None):
        await websocket.accept()
        if workspace_id not in self._active_connections:
            self._active_connections[workspace_id] = set()
        self._active_connections[workspace_id].add(websocket)
        self._socket_meta[websocket] = (workspace_id, user_id)
        self._last_revalidated[websocket] = datetime.now(timezone.utc)

        if user_id:
            if user_id not in self._user_connections:
                self._user_connections[user_id] = set()
            self._user_connections[user_id].add(websocket)
            self._user_workspace[user_id] = workspace_id
            now = datetime.now(timezone.utc)
            self.touch_user_activity(user_id, now)

            # Broadcast presence change to workspace
            user_set = self.get_user_status(user_id)
            effective_presence = user_set if user_set in ("away", "busy", "offline") else "online"
            await self.broadcast(
                workspace_id,
                "presence_updated",
                {
                    "user_id": user_id,
                    "presence": effective_presence,
                    "last_active_at": now.isoformat(),
                }
            )

        logger.info(f"WebSocket client connected to workspace {workspace_id} (user: {user_id or 'anonymous'})")

    def disconnect(self, websocket: WebSocket, workspace_id: str, user_id: Optional[str] = None):
        meta = self._socket_meta.pop(websocket, None)
        self._last_revalidated.pop(websocket, None)
        self._socket_sessions.pop(websocket, None)
        ws_key = workspace_id or (meta[0] if meta else "")

        if ws_key and ws_key in self._active_connections:
            self._active_connections[ws_key].discard(websocket)
            if not self._active_connections[ws_key]:
                del self._active_connections[ws_key]

        target_uid = user_id or (meta[1] if meta else None)
        if target_uid and target_uid in self._user_connections:
            self._user_connections[target_uid].discard(websocket)
            if not self._user_connections[target_uid]:
                del self._user_connections[target_uid]
        else:
            # Check all user sets to safely remove dead connection if user_id wasn't passed
            for uid, conns in list(self._user_connections.items()):
                if websocket in conns:
                    conns.discard(websocket)
                    target_uid = uid
                    if not conns:
                        del self._user_connections[uid]

        logger.info(f"WebSocket client disconnected from workspace {ws_key}")

    async def revoke_user_workspace_sessions(
        self,
        user_id: str,
        workspace_id: Optional[str] = None,
        reason: str = "membership_suspended",
    ) -> int:
        """
        Immediately terminate active WebSocket sessions (across all open tabs) for a user
        whose membership in `workspace_id` (or account globally when `workspace_id` is None)
        has been suspended, revoked, or deactivated.
        """
        candidate_sockets = list(self._user_connections.get(user_id, set()))
        for ws, meta in list(self._socket_meta.items()):
            if meta[1] == user_id and ws not in candidate_sockets:
                candidate_sockets.append(ws)

        revoked_count = 0
        for ws in candidate_sockets:
            meta_ws_id, _ = self._socket_meta.get(ws, (workspace_id or "", user_id))
            if workspace_id is not None and meta_ws_id != workspace_id:
                continue

            try:
                await ws.send_text(
                    json.dumps(
                        {
                            "event": "workspace_access_revoked",
                            "data": {
                                "code": reason,
                                "workspace_id": meta_ws_id,
                                "user_id": user_id,
                            },
                        }
                    )
                )
            except Exception:
                pass
            try:
                await ws.close(
                    code=status.WS_1008_POLICY_VIOLATION,
                    reason="Workspace membership suspended or revoked",
                )
            except Exception:
                pass
            self.disconnect(ws, meta_ws_id, user_id=user_id)
            revoked_count += 1

        return revoked_count

    async def broadcast(self, workspace_id: str, event_type: str, data: dict):
        """Broadcasts event to all active clients in the specified workspace."""
        if workspace_id not in self._active_connections:
            return

        message = json.dumps({
            "event": event_type.lower(),
            "data": data,
        }, default=str)

        dead_connections = set()
        for connection in list(self._active_connections[workspace_id]):
            try:
                await connection.send_text(message)
            except Exception as e:
                logger.warning(f"Failed to send to WebSocket: {e}")
                dead_connections.add(connection)

        for dead in dead_connections:
            self.disconnect(dead, workspace_id)

    async def broadcast_to_workspace(self, workspace_id: str, payload: dict, target_user_id: Optional[str] = None):
        """Helper to broadcast dict payload to workspace clients, optionally restricted to a target user."""
        if target_user_id:
            await self.broadcast_to_user(target_user_id, payload)
            return

        if workspace_id not in self._active_connections:
            return
        message = json.dumps(payload, default=str)
        dead_connections = set()
        for connection in list(self._active_connections[workspace_id]):
            try:
                await connection.send_text(message)
            except Exception as e:
                logger.warning(f"Failed to send to WebSocket: {e}")
                dead_connections.add(connection)
        for dead in dead_connections:
            self.disconnect(dead, workspace_id)

    async def broadcast_to_user(self, user_id: str, payload: dict):
        """Helper to broadcast dict payload exclusively to the specified recipient user's active connections."""
        if user_id not in self._user_connections:
            return
        message = json.dumps(payload, default=str)
        dead_connections = set()
        for connection in list(self._user_connections[user_id]):
            try:
                await connection.send_text(message)
            except Exception as e:
                logger.warning(f"Failed to send user-scoped WebSocket to {user_id}: {e}")
                dead_connections.add(connection)
        for dead in dead_connections:
            # find workspace to properly clean up
            for ws_id, ws_set in list(self._active_connections.items()):
                if dead in ws_set:
                    self.disconnect(dead, ws_id, user_id=user_id)
                    break
            else:
                self.disconnect(dead, "", user_id=user_id)

    async def broadcast_to_users(self, workspace_id: str, user_ids: Set[str], event_type: str, data: dict):
        """Broadcast event only to specified authorized user_ids connected to workspace_id."""
        await self.broadcast_payload_to_users(
            workspace_id,
            user_ids,
            {"event": event_type.lower(), "data": data},
        )

    async def broadcast_payload_to_users(self, workspace_id: str, user_ids: Set[str], payload: dict):
        """Broadcast arbitrary dict payload only to specified authorized user_ids connected to workspace_id."""
        if not user_ids or workspace_id not in self._active_connections:
            return
        message = json.dumps(payload, default=str)
        dead_connections = set()
        for connection in list(self._active_connections[workspace_id]):
            meta = self._socket_meta.get(connection)
            conn_uid = meta[1] if meta else None
            if conn_uid and conn_uid in user_ids:
                try:
                    await connection.send_text(message)
                except Exception as e:
                    logger.warning(f"Failed restricted WS broadcast to {conn_uid}: {e}")
                    dead_connections.add(connection)
        for dead in dead_connections:
            self.disconnect(dead, workspace_id)


ws_manager = WorkspaceWebSocketManager()


def _is_trusted_ws_origin(origin_header: Optional[str], websocket: WebSocket) -> bool:
    if not origin_header:
        return True
    try:
        parsed = urlparse(origin_header.strip())
        origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}" if parsed.scheme and parsed.netloc else ""
    except Exception:
        return False
    if not origin:
        return False

    allowed = set()
    for item in (settings.BACKEND_CORS_ORIGINS or []):
        try:
            p = urlparse(str(item).strip())
            if p.scheme and p.netloc:
                allowed.add(f"{p.scheme.lower()}://{p.netloc.lower()}")
        except Exception:
            pass

    ws_url = getattr(websocket, "url", None)
    if ws_url and getattr(ws_url, "netloc", None):
        scheme = "https" if getattr(ws_url, "scheme", "") == "wss" else "http"
        allowed.add(f"{scheme}://{ws_url.netloc.lower()}")

    return origin in allowed


async def authenticate_ws(
    websocket: WebSocket,
    token: Optional[str],
    db: AsyncSession,
    required_workspace_id: Optional[str] = None
) -> Optional[User]:
    """
    Cryptographically authenticates WebSocket handshake against active JWT session.
    Validates Origin header, rejects URL query-string tokens, reads HttpOnly cookie,
    and checks token_version, active AuthSession, and tenant membership.
    """
    query_params = getattr(websocket, "query_params", None)
    if query_params is not None and query_params.get("token"):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="URL token authentication is not supported")
        return None

    ws_headers = getattr(websocket, "headers", None)
    origin_header = ws_headers.get("origin") if ws_headers is not None else None
    if origin_header and not _is_trusted_ws_origin(origin_header, websocket):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Untrusted WebSocket origin")
        return None

    ws_cookies = getattr(websocket, "cookies", None)
    cookie_token = ws_cookies.get(settings.AUTH_COOKIE_ACCESS_NAME) if ws_cookies is not None else None
    effective_token = token if (token and token not in ("null", "undefined")) else cookie_token

    if not effective_token or effective_token in ("null", "undefined"):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Missing authentication token")
        return None

    try:
        payload = jwt.decode(
            effective_token,
            settings.JWT_SECRET,
            algorithms=[settings.ALGORITHM],
            options={"require_exp": True},
        )
        user_id: Optional[str] = payload.get("sub")
        token_type: str = payload.get("type", "access")
        session_id: Optional[str] = payload.get("sid")
        token_tv = payload.get("tv")
        exp_claim = payload.get("exp")
        if (
            not user_id
            or token_type != "access"
            or not session_id
            or token_tv is None
            or exp_claim is None
        ):
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid token claims")
            return None
        parsed_tv = int(token_tv)
        parsed_exp = float(exp_claim)
    except (JWTError, TypeError, ValueError):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token")
        return None

    res = await db.execute(
        select(User)
        .options(joinedload(User.memberships).joinedload(Membership.organization))
        .where(User.id == user_id)
    )
    user = res.unique().scalars().first()
    if not user or not user.is_active:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="User account invalid or inactive")
        return None

    current_tv = int(getattr(user, "token_version", 0) or 0)
    if parsed_tv != current_tv:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Session invalidated")
        return None

    if not await is_auth_session_active(db, str(session_id), user.id):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Session expired or revoked")
        return None

    legal_status = await get_user_legal_status(user.id, db, settings)
    if legal_status.get("production_blocked") or legal_status.get("requires_acceptance"):
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason="legal_acceptance_required",
        )
        return None

    ws_manager._socket_sessions[websocket] = (str(session_id), current_tv, parsed_exp)

    target_org_id: Optional[str] = None
    if required_workspace_id:
        org_res = await db.execute(
            select(Organization).where(
                or_(
                    Organization.id == required_workspace_id,
                    Organization.slug == required_workspace_id,
                )
            )
        )
        org = org_res.scalars().first()
        if not org:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Unauthorized tenant access")
            return None
        target_org_id = org.id

    auth_ctx = await resolve_user_membership_context(
        user,
        db=db,
        target_org_id=target_org_id,
        check_pending_invite=True,
    )
    if not auth_ctx.authorized:
        await websocket.close(
            code=status.WS_1008_POLICY_VIOLATION,
            reason=auth_ctx.reason_code or "Unauthorized workspace membership",
        )
        return None

    set_committed_value(user, "organization_id", auth_ctx.organization_id)
    set_committed_value(
        user,
        "role",
        normalize_org_role(auth_ctx.role) if auth_ctx.role is not None else None,
    )
    return user


def ws_no_db() -> Optional[AsyncSession]:
    """FastAPI dependency returning None so WebSocket handlers do not hold pooled DB connections while idle."""
    return None


@asynccontextmanager
async def open_ws_db_session(
    websocket: Optional[WebSocket] = None,
    existing_db: Optional[AsyncSession] = None,
):
    """Acquire a short-lived DB session for WebSocket auth/revalidation and release immediately."""
    if existing_db is not None and hasattr(existing_db, "execute"):
        yield existing_db
        return

    dep = get_db
    app_obj = getattr(websocket, "app", None)
    if app_obj is not None and hasattr(app_obj, "dependency_overrides"):
        dep = app_obj.dependency_overrides.get(get_db, get_db)

    agen = dep()
    try:
        session = await agen.__anext__()
    except Exception:
        await agen.aclose()
        raise
    try:
        yield session
    finally:
        await agen.aclose()


async def revalidate_ws_membership(
    websocket: WebSocket,
    user_id: str,
    workspace_id: str,
    db: Optional[AsyncSession] = None,
    *,
    min_interval_seconds: int = 60,
) -> bool:
    """
    Throttled session revalidation on WebSocket heartbeat ticks so cross-instance
    membership suspensions or removals also terminate open connections without per-message DB hits.
    """
    now = datetime.now(timezone.utc)
    sock_sess = ws_manager._socket_sessions.get(websocket)
    if not sock_sess:
        try:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid token claims")
        except Exception:
            pass
        ws_manager.disconnect(websocket, workspace_id, user_id=user_id)
        return False

    sid, bound_tv, exp_ts = sock_sess
    if now.timestamp() >= float(exp_ts):
        try:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid or expired token")
        except Exception:
            pass
        ws_manager.disconnect(websocket, workspace_id, user_id=user_id)
        return False

    last_check = ws_manager._last_revalidated.get(websocket)
    if last_check and (now - last_check).total_seconds() < min_interval_seconds:
        return True

    ws_manager._last_revalidated[websocket] = now
    async with open_ws_db_session(websocket, db) as ws_db:
        res = await ws_db.execute(
            select(User)
            .options(joinedload(User.memberships).joinedload(Membership.organization))
            .where(User.id == user_id)
        )
        user = res.unique().scalars().first()
        if not user or int(getattr(user, "token_version", 0) or 0) != bound_tv or not await is_auth_session_active(ws_db, sid, user_id):
            try:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason="Session expired or revoked")
            except Exception:
                pass
            ws_manager.disconnect(websocket, workspace_id, user_id=user_id)
            return False

        auth_ctx = await resolve_user_membership_context(
            user,
            db=ws_db,
            target_org_id=workspace_id,
            check_pending_invite=True,
        )
        if not auth_ctx.authorized:
            await ws_manager.revoke_user_workspace_sessions(
                user_id=user_id,
                workspace_id=workspace_id,
                reason=auth_ctx.reason_code or "membership_suspended",
            )
            return False

        legal_status = await get_user_legal_status(user_id, ws_db, settings)
        if legal_status.get("production_blocked") or legal_status.get("requires_acceptance"):
            await ws_manager.revoke_user_workspace_sessions(
                user_id=user_id,
                workspace_id=workspace_id,
                reason="legal_acceptance_required",
            )
            return False
    return True
