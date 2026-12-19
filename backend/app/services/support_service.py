"""
Help & Support Routing, Persistence, and Durable PostgreSQL-Backed Email Delivery.

Key guarantees:
- Technical Support routes exclusively to configured `settings.SUPPORT_EMAIL`.
- Organization Support routes exclusively to `organization.support_email` (never falls back
  to Technical Support or another organization).
- Requests are persisted in `support_requests` BEFORE attempting outbound Brevo calls,
  with database sessions/transactions closed during HTTP calls.
- Recipient delivery and requester confirmation are tracked independently.
- Failed retryable deliveries persist `next_retry_at` and recover cleanly on restart
  and periodic sweeps with bounded retries (no Redis required).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Callable, Optional, Tuple
import uuid

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.app.core.config import settings
from backend.app.database import AsyncSessionLocal
from backend.app.models import Organization, SupportRequest, User
from backend.app.services.email_service import EmailSendResult, email_service, validate_brevo_config
from backend.app.services.email_templates import (
    render_support_request_confirmation_email,
    render_support_request_recipient_email,
)
from backend.app.utils.email_validation import validate_and_normalize_email

logger = logging.getLogger("api.support")

DELIVERY_QUEUED = "queued"
DELIVERY_PROVIDER_ACCEPTED = "provider_accepted"
DELIVERY_CONFIRMED_DELIVERED = "confirmed_delivered"
DELIVERY_FAILED = "failed"
DELIVERY_UNAVAILABLE = "unavailable"
DELIVERY_SKIPPED_UNVERIFIED = "skipped_unverified"
DELIVERY_CANCELLED = "cancelled"

SUPPORT_MAX_DELIVERY_ATTEMPTS = 4  # 1 initial attempt + 3 bounded retries
SUPPORT_CLAIM_LEASE_SECONDS = 120  # Exceeds bounded provider timeouts to prevent concurrent duplicate dispatch
_RETRY_BACKOFF_SECONDS = (30, 120, 300)


@dataclass(frozen=True)
class SupportRecipientResolution:
    configured: bool
    email: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None


def resolve_support_recipient(
    *,
    support_type: str,
    org_support_email: Optional[str],
) -> SupportRecipientResolution:
    """Resolve and validate the target support email exclusively for the chosen desk."""
    if support_type == "organization":
        raw = (org_support_email or "").strip()
        if not raw:
            return SupportRecipientResolution(
                configured=False,
                error_code="organization_support_unconfigured",
                error_message="Organization support is not configured. Please contact your workspace administrator.",
            )
        try:
            normalized = validate_and_normalize_email(raw)
        except ValueError:
            return SupportRecipientResolution(
                configured=False,
                error_code="organization_support_invalid",
                error_message="Organization support email is invalid. Please contact your workspace administrator.",
            )
        return SupportRecipientResolution(configured=True, email=normalized)

    # Technical Support: exclusively configured via backend SUPPORT_EMAIL
    raw_tech = (settings.SUPPORT_EMAIL or "").strip()
    if not raw_tech:
        return SupportRecipientResolution(
            configured=False,
            error_code="technical_support_unavailable",
            error_message="Technical support email routing is currently unavailable.",
        )
    try:
        normalized_tech = validate_and_normalize_email(raw_tech)
    except ValueError:
        return SupportRecipientResolution(
            configured=False,
            error_code="technical_support_unavailable",
            error_message="Technical support email routing is misconfigured and currently unavailable.",
        )
    return SupportRecipientResolution(configured=True, email=normalized_tech)


async def generate_unique_support_reference(db: AsyncSession) -> str:
    """Generate a collision-safe uppercase reference code (e.g., SUP-3F8A19C0D2)."""
    for _ in range(10):
        candidate = f"SUP-{uuid.uuid4().hex[:10].upper()}"
        existing = await db.execute(
            select(SupportRequest.id).where(SupportRequest.reference_code == candidate).limit(1)
        )
        if existing.scalar_one_or_none() is None:
            return candidate
    return f"SUP-{uuid.uuid4().hex[:16].upper()}"


def _compute_next_retry(attempts: int, now: datetime) -> Optional[datetime]:
    if attempts >= SUPPORT_MAX_DELIVERY_ATTEMPTS:
        return None
    idx = max(0, min(attempts - 1, len(_RETRY_BACKOFF_SECONDS) - 1))
    return now + timedelta(seconds=_RETRY_BACKOFF_SECONDS[idx])


def _map_send_result(res: EmailSendResult) -> Tuple[str, Optional[str], Optional[str], bool]:
    """Map EmailSendResult -> (delivery_state, message_id, error_code, should_retry)."""
    if res.accepted:
        return (DELIVERY_PROVIDER_ACCEPTED, res.provider_message_id, None, False)
    err_code = (res.error_code or "email_delivery_failed")[:255]
    if res.retryable:
        return (DELIVERY_FAILED, None, err_code, True)
    if res.delivery_state in ("not_configured", "invalid_config"):
        return (DELIVERY_UNAVAILABLE, None, err_code, False)
    return (DELIVERY_FAILED, None, err_code, False)


def _needs_delivery(state: str, attempts: int, message_id: Optional[str]) -> bool:
    if message_id is not None:
        return False
    if state in (DELIVERY_PROVIDER_ACCEPTED, DELIVERY_CONFIRMED_DELIVERED, DELIVERY_SKIPPED_UNVERIFIED):
        return False
    return attempts < SUPPORT_MAX_DELIVERY_ATTEMPTS


async def dispatch_support_request_emails(
    *,
    request_id: str,
    db: Optional[AsyncSession] = None,
    session_factory: Callable[[], AsyncSession] = AsyncSessionLocal,
) -> Optional[SupportRequest]:
    """
    Dispatch any un-accepted recipient and/or requester confirmation emails for `request_id`.
    Closes/commits DB reads BEFORE awaiting Brevo network calls so no DB locks or
    transactions are held during external HTTP requests.
    """
    async def _load_snapshot(session: AsyncSession) -> Optional[dict]:
        res = await session.execute(
            select(SupportRequest)
            .options(selectinload(SupportRequest.user), selectinload(SupportRequest.organization))
            .where(SupportRequest.id == request_id)
        )
        req = res.scalars().first()
        if not req:
            return None
        user = req.user
        org = req.organization
        return {
            "id": req.id,
            "reference_code": req.reference_code or f"SUP-{req.id[:8].upper()}",
            "support_type": req.support_type or "technical",
            "subject": req.subject,
            "category": req.category,
            "message": req.message,
            "created_at": req.created_at or datetime.now(timezone.utc),
            "recipient_email": req.recipient_email,
            "recipient_state": req.recipient_delivery_state,
            "recipient_attempts": req.recipient_delivery_attempts or 0,
            "recipient_message_id": req.recipient_message_id,
            "requester_email": user.email if user else None,
            "requester_name": (user.display_name or user.full_name) if user else None,
            "requester_verified": bool(user and user.email_verified),
            "requester_state": req.requester_delivery_state,
            "requester_attempts": req.requester_delivery_attempts or 0,
            "requester_message_id": req.requester_message_id,
            "organization_name": org.name if org else "Workspace",
            "current_org_support_email": org.support_email if org else None,
        }

    if db is not None:
        snap = await _load_snapshot(db)
        # Ensure no uncommitted read transaction remains open while calling external Brevo API
        await db.rollback()
    else:
        async with session_factory() as ro_session:
            snap = await _load_snapshot(ro_session)

    if not snap:
        return None

    send_recipient = bool(
        snap["recipient_email"]
        and _needs_delivery(
            snap["recipient_state"],
            snap["recipient_attempts"],
            snap["recipient_message_id"],
        )
    )
    recipient_halted_reason: Optional[str] = None
    if send_recipient:
        current_target = resolve_support_recipient(
            support_type=snap["support_type"],
            org_support_email=snap["current_org_support_email"],
        )
        if not current_target.configured or current_target.email != snap["recipient_email"]:
            recipient_halted_reason = (
                "support_recipient_removed"
                if not current_target.configured
                else "support_recipient_changed"
            )
            send_recipient = False
    send_requester = bool(
        snap["requester_verified"]
        and snap["requester_email"]
        and _needs_delivery(
            snap["requester_state"],
            snap["requester_attempts"],
            snap["requester_message_id"],
        )
    )

    recipient_result: Optional[EmailSendResult] = None
    requester_result: Optional[EmailSendResult] = None

    if send_recipient:
        rendered_recipient = render_support_request_recipient_email(
            reference_code=snap["reference_code"],
            support_type=snap["support_type"],
            requester_name=snap["requester_name"],
            requester_email=snap["requester_email"] or "",
            organization_name=snap["organization_name"],
            category=snap["category"],
            subject=snap["subject"],
            message=snap["message"],
            submitted_at=snap["created_at"],
        )
        recipient_result = await email_service.send_email(
            to_email=snap["recipient_email"],
            subject=rendered_recipient.subject,
            html_content=rendered_recipient.html_content,
            text_content=rendered_recipient.text_content,
            to_name="Organization Support" if snap["support_type"] == "organization" else "Technical Support",
            reply_to_email=snap["requester_email"] if snap["requester_verified"] else None,
            reply_to_name=snap["requester_name"],
            tags=["support_request", snap["support_type"]],
            event_tag=f"support_{snap['support_type']}_recipient",
        )

    if send_requester:
        rendered_requester = render_support_request_confirmation_email(
            reference_code=snap["reference_code"],
            support_type=snap["support_type"],
            requester_name=snap["requester_name"],
            organization_name=snap["organization_name"],
            category=snap["category"],
            subject=snap["subject"],
            submitted_at=snap["created_at"],
        )
        requester_result = await email_service.send_email(
            to_email=snap["requester_email"],
            subject=rendered_requester.subject,
            html_content=rendered_requester.html_content,
            text_content=rendered_requester.text_content,
            to_name=snap["requester_name"],
            tags=["support_confirmation", snap["support_type"]],
            event_tag=f"support_{snap['support_type']}_confirmation",
        )

    now = datetime.now(timezone.utc)

    async def _persist_results(session: AsyncSession) -> Optional[SupportRequest]:
        res = await session.execute(select(SupportRequest).where(SupportRequest.id == request_id))
        req = res.scalars().first()
        if not req:
            return None

        retry_candidates = []

        if recipient_halted_reason is not None and _needs_delivery(
            req.recipient_delivery_state,
            req.recipient_delivery_attempts or 0,
            req.recipient_message_id,
        ):
            req.recipient_delivery_state = DELIVERY_CANCELLED
            req.recipient_last_error = recipient_halted_reason
        elif recipient_result is not None and _needs_delivery(
            req.recipient_delivery_state,
            req.recipient_delivery_attempts or 0,
            req.recipient_message_id,
        ):
            state, msg_id, err_code, retryable = _map_send_result(recipient_result)
            req.recipient_delivery_attempts = (req.recipient_delivery_attempts or 0) + 1
            req.recipient_delivery_state = state
            req.recipient_message_id = msg_id
            req.recipient_last_error = err_code
            if retryable:
                nxt = _compute_next_retry(req.recipient_delivery_attempts, now)
                if nxt is not None:
                    retry_candidates.append(nxt)

        if requester_result is not None and _needs_delivery(
            req.requester_delivery_state,
            req.requester_delivery_attempts or 0,
            req.requester_message_id,
        ):
            state, msg_id, err_code, retryable = _map_send_result(requester_result)
            req.requester_delivery_attempts = (req.requester_delivery_attempts or 0) + 1
            req.requester_delivery_state = state
            req.requester_message_id = msg_id
            req.requester_last_error = err_code
            if retryable:
                nxt = _compute_next_retry(req.requester_delivery_attempts, now)
                if nxt is not None:
                    retry_candidates.append(nxt)

        req.next_retry_at = min(retry_candidates) if retry_candidates else None
        req.updated_at = now
        await session.commit()
        await session.refresh(req)
        return req

    if db is not None:
        return await _persist_results(db)
    async with session_factory() as rw_session:
        return await _persist_results(rw_session)


async def process_pending_support_email_retries(
    *,
    session_factory: Callable[[], AsyncSession] = AsyncSessionLocal,
    batch_size: int = 20,
    now: Optional[datetime] = None,
) -> int:
    """
    Bounded PostgreSQL-backed retry sweep for support requests needing recipient or
    requester-confirmation delivery recovery (including after server restarts).
    Returns number of requests processed in this sweep.
    """
    now_utc = now or datetime.now(timezone.utc)
    if not validate_brevo_config().valid:
        return 0

    async with session_factory() as ro_session:
        due_stmt = (
            select(SupportRequest.id)
            .where(
                SupportRequest.next_retry_at.isnot(None),
                SupportRequest.next_retry_at <= now_utc,
                or_(
                    SupportRequest.recipient_delivery_state.in_((DELIVERY_QUEUED, DELIVERY_FAILED)),
                    SupportRequest.requester_delivery_state.in_((DELIVERY_QUEUED, DELIVERY_FAILED)),
                ),
            )
            .order_by(SupportRequest.next_retry_at.asc())
            .limit(batch_size)
        )
        due_ids = list((await ro_session.execute(due_stmt)).scalars().all())

    processed = 0
    lease_until = now_utc + timedelta(seconds=SUPPORT_CLAIM_LEASE_SECONDS)
    for req_id in due_ids:
        try:
            async with session_factory() as claim_session:
                claim_stmt = (
                    update(SupportRequest)
                    .where(
                        SupportRequest.id == req_id,
                        SupportRequest.next_retry_at.isnot(None),
                        SupportRequest.next_retry_at <= now_utc,
                        or_(
                            SupportRequest.recipient_delivery_state.in_((DELIVERY_QUEUED, DELIVERY_FAILED)),
                            SupportRequest.requester_delivery_state.in_((DELIVERY_QUEUED, DELIVERY_FAILED)),
                        ),
                    )
                    .values(next_retry_at=lease_until, updated_at=now_utc)
                )
                claim_res = await claim_session.execute(claim_stmt)
                await claim_session.commit()
                if (claim_res.rowcount or 0) != 1:
                    continue

            await dispatch_support_request_emails(
                request_id=req_id,
                session_factory=session_factory,
            )
            processed += 1
        except Exception as exc:
            logger.warning("Support email retry failed for request_id=%s (%s)", req_id, type(exc).__name__)
    return processed


class SupportEmailRetryScheduler:
    """Lightweight asyncio background runner for durable support email retries."""

    def __init__(self, interval_seconds: float = 30.0) -> None:
        self.interval_seconds = interval_seconds
        self._stop_event: Optional[asyncio.Event] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._lock = asyncio.Lock()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="support-email-retry-scheduler")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            finally:
                self._task = None
                self._stop_event = None

    async def _loop(self) -> None:
        assert self._stop_event is not None
        # Initial brief delay on startup, then recover any queued/retryable requests from prior run
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=2.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                async with self._lock:
                    await process_pending_support_email_retries()
            except Exception as exc:
                logger.warning("Support retry sweep error: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.interval_seconds)
                return
            except asyncio.TimeoutError:
                continue


support_retry_scheduler = SupportEmailRetryScheduler()
