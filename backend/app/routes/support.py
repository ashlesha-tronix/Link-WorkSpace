import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user
from backend.app.models import Organization, SupportRequest, User
from backend.app.schemas import (
    SupportConfigResponse,
    SupportRequestCreate,
    SupportRequestResponse,
)
from backend.app.services.email_service import validate_brevo_config
from backend.app.services.support_service import (
    DELIVERY_QUEUED,
    DELIVERY_SKIPPED_UNVERIFIED,
    SUPPORT_CLAIM_LEASE_SECONDS,
    dispatch_support_request_emails,
    generate_unique_support_reference,
    resolve_support_recipient,
)
from backend.app.utils.db_errors import is_unique_constraint_violation

router = APIRouter()

# In-memory per-user sliding window rate limiting
_SUPPORT_RATE_LIMITS: Dict[str, List[float]] = defaultdict(list)
_SUPPORT_RATE_LIMIT_MAX = 5  # Max 5 requests per 60 seconds per user
_SUPPORT_RATE_LIMIT_WINDOW = 60.0  # 60 seconds window


@router.get(
    "/config",
    response_model=SupportConfigResponse,
    summary="Retrieve Help & Support desk availability for current user's organization",
)
async def get_support_config(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    if not current_user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Authenticated user is not associated with an organization.",
        )

    org_res = await db.execute(
        select(Organization).where(Organization.id == current_user.organization_id)
    )
    org = org_res.scalars().first()
    if not org:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organization not found.")

    brevo_valid = validate_brevo_config().valid
    tech_res = resolve_support_recipient(support_type="technical", org_support_email=None)
    org_res_cfg = resolve_support_recipient(
        support_type="organization",
        org_support_email=org.support_email,
    )

    return SupportConfigResponse(
        technical_support_available=bool(tech_res.configured),
        organization_support_available=bool(org_res_cfg.configured),
        brevo_configured=brevo_valid,
        organization_name=org.name,
    )


@router.post(
    "/requests",
    response_model=SupportRequestResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a technical or organization support request",
)
async def create_support_request(
    support_in: SupportRequestCreate,
    x_idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Persist a support request scoped to the authenticated user and active organization,
    resolve the exclusive support desk recipient (technical vs organization), and dispatch
    recipient + requester confirmation emails via Brevo with durable retry state.
    """
    if not current_user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Authenticated user is not associated with an organization.",
        )

    effective_key = (support_in.client_request_key or (x_idempotency_key or "").strip() or None)
    if effective_key:
        effective_key = effective_key[:64]
        existing_res = await db.execute(
            select(SupportRequest).where(
                SupportRequest.user_id == current_user.id,
                SupportRequest.client_request_key == effective_key,
            )
        )
        existing_req = existing_res.scalars().first()
        if existing_req is not None:
            return existing_req

    # Rate limiting check (evaluated only for non-idempotent-replay submissions)
    now_ts = time.time()
    cutoff = now_ts - _SUPPORT_RATE_LIMIT_WINDOW
    user_requests = [t for t in _SUPPORT_RATE_LIMITS[current_user.id] if t > cutoff]
    if len(user_requests) >= _SUPPORT_RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Support request rate limit exceeded. Please wait a minute before submitting again.",
        )

    org_res = await db.execute(
        select(Organization).where(Organization.id == current_user.organization_id)
    )
    org = org_res.scalars().first()
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Organization not found.",
        )

    recipient_cfg = resolve_support_recipient(
        support_type=support_in.support_type,
        org_support_email=org.support_email,
    )
    if not recipient_cfg.configured or not recipient_cfg.email:
        if support_in.support_type == "organization":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": recipient_cfg.error_code or "organization_support_unconfigured",
                    "message": recipient_cfg.error_message
                    or "Organization support is not configured. Please contact your workspace administrator.",
                },
            )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": recipient_cfg.error_code or "technical_support_unavailable",
                "message": recipient_cfg.error_message
                or "Technical support email routing is currently unavailable.",
            },
        )

    user_requests.append(now_ts)
    _SUPPORT_RATE_LIMITS[current_user.id] = user_requests

    reference_code = await generate_unique_support_reference(db)
    now_utc = datetime.now(timezone.utc)
    requester_initial_state = (
        DELIVERY_QUEUED if current_user.email_verified else DELIVERY_SKIPPED_UNVERIFIED
    )

    support_req = SupportRequest(
        reference_code=reference_code,
        support_type=support_in.support_type,
        user_id=current_user.id,
        organization_id=current_user.organization_id,
        subject=support_in.subject,
        category=support_in.category,
        message=support_in.message,
        status="open",
        recipient_email=recipient_cfg.email,
        recipient_delivery_state=DELIVERY_QUEUED,
        recipient_delivery_attempts=0,
        requester_delivery_state=requester_initial_state,
        requester_delivery_attempts=0,
        next_retry_at=now_utc + timedelta(seconds=SUPPORT_CLAIM_LEASE_SECONDS),
        client_request_key=effective_key,
        created_at=now_utc,
        updated_at=now_utc,
    )

    db.add(support_req)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if effective_key and is_unique_constraint_violation(
            exc,
            constraint_names=("uq_support_requests_user_client_key",),
            column_tokens=("client_request_key",),
        ):
            dup_res = await db.execute(
                select(SupportRequest).where(
                    SupportRequest.user_id == current_user.id,
                    SupportRequest.client_request_key == effective_key,
                )
            )
            dup_req = dup_res.scalars().first()
            if dup_req is not None:
                return dup_req
        raise

    await db.refresh(support_req)
    req_id = support_req.id

    # Commit persisted record before any outbound Brevo call; never fail request creation on email errors
    try:
        updated_req = await dispatch_support_request_emails(request_id=req_id, db=db)
        if updated_req is not None:
            return updated_req
    except Exception:
        # Request remains persisted in support_requests with queued/retryable state
        pass

    return support_req
