"""
ENH-002 — Platform Legal Policies & User Acceptance Routes.
"""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import settings
from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user
from backend.app.models import User
from backend.app.services.legal_service import (
    DRAFT_POLICY_DEFINITIONS,
    POLICY_TYPES,
    LegalAcceptanceValidationError,
    get_active_legal_policies,
    get_user_legal_status,
    persist_policy_acceptances,
    serialize_published_policy,
    validate_legal_config,
    validate_policy_acceptance_submission,
)

router = APIRouter()


class LegalAcceptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accept_terms: bool = False
    acknowledge_privacy: bool = False
    terms_version: Optional[str] = None
    privacy_version: Optional[str] = None
    terms_policy_id: Optional[str] = None
    privacy_policy_id: Optional[str] = None
    user_id: Optional[str] = None


@router.get("/policies")
async def get_public_legal_policies(db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    """
    Publicly accessible endpoint returning active published Terms & Conditions
    and Privacy Policy snapshots (never fabricates unpublished policies).
    """
    active = await get_active_legal_policies(db)
    terms_pol = serialize_published_policy(active["terms"]) if active["terms"] else None
    privacy_pol = serialize_published_policy(active["privacy"]) if active["privacy"] else None
    published = bool(terms_pol and privacy_pol)
    return {
        "published": published,
        "terms": terms_pol,
        "privacy": privacy_pol,
        "message": None
        if published
        else "Published legal policies are not yet available in this environment.",
    }


@router.get("/policies/{policy_type}")
async def get_public_legal_policy(
    policy_type: str,
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Publicly accessible endpoint returning one active published legal policy."""
    clean_type = (policy_type or "").strip().lower()
    if clean_type not in POLICY_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_policy_type",
                "message": "Policy type must be 'terms' or 'privacy'.",
            },
        )

    active = await get_active_legal_policies(db)
    pol = active.get(clean_type)
    if not pol:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "legal_policy_not_published",
                "message": "This legal policy has not yet been published.",
            },
        )
    return serialize_published_policy(pol)


@router.get("/drafts")
async def get_development_legal_drafts():
    """
    Development/testing-only review endpoint for the supplied unapproved policy drafts.
    Disabled in production. Never represents drafts as published policies.
    """
    if not settings.is_explicit_dev_or_test:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Draft inspection is unavailable in this environment."},
        )
    cfg = validate_legal_config(settings)
    return {
        "approved_for_production": False,
        "legal_config_valid": cfg.valid,
        "legal_config_error_code": cfg.error_code,
        "missing_fields": cfg.missing_fields,
        "invalid_fields": cfg.invalid_fields,
        "drafts": DRAFT_POLICY_DEFINITIONS,
    }


@router.post("/policies")
@router.post("/policies/publish")
async def reject_http_policy_publication(
    current_user: User = Depends(get_current_active_user),
):
    """
    Platform-level policies cannot be published or modified via workspace HTTP APIs
    by organization owners, administrators, or members.
    """
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": "policy_publication_forbidden",
            "message": "Platform legal policy publication is restricted to deployment administrators; organization roles cannot publish or modify legal policies.",
        },
    )


@router.get("/status")
async def get_my_legal_acceptance_status(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Return active legal policy acceptance status for the authenticated user."""
    return await get_user_legal_status(current_user.id, db, settings)


@router.post("/accept")
async def accept_active_legal_policies(
    payload: LegalAcceptRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """
    Record explicit Terms & Conditions acceptance and Privacy Policy acknowledgment
    for the authenticated user against the currently active policy versions.
    """
    if payload.user_id and payload.user_id.strip() != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "unauthorized_policy_acceptance",
                "message": "Legal policies can only be accepted by the authenticated user for their own account.",
            },
        )

    try:
        validated = await validate_policy_acceptance_submission(
            db,
            accept_terms=payload.accept_terms,
            acknowledge_privacy=payload.acknowledge_privacy,
            terms_version=payload.terms_version,
            privacy_version=payload.privacy_version,
            terms_policy_id=payload.terms_policy_id,
            privacy_policy_id=payload.privacy_policy_id,
            cfg_settings=settings,
        )
    except LegalAcceptanceValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": exc.message, **exc.extra},
        )

    if validated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "code": "legal_policy_not_published",
                "message": "No published legal policies are active in this environment.",
            },
        )

    active_terms, active_privacy = validated
    await persist_policy_acceptances(
        db,
        user_id=current_user.id,
        terms_policy=active_terms,
        privacy_policy=active_privacy,
        acceptance_source="policy_prompt",
        commit=True,
    )
    updated_status = await get_user_legal_status(current_user.id, db, settings)
    return {
        "success": True,
        "accepted": True,
        **updated_status,
    }
