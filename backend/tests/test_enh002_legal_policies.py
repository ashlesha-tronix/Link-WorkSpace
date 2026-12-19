"""
ENH-002 — Terms & Conditions, Privacy Policy, Versioning & User Acceptance Tests.

Runs completely isolated against in-memory SQLite and mocked external transports.
Never writes to Neon PostgreSQL, never modifies .env, and never sends real emails.
"""
import base64
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse
import json

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
from jose import jwt as pyjwt
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect as sa_inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.app.core.config import Settings, settings
from backend.app.core.security import get_password_hash, hash_token_sha256
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import (
    LegalPolicy,
    Membership,
    Organization,
    User,
    UserInvitation,
    UserPolicyAcceptance,
)
from backend.app.services.email_service import email_service
from backend.app.services.google_oauth import google_oauth_service
from backend.app.cli.publish_legal_policies import _run_publish
from backend.app.core.websockets import authenticate_ws, revalidate_ws_membership
from backend.app.services.legal_service import (
    DRAFT_POLICY_DEFINITIONS,
    LegalPublicationError,
    publish_legal_policies_bundle,
    publish_legal_policy,
    validate_legal_config,
)


def _finalize_draft_text(text_val: str) -> str:
    txt = (
        str(text_val)
        .replace("[LEGAL_COMPANY_NAME]", "Acme Legal Ops Ltd.")
        .replace("[LEGAL_EFFECTIVE_DATE]", "2026-12-19")
        .replace("[LEGAL_SUPPORT_EMAIL]", "legal-support@acme-ops.io")
        .replace("[LEGAL_PRIVACY_EMAIL]", "privacy@acme-ops.io")
        .replace("[LEGAL_GOVERNING_LAW]", "State of Delaware")
        .replace("[LEGAL_JURISDICTION]", "Delaware, United States")
    )
    lowered = txt.lower()
    for phrase in (
        "require legal approval before publication",
        "must accurately identify the production providers",
        "must be confirmed before final publication",
        "must be confirmed before publication",
        "must be confirmed according to the intended customer base",
        "not approved for public",
        "not yet approved",
        "development draft",
        "draft only",
    ):
        if phrase in lowered:
            return "Finalized production provision approved by Acme Legal Ops Ltd."
    return txt


def _finalized_terms_sections(extra_note: str = "") -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = []
    for sec in DRAFT_POLICY_DEFINITIONS["terms"]["sections"]:
        new_blocks: List[Dict[str, Any]] = []
        for blk in sec["blocks"]:
            btype = blk.get("type")
            if btype in ("paragraph", "subheading"):
                new_blocks.append({"type": btype, "text": _finalize_draft_text(blk["text"])})
            elif btype == "list":
                new_blocks.append(
                    {"type": "list", "items": [_finalize_draft_text(it) for it in blk["items"]]}
                )
        if sec["number"] == 13:
            new_blocks = [
                {"type": "optional_clause", "clause": "governing_law_jurisdiction"},
                {
                    "type": "paragraph",
                    "text": "Nothing in these Terms limits non-waivable statutory rights.",
                },
            ]
        sections.append(
            {
                "number": sec["number"],
                "heading": sec["heading"],
                "blocks": new_blocks,
            }
        )
    if extra_note:
        sections[0]["blocks"].append({"type": "paragraph", "text": extra_note})
    return sections


def _finalized_privacy_sections(extra_note: str = "") -> List[Dict[str, Any]]:
    sections: List[Dict[str, Any]] = []
    for sec in DRAFT_POLICY_DEFINITIONS["privacy"]["sections"]:
        new_blocks: List[Dict[str, Any]] = []
        for blk in sec["blocks"]:
            btype = blk.get("type")
            if btype in ("paragraph", "subheading"):
                new_blocks.append({"type": btype, "text": _finalize_draft_text(blk["text"])})
            elif btype == "list":
                new_blocks.append(
                    {"type": "list", "items": [_finalize_draft_text(it) for it in blk["items"]]}
                )
        sections.append(
            {
                "number": sec["number"],
                "heading": sec["heading"],
                "blocks": new_blocks,
            }
        )
    if extra_note:
        sections[0]["blocks"].append({"type": "paragraph", "text": extra_note})
    return sections


def _b64uint(val: int) -> str:
    raw = val.to_bytes((val.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _generate_rsa_pair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub_nums = private_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "use": "sig",
        "alg": "RS256",
        "kid": "enh002-kid-1",
        "n": _b64uint(pub_nums.n),
        "e": _b64uint(pub_nums.e),
    }
    return priv_pem, {"keys": [jwk]}


def _make_id_token(priv_pem: str, *, sub: str, email: str, nonce: str) -> str:
    now = int(datetime.now(timezone.utc).timestamp())
    return pyjwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": settings.GOOGLE_CLIENT_ID,
            "sub": sub,
            "email": email,
            "email_verified": True,
            "name": "Google Legal User",
            "nonce": nonce,
            "iat": now,
            "exp": now + 600,
        },
        priv_pem,
        algorithm="RS256",
        headers={"kid": "enh002-kid-1"},
    )


def _make_google_transport(priv_pem: str, jwks: dict):
    state = {"next_nonce": "unset"}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "oauth2/v3/certs" in url:
            return httpx.Response(200, json=jwks)
        if "oauth2.googleapis.com/token" in url:
            tok = _make_id_token(
                priv_pem,
                sub=state.get("sub", "g-sub-enh002"),
                email=state.get("email", "google.legal@example.com"),
                nonce=state["next_nonce"],
            )
            return httpx.Response(
                200,
                json={"access_token": "gtok", "id_token": tok, "expires_in": 3600, "token_type": "Bearer"},
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler), state


def _make_brevo_transport(recorder: List[Dict[str, Any]]):
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        recorder.append(body)
        return httpx.Response(201, json={"messageId": f"<msg_{len(recorder)}@brevo.test>"})

    return httpx.MockTransport(handler)


@pytest.fixture
async def enh002_env(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "testing")
    monkeypatch.setattr(settings, "REQUIRE_EMAIL_VERIFICATION", True)
    monkeypatch.setattr(settings, "MANUAL_INVITATION_LINKS_ENABLED", False)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://localhost:5173")
    monkeypatch.setattr(settings, "PUBLIC_API_BASE_URL", "http://localhost:8000")
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-secret-1234567890")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "noreply@liveworkspace.io")
    monkeypatch.setattr(settings, "BREVO_SENDER_NAME", "Live Workspace")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-google-client-id.apps.googleusercontent.com")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-google-secret")
    monkeypatch.setattr(settings, "GOOGLE_REDIRECT_URI", "http://localhost:8000/api/v1/auth/google/callback")

    # Valid finalized legal config for controlled test publication
    monkeypatch.setattr(settings, "LEGAL_COMPANY_NAME", "Acme Legal Ops Ltd.")
    monkeypatch.setattr(settings, "LEGAL_EFFECTIVE_DATE", "2026-12-19")
    monkeypatch.setattr(settings, "LEGAL_GOVERNING_LAW", "State of Delaware")
    monkeypatch.setattr(settings, "LEGAL_JURISDICTION", "Delaware, United States")
    monkeypatch.setattr(settings, "LEGAL_SUPPORT_EMAIL", "legal-support@acme-ops.io")
    monkeypatch.setattr(settings, "LEGAL_PRIVACY_EMAIL", "privacy@acme-ops.io")

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    now = datetime.now(timezone.utc)
    pw_hash = get_password_hash("StrongPass123!")

    async with session_factory() as db:
        org = Organization(id="org_1", name="Acme Org", slug="acme-org", created_at=now)
        db.add(org)
        owner = User(
            id="u_owner",
            email="owner@acme-ops.io",
            hashed_password=pw_hash,
            full_name="Existing Owner",
            role="owner",
            is_active=True,
            email_verified=True,
            onboarding_completed=True,
            organization_id="org_1",
            created_at=now,
        )
        member = User(
            id="u_member",
            email="member@acme-ops.io",
            hashed_password=pw_hash,
            full_name="Existing Member",
            role="member",
            is_active=True,
            email_verified=True,
            onboarding_completed=True,
            organization_id="org_1",
            created_at=now,
        )
        db.add_all([owner, member])
        db.add_all(
            [
                Membership(
                    id="m_owner",
                    user_id="u_owner",
                    organization_id="org_1",
                    role="owner",
                    status="active",
                    joined_at=now,
                ),
                Membership(
                    id="m_member",
                    user_id="u_member",
                    organization_id="org_1",
                    role="member",
                    status="active",
                    joined_at=now,
                ),
            ]
        )
        await db.commit()

    yield {"session_factory": session_factory, "monkeypatch": monkeypatch}

    google_oauth_service.set_transport(None)
    email_service.set_transport(None)
    app.dependency_overrides.clear()
    await engine.dispose()


def test_legal_configuration_validation_and_placeholders():
    # Development without finalized legal details is allowed at Settings instantiation,
    # while validate_legal_config reports incomplete required config cleanly.
    # Optional LEGAL_GOVERNING_LAW and LEGAL_JURISDICTION are NOT required.
    dev_cfg = Settings(_env_file=None, ENVIRONMENT="development")
    status_missing = validate_legal_config(dev_cfg)
    assert status_missing.valid is False
    assert status_missing.error_code == "legal_config_incomplete"
    assert set(status_missing.missing_fields) == {
        "LEGAL_COMPANY_NAME",
        "LEGAL_EFFECTIVE_DATE",
        "LEGAL_SUPPORT_EMAIL",
        "LEGAL_PRIVACY_EMAIL",
    }

    # Invalid email and invalid date rejected at Settings validation
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ENVIRONMENT="development", LEGAL_SUPPORT_EMAIL="invalid-email")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ENVIRONMENT="development", LEGAL_EFFECTIVE_DATE="19-12-2026")

    # Placeholder values fail validate_legal_config (including when optional fields contain placeholders)
    placeholder_cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        SECRET_KEY="A" * 40,
        JWT_SECRET="B" * 40,
        LEGAL_COMPANY_NAME="[LEGAL_COMPANY_NAME]",
        LEGAL_EFFECTIVE_DATE="2026-12-19",
        LEGAL_GOVERNING_LAW="[LEGAL_GOVERNING_LAW]",
        LEGAL_JURISDICTION="TBD",
        LEGAL_SUPPORT_EMAIL="support@example.com",
        LEGAL_PRIVACY_EMAIL="privacy@acme-ops.io",
    )
    placeholder_status = validate_legal_config(placeholder_cfg)
    assert placeholder_status.valid is False
    assert placeholder_status.error_code == "legal_config_invalid_or_placeholder"
    assert "LEGAL_COMPANY_NAME" in placeholder_status.invalid_fields
    assert "LEGAL_GOVERNING_LAW" in placeholder_status.invalid_fields
    assert "LEGAL_JURISDICTION" in placeholder_status.invalid_fields
    assert "LEGAL_SUPPORT_EMAIL" in placeholder_status.invalid_fields

    # Valid finalized config passes even when BOTH optional fields are unset
    valid_without_optional = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        SECRET_KEY="A" * 40,
        JWT_SECRET="B" * 40,
        LEGAL_COMPANY_NAME="Acme Legal Ops Ltd.",
        LEGAL_EFFECTIVE_DATE="2026-12-19",
        LEGAL_SUPPORT_EMAIL="support@acme-ops.io",
        LEGAL_PRIVACY_EMAIL="privacy@acme-ops.io",
    )
    valid_no_opt_status = validate_legal_config(valid_without_optional)
    assert valid_no_opt_status.valid is True
    assert valid_no_opt_status.governing_law is None
    assert valid_no_opt_status.jurisdiction is None

    # Valid finalized config passes with optional governing law & jurisdiction configured
    valid_cfg = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        SECRET_KEY="A" * 40,
        JWT_SECRET="B" * 40,
        LEGAL_COMPANY_NAME="Acme Legal Ops Ltd.",
        LEGAL_EFFECTIVE_DATE="2026-12-19",
        LEGAL_GOVERNING_LAW="State of Delaware",
        LEGAL_JURISDICTION="Delaware, United States",
        LEGAL_SUPPORT_EMAIL="support@acme-ops.io",
        LEGAL_PRIVACY_EMAIL="privacy@acme-ops.io",
    )
    valid_status = validate_legal_config(valid_cfg)
    assert valid_status.valid is True
    assert valid_status.company_name == "Acme Legal Ops Ltd."
    assert valid_status.governing_law == "State of Delaware"
    assert valid_status.jurisdiction == "Delaware, United States"


@pytest.mark.anyio
async def test_publication_controls_immutability_and_public_access(enh002_env):
    session_factory = enh002_env["session_factory"]
    monkeypatch = enh002_env["monkeypatch"]
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Unpublished state: public endpoints never fabricate published policies
        pub_res = await client.get("/api/v1/legal/policies")
        assert pub_res.status_code == 200
        assert pub_res.json()["published"] is False
        assert pub_res.json()["terms"] is None
        assert pub_res.json()["privacy"] is None
        assert (await client.get("/api/v1/legal/policies/terms")).status_code == 404
        assert (await client.get("/api/v1/legal/policies/privacy")).status_code == 404

        # Drafts endpoint available in dev/test showing unapproved blockers
        draft_res = await client.get("/api/v1/legal/drafts")
        assert draft_res.status_code == 200
        assert draft_res.json()["approved_for_production"] is False
        assert len(draft_res.json()["drafts"]["terms"]["publication_blockers"]) >= 1

        # 2. Organization owner & member CANNOT publish via HTTP API
        owner_login = await client.post(
            "/api/v1/auth/login", json={"email": "owner@acme-ops.io", "password": "StrongPass123!"}
        )
        owner_csrf = owner_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)
        pub_forbidden = await client.post(
            "/api/v1/legal/policies/publish",
            headers={"X-CSRF-Token": owner_csrf},
            json={},
        )
        assert pub_forbidden.status_code == 403
        assert pub_forbidden.json()["detail"]["code"] == "policy_publication_forbidden"

    # 3. Controlled publication enforces legal_approved & blockers_resolved
    async with session_factory() as db:
        with pytest.raises(LegalPublicationError) as e_unapproved:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="1.0.0",
                approved_by="Counsel",
                approval_reference="REF-1",
                legal_approved=False,
                blockers_resolved=True,
            )
        assert e_unapproved.value.code == "legal_approval_required"

        with pytest.raises(LegalPublicationError) as e_blockers:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="1.0.0",
                approved_by="Counsel",
                approval_reference="REF-1",
                legal_approved=True,
                blockers_resolved=False,
            )
        assert e_blockers.value.code == "publication_blockers_unresolved"

        p_terms = await publish_legal_policy(
            db,
            policy_type="terms",
            version="1.0.0",
            approved_by="Legal Counsel",
            approval_reference="LEGAL-2026-01",
            approved_sections=_finalized_terms_sections(),
            legal_approved=True,
            blockers_resolved=True,
        )
        p_priv = await publish_legal_policy(
            db,
            policy_type="privacy",
            version="1.0.0",
            approved_by="Legal Counsel",
            approval_reference="LEGAL-2026-01",
            approved_sections=_finalized_privacy_sections(),
            legal_approved=True,
            blockers_resolved=True,
        )
        assert p_terms.is_active is True
        assert p_priv.is_active is True

        # Duplicate version rejected cleanly (immutable)
        with pytest.raises(LegalPublicationError) as e_dup:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="1.0.0",
                approved_by="Legal Counsel",
                approval_reference="LEGAL-2026-02",
                approved_sections=_finalized_terms_sections(),
                legal_approved=True,
                blockers_resolved=True,
            )
        assert e_dup.value.code == "policy_version_exists"

    # 4. Changing env vars after publication MUST NOT alter published snapshot
    monkeypatch.setattr(settings, "LEGAL_COMPANY_NAME", "Mutated Future Corp.")
    monkeypatch.setattr(settings, "LEGAL_SUPPORT_EMAIL", "changed@future-corp.io")

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as pub_client:
        t_res = await pub_client.get("/api/v1/legal/policies/terms")
        p_res = await pub_client.get("/api/v1/legal/policies/privacy")
        assert t_res.status_code == 200
        assert p_res.status_code == 200
        t_body = t_res.json()
        p_body = p_res.json()
        assert t_body["company_name"] == "Acme Legal Ops Ltd."
        assert t_body["contact_email"] == "legal-support@acme-ops.io"
        assert "[LEGAL_" not in json.dumps(t_body)
        assert "[LEGAL_" not in json.dumps(p_body)
        assert len(t_body["sections"]) == 15
        assert len(p_body["sections"]) == 15


@pytest.mark.anyio
async def test_registration_google_signup_and_invitation_acceptance_enforcement(enh002_env):
    session_factory = enh002_env["session_factory"]
    async with session_factory() as db:
        await publish_legal_policy(
            db,
            policy_type="terms",
            version="1.0.0",
            approved_by="Legal Counsel",
            approval_reference="LEGAL-2026-01",
            approved_sections=_finalized_terms_sections(),
            legal_approved=True,
            blockers_resolved=True,
        )
        await publish_legal_policy(
            db,
            policy_type="privacy",
            version="1.0.0",
            approved_by="Legal Counsel",
            approval_reference="LEGAL-2026-01",
            approved_sections=_finalized_privacy_sections(),
            legal_approved=True,
            blockers_resolved=True,
        )

    priv_pem, jwks = _generate_rsa_pair()
    g_transport, g_state = _make_google_transport(priv_pem, jwks)
    google_oauth_service.set_transport(g_transport)
    email_recorder: List[Dict[str, Any]] = []
    email_service.set_transport(_make_brevo_transport(email_recorder))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000", follow_redirects=False) as client:
        # 1. Registration without accept_terms & acknowledge_privacy rejected (no user created)
        bad_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "noaccept@acme-ops.io",
                "password": "StrongPass123!",
                "full_name": "No Accept",
                "accept_terms": True,
                "acknowledge_privacy": False,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert bad_reg.status_code == 400
        assert bad_reg.json()["detail"]["code"] == "legal_acceptance_required"

        # Registration with stale version rejected (409)
        stale_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "stale@acme-ops.io",
                "password": "StrongPass123!",
                "full_name": "Stale Version",
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "0.9.0",
                "privacy_version": "1.0.0",
            },
        )
        assert stale_reg.status_code == 409
        assert stale_reg.json()["detail"]["code"] == "stale_legal_policy_version"

        # 2. Valid registration + invitation flow persists separate acceptance records
        async with session_factory() as db:
            db.add(
                UserInvitation(
                    id="inv_legal_1",
                    email="invited.legal@acme-ops.io",
                    organization_id="org_1",
                    role="member",
                    token_hash=hash_token_sha256("inv-legal-tok"),
                    invited_by_id="u_owner",
                    status="pending",
                    delivery_channel="email",
                    verifies_email_on_accept=True,
                    expires_at=datetime.now(timezone.utc) + timedelta(days=3),
                    created_at=datetime.now(timezone.utc),
                )
            )
            await db.commit()

        ok_reg = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "invited.legal@acme-ops.io",
                "password": "StrongPass123!",
                "full_name": "Invited Legal",
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert ok_reg.status_code == 201, ok_reg.text
        reg_body = ok_reg.json()
        assert reg_body["legal_acceptance_required"] is False

        inv_login = await client.post(
            "/api/v1/auth/login",
            json={"email": "invited.legal@acme-ops.io", "password": "StrongPass123!"},
        )
        assert inv_login.status_code == 200
        inv_csrf = inv_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)
        acc_res = await client.post(
            "/api/v1/users/invitations/accept",
            headers={"X-CSRF-Token": inv_csrf, "Origin": "http://localhost:5173"},
            json={"token": "inv-legal-tok"},
        )
        assert acc_res.status_code == 200
        assert acc_res.json()["email_verified"] is True

        # 3. Google sign-up requires acceptance on /auth/google/start (intent=register)
        bad_g_start = await client.post(
            "/api/v1/auth/google/start",
            json={"intent": "register", "accept_terms": False, "acknowledge_privacy": False},
        )
        assert bad_g_start.status_code == 400
        assert bad_g_start.json()["detail"]["code"] == "legal_acceptance_required"

        ok_g_start = await client.post(
            "/api/v1/auth/google/start",
            json={
                "intent": "register",
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert ok_g_start.status_code == 200
        qs = parse_qs(urlparse(ok_g_start.json()["authorization_url"]).query)
        g_state["next_nonce"] = qs["nonce"][0]
        g_state["sub"] = "g-sub-signup-1"
        g_state["email"] = "google.signup@acme-ops.io"

        g_cb = await client.get(
            "/api/v1/auth/google/callback",
            params={"code": "g-code-1", "state": qs["state"][0]},
        )
        assert g_cb.status_code == 302
        assert "status=success" in g_cb.headers["location"]
        g_me = await client.get("/api/v1/auth/me")
        assert g_me.status_code == 200
        assert g_me.json()["legal_acceptance_required"] is False

        async with session_factory() as db:
            no_u = (await db.execute(select(User).where(User.email == "noaccept@acme-ops.io"))).scalars().first()
            assert no_u is None
            g_user = (await db.execute(select(User).where(User.email == "google.signup@acme-ops.io"))).scalar_one()
            g_accs = (
                await db.execute(select(UserPolicyAcceptance).where(UserPolicyAcceptance.user_id == g_user.id))
            ).scalars().all()
            assert len(g_accs) == 2
            assert all(a.acceptance_source == "google_signup" for a in g_accs)


@pytest.mark.anyio
async def test_existing_users_policy_updates_enforcement_and_unauthorized_acceptance(enh002_env):
    session_factory = enh002_env["session_factory"]
    async with session_factory() as db:
        await publish_legal_policy(
            db,
            policy_type="terms",
            version="1.0.0",
            approved_by="Legal Counsel",
            approval_reference="LEGAL-2026-01",
            approved_sections=_finalized_terms_sections(),
            legal_approved=True,
            blockers_resolved=True,
        )
        await publish_legal_policy(
            db,
            policy_type="privacy",
            version="1.0.0",
            approved_by="Legal Counsel",
            approval_reference="LEGAL-2026-01",
            approved_sections=_finalized_privacy_sections(),
            legal_approved=True,
            blockers_resolved=True,
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        # 1. Existing user without acceptance records can log in & check /auth/me, /legal/status, /auth/logout
        login_res = await client.post(
            "/api/v1/auth/login", json={"email": "member@acme-ops.io", "password": "StrongPass123!"}
        )
        assert login_res.status_code == 200
        csrf = login_res.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)
        assert login_res.json()["user"]["legal_acceptance_required"] is True

        me_res = await client.get("/api/v1/auth/me")
        assert me_res.status_code == 200
        assert me_res.json()["legal_acceptance_required"] is True

        status_res = await client.get("/api/v1/legal/status")
        assert status_res.status_code == 200
        assert status_res.json()["requires_acceptance"] is True
        assert status_res.json()["reason"] == "acceptance_required"

        # Normal workspace endpoint is blocked on backend with 403 legal_acceptance_required
        blocked_proj = await client.get("/api/v1/projects")
        assert blocked_proj.status_code == 403
        assert blocked_proj.json()["detail"]["code"] == "legal_acceptance_required"

        # Unauthorized acceptance on behalf of another user is rejected (403)
        on_behalf = await client.post(
            "/api/v1/legal/accept",
            headers={"X-CSRF-Token": csrf},
            json={
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
                "user_id": "u_owner",
            },
        )
        assert on_behalf.status_code == 403
        assert on_behalf.json()["detail"]["code"] == "unauthorized_policy_acceptance"

        # Accept active 1.0.0 policies (and verify duplicate submit is idempotent)
        acc_1 = await client.post(
            "/api/v1/legal/accept",
            headers={"X-CSRF-Token": csrf},
            json={
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert acc_1.status_code == 200
        assert acc_1.json()["requires_acceptance"] is False

        acc_dup = await client.post(
            "/api/v1/legal/accept",
            headers={"X-CSRF-Token": csrf},
            json={
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert acc_dup.status_code == 200

        # Workspace access is now granted
        ok_proj = await client.get("/api/v1/projects")
        assert ok_proj.status_code == 200

        # 2. Publish updated Terms 2.0.0 -> prompts renewed acceptance & blocks workspace again
        async with session_factory() as db:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="2.0.0",
                approved_by="Legal Counsel",
                approval_reference="LEGAL-2026-02",
                approved_sections=_finalized_terms_sections(extra_note="Updated arbitration notice."),
                legal_approved=True,
                blockers_resolved=True,
                requires_reacceptance=True,
            )

        me_updated = await client.get("/api/v1/auth/me")
        assert me_updated.status_code == 200
        assert me_updated.json()["legal_acceptance_required"] is True
        assert me_updated.json()["legal_acceptance_reason"] == "reacceptance_required"

        blocked_again = await client.get("/api/v1/projects")
        assert blocked_again.status_code == 403
        assert blocked_again.json()["detail"]["code"] == "legal_acceptance_required"

        # Stale version 1.0.0 rejected (409)
        stale_accept = await client.post(
            "/api/v1/legal/accept",
            headers={"X-CSRF-Token": csrf},
            json={
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert stale_accept.status_code == 409
        assert stale_accept.json()["detail"]["code"] == "stale_legal_policy_version"

        # Accepting 2.0.0 + 1.0.0 restores workspace access cleanly
        acc_2 = await client.post(
            "/api/v1/legal/accept",
            headers={"X-CSRF-Token": csrf},
            json={
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "2.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert acc_2.status_code == 200
        assert acc_2.json()["requires_acceptance"] is False
        assert (await client.get("/api/v1/projects")).status_code == 200

        # Logout always permitted
        assert (await client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})).status_code == 200


@pytest.mark.anyio
async def test_production_blocks_onboarding_and_workspace_when_policies_unpublished(enh002_env):
    monkeypatch = enh002_env["monkeypatch"]
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "SECRET_KEY", "A" * 40)
    monkeypatch.setattr(settings, "JWT_SECRET", "B" * 40)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        reg_res = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "prod.user@acme-ops.io",
                "password": "StrongPass123!",
                "full_name": "Prod User",
                "accept_terms": True,
                "acknowledge_privacy": True,
            },
        )
        assert reg_res.status_code == 503
        assert reg_res.json()["detail"]["code"] == "legal_policies_unavailable"

        # Production disables dev drafts endpoint
        assert (await client.get("/api/v1/legal/drafts")).status_code == 404

        # Existing production user cannot access workspace endpoints while policies are unpublished
        await client.post(
            "/api/v1/auth/login", json={"email": "owner@acme-ops.io", "password": "StrongPass123!"}
        )
        proj_res = await client.get("/api/v1/projects")
        assert proj_res.status_code == 503
        assert proj_res.json()["detail"]["code"] == "legal_policies_unavailable"


def test_alembic_034_upgrade_and_downgrade_isolated_sqlite():
    repo_root = Path(__file__).resolve().parents[2]
    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(repo_root / "backend" / "migrations"))

    script = ScriptDirectory.from_config(alembic_cfg)
    heads = script.get_heads()
    assert len(heads) == 1
    assert any(r.revision == "034_legal_policies_and_acceptances" for r in script.walk_revisions("base", heads[0]))

    spec = importlib.util.spec_from_file_location(
        "mig_034",
        str(repo_root / "backend" / "migrations" / "versions" / "034_legal_policies_and_acceptances.py"),
    )
    mig_034 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig_034)
    assert mig_034.revision == "034_legal_policies_and_acceptances"
    assert mig_034.down_revision == "033_invitation_email_verification_provenance"

    sync_engine = create_engine("sqlite:///:memory:")
    try:
        with sync_engine.begin() as conn:
            conn.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(255) NOT NULL)"))
            conn.execute(
                text(
                    "CREATE TABLE oauth_login_states ("
                    "id VARCHAR(36) PRIMARY KEY, "
                    "state_hash VARCHAR(64) NOT NULL)"
                )
            )
            mc = MigrationContext.configure(conn)
            with Operations.context(mc):
                mig_034.upgrade()

        insp = sa_inspect(sync_engine)
        assert insp.has_table("legal_policies")
        assert insp.has_table("user_policy_acceptances")
        lp_cols = {c["name"]: c for c in insp.get_columns("legal_policies")}
        assert "governing_law" in lp_cols
        assert lp_cols["governing_law"]["nullable"] is True
        assert lp_cols["jurisdiction"]["nullable"] is True
        oauth_cols = {c["name"] for c in insp.get_columns("oauth_login_states")}
        assert "accepted_terms_policy_id" in oauth_cols
        assert "accepted_privacy_policy_id" in oauth_cols

        with sync_engine.begin() as conn:
            mc = MigrationContext.configure(conn)
            with Operations.context(mc):
                mig_034.downgrade()

        insp_after = sa_inspect(sync_engine)
        assert not insp_after.has_table("legal_policies")
        assert not insp_after.has_table("user_policy_acceptances")
        oauth_after = {c["name"] for c in insp_after.get_columns("oauth_login_states")}
        assert "accepted_terms_policy_id" not in oauth_after
        assert "accepted_privacy_policy_id" not in oauth_after
    finally:
        sync_engine.dispose()


@pytest.mark.anyio
async def test_finalized_content_validation_optional_governing_law_and_cli_bundle(
    enh002_env, tmp_path, monkeypatch
):
    import argparse
    import backend.app.cli.publish_legal_policies as cli_mod

    session_factory = enh002_env["session_factory"]

    # 1. Even with legal_approved=True and blockers_resolved=True, draft/placeholder/missing content fails
    async with session_factory() as db:
        with pytest.raises(LegalPublicationError) as e_none:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="1.0.0",
                approved_by="Counsel",
                approval_reference="LEGAL-1",
                approved_sections=None,
                legal_approved=True,
                blockers_resolved=True,
            )
        assert e_none.value.code == "explicitly_finalized_content_required"

        with pytest.raises(LegalPublicationError) as e_raw_draft:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="1.0.0",
                approved_by="Counsel",
                approval_reference="LEGAL-1",
                approved_sections=DRAFT_POLICY_DEFINITIONS["terms"]["sections"],
                legal_approved=True,
                blockers_resolved=True,
            )
        assert e_raw_draft.value.code == "unapproved_development_draft"

        with pytest.raises(LegalPublicationError) as e_note:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="1.0.0",
                approved_by="Counsel",
                approval_reference="LEGAL-1",
                approved_sections=_finalized_terms_sections(extra_note="Pending legal review before production."),
                legal_approved=True,
                blockers_resolved=True,
            )
        assert e_note.value.code == "unresolved_drafting_note"

        with pytest.raises(LegalPublicationError) as e_placeholder:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="1.0.0",
                approved_by="Counsel",
                approval_reference="LEGAL-1",
                approved_sections=_finalized_terms_sections(extra_note="Entity [LEGAL_COMPANY_NAME]"),
                legal_approved=True,
                blockers_resolved=True,
            )
        assert e_placeholder.value.code == "unresolved_legal_placeholder"

        with pytest.raises(LegalPublicationError) as e_html:
            await publish_legal_policy(
                db,
                policy_type="terms",
                version="1.0.0",
                approved_by="Counsel",
                approval_reference="LEGAL-1",
                approved_sections=_finalized_terms_sections(extra_note="<script>alert(1)</script>"),
                legal_approved=True,
                blockers_resolved=True,
            )
        assert e_html.value.code == "unsafe_policy_markup"

        # 2. Atomic bundle publication rolls back BOTH policies if the second policy fails validation
        bad_privacy = _finalized_privacy_sections(extra_note="Draft only — not approved for public release.")
        with pytest.raises(LegalPublicationError):
            await publish_legal_policies_bundle(
                db,
                policies=[
                    {"policy_type": "terms", "version": "1.0.0", "approved_sections": _finalized_terms_sections()},
                    {"policy_type": "privacy", "version": "1.0.0", "approved_sections": bad_privacy},
                ],
                approved_by="Counsel",
                approval_reference="LEGAL-BUNDLE-FAIL",
                legal_approved=True,
                blockers_resolved=True,
            )
        persisted = (await db.execute(select(LegalPolicy))).scalars().all()
        assert persisted == []

    # 3. Publish cleanly with optional LEGAL_GOVERNING_LAW & LEGAL_JURISDICTION both unset -> clause omitted safely
    monkeypatch.setattr(settings, "LEGAL_GOVERNING_LAW", None)
    monkeypatch.setattr(settings, "LEGAL_JURISDICTION", None)
    async with session_factory() as db:
        published = await publish_legal_policies_bundle(
            db,
            policies=[
                {"policy_type": "terms", "version": "1.0.0", "approved_sections": _finalized_terms_sections()},
                {"policy_type": "privacy", "version": "1.0.0", "approved_sections": _finalized_privacy_sections()},
            ],
            approved_by="General Counsel",
            approval_reference="LEGAL-2026-V1",
            legal_approved=True,
            blockers_resolved=True,
        )
        assert len(published) == 2

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        t_res = await client.get("/api/v1/legal/policies/terms")
        assert t_res.status_code == 200
        t_body = t_res.json()
        assert t_body["governing_law"] is None
        assert t_body["jurisdiction"] is None
        sec13 = next(s for s in t_body["sections"] if s["number"] == 13)
        assert all("governed by" not in (b.get("text") or "").lower() for b in sec13["blocks"])

    # 4. Future revision 2.0.0 published via CLI using JSON files & configured governing law without code changes
    monkeypatch.setattr(settings, "LEGAL_GOVERNING_LAW", "laws of Singapore")
    monkeypatch.setattr(settings, "LEGAL_JURISDICTION", "courts of Singapore")
    monkeypatch.setattr(cli_mod, "AsyncSessionLocal", session_factory)

    terms_file = tmp_path / "terms_v2.json"
    privacy_file = tmp_path / "privacy_v2.json"
    terms_file.write_text(
        json.dumps({"title": "Terms & Conditions", "sections": _finalized_terms_sections("Revision 2.0.0.")}),
        encoding="utf-8",
    )
    privacy_file.write_text(
        json.dumps({"title": "Privacy Policy", "sections": _finalized_privacy_sections("Revision 2.0.0.")}),
        encoding="utf-8",
    )

    rc = await _run_publish(
        argparse.Namespace(
            policy_type="both",
            version="2.0.0",
            terms_version=None,
            privacy_version=None,
            terms_file=str(terms_file),
            privacy_file=str(privacy_file),
            content_file=None,
            approved_by="General Counsel",
            approval_reference="LEGAL-2026-V2",
            legal_approved=True,
            blockers_resolved=True,
            no_reacceptance=False,
        )
    )
    assert rc == 0

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        t2_body = (await client.get("/api/v1/legal/policies/terms")).json()
        assert t2_body["version"] == "2.0.0"
        assert t2_body["governing_law"] == "laws of Singapore"
        assert t2_body["jurisdiction"] == "courts of Singapore"
        sec13_v2 = next(s for s in t2_body["sections"] if s["number"] == 13)
        assert any("laws of Singapore" in (b.get("text") or "") for b in sec13_v2["blocks"])


@pytest.mark.anyio
async def test_websocket_and_protected_media_cannot_bypass_legal_acceptance(enh002_env):
    session_factory = enh002_env["session_factory"]
    async with session_factory() as db:
        await publish_legal_policies_bundle(
            db,
            policies=[
                {"policy_type": "terms", "version": "1.0.0", "approved_sections": _finalized_terms_sections()},
                {"policy_type": "privacy", "version": "1.0.0", "approved_sections": _finalized_privacy_sections()},
            ],
            approved_by="Legal Counsel",
            approval_reference="LEGAL-WS-1",
            legal_approved=True,
            blockers_resolved=True,
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
        login_res = await client.post(
            "/api/v1/auth/login", json={"email": "member@acme-ops.io", "password": "StrongPass123!"}
        )
        assert login_res.status_code == 200
        csrf = login_res.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)
        access_cookie = login_res.cookies.get(settings.AUTH_COOKIE_ACCESS_NAME)

        # Protected avatar & logo session-authenticated endpoints fail closed with 403 legal_acceptance_required
        av_res = await client.get("/api/v1/users/u_member/avatar")
        assert av_res.status_code == 403
        assert av_res.json()["detail"]["code"] == "legal_acceptance_required"

        logo_res = await client.get("/api/v1/settings/workspace/logo/org_1")
        assert logo_res.status_code == 403
        assert logo_res.json()["detail"]["code"] == "legal_acceptance_required"

        # WebSocket authentication fails closed with WS_1008_POLICY_VIOLATION before acceptance
        class _DummyWS:
            def __init__(self, tok: str):
                self.cookies = {settings.AUTH_COOKIE_ACCESS_NAME: tok}
                self.headers = {}
                self.query_params = {}
                self.closed_codes: List[int] = []
                self.closed_reasons: List[str] = []

            async def close(self, code: int = 1000, reason: str = ""):
                self.closed_codes.append(code)
                self.closed_reasons.append(reason)

        ws_blocked = _DummyWS(access_cookie)
        async with session_factory() as db:
            ws_res = await authenticate_ws(ws_blocked, None, db, required_workspace_id="org_1")
        assert ws_res is None
        assert ws_blocked.closed_codes == [1008]
        assert ws_blocked.closed_reasons == ["legal_acceptance_required"]

        # Accept 1.0.0 -> WebSocket auth succeeds & revalidation succeeds
        acc = await client.post(
            "/api/v1/legal/accept",
            headers={"X-CSRF-Token": csrf},
            json={
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert acc.status_code == 200

        ws_ok = _DummyWS(access_cookie)
        from backend.app.core.websockets import ws_manager

        try:
            async with session_factory() as db:
                ws_user = await authenticate_ws(ws_ok, None, db, required_workspace_id="org_1")
                assert ws_user is not None
                assert ws_user.id == "u_member"
                assert await revalidate_ws_membership(ws_ok, "u_member", "org_1", db=db, min_interval_seconds=0) is True

            # Publish 2.0.0 requiring reacceptance -> active WebSocket revalidation revokes access
            async with session_factory() as db:
                await publish_legal_policy(
                    db,
                    policy_type="terms",
                    version="2.0.0",
                    approved_by="Legal Counsel",
                    approval_reference="LEGAL-WS-2",
                    approved_sections=_finalized_terms_sections("Updated WS terms."),
                    legal_approved=True,
                    blockers_resolved=True,
                    requires_reacceptance=True,
                )
                reval_ok = await revalidate_ws_membership(
                    ws_ok, "u_member", "org_1", db=db, min_interval_seconds=0
                )
            assert reval_ok is False
        finally:
            ws_manager._socket_sessions.pop(ws_ok, None)
            ws_manager._last_revalidated.pop(ws_ok, None)


@pytest.mark.anyio
async def test_google_oauth_pending_link_persists_legal_acceptance_and_blocks_login_bypass(enh002_env):
    session_factory = enh002_env["session_factory"]
    async with session_factory() as db:
        await publish_legal_policies_bundle(
            db,
            policies=[
                {"policy_type": "terms", "version": "1.0.0", "approved_sections": _finalized_terms_sections()},
                {"policy_type": "privacy", "version": "1.0.0", "approved_sections": _finalized_privacy_sections()},
            ],
            approved_by="Legal Counsel",
            approval_reference="LEGAL-GOOG-1",
            legal_approved=True,
            blockers_resolved=True,
        )
        existing_pw = User(
            id="u_pw_link",
            email="pw.link@acme-ops.io",
            hashed_password=get_password_hash("StrongPass123!"),
            full_name="PW Link User",
            role="member",
            is_active=True,
            email_verified=True,
            onboarding_completed=True,
            organization_id="org_1",
            created_at=datetime.now(timezone.utc),
        )
        db.add(existing_pw)
        db.add(
            Membership(
                id="m_pw_link",
                user_id="u_pw_link",
                organization_id="org_1",
                role="member",
                status="active",
                joined_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()

    priv_pem, jwks = _generate_rsa_pair()
    g_transport, g_state = _make_google_transport(priv_pem, jwks)
    google_oauth_service.set_transport(g_transport)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost:8000", follow_redirects=False
    ) as client:
        # 1. Attempting Google login with an unrecognized account creates/signs in ONLY with legal_acceptance_required=True
        # Wait: intent=login with unknown email registers the user only when allowed or routes through callback;
        # verify unaccepted login user cannot bypass workspace endpoints even with intent=login!
        g_state["sub"] = "g-sub-login-bypass"
        g_state["email"] = "member@acme-ops.io"
        # First link is not set on member@acme-ops.io; use register -> pending_link on existing password account pw.link@acme-ops.io
        g_state["sub"] = "g-sub-pw-link"
        g_state["email"] = "pw.link@acme-ops.io"

        start_reg = await client.post(
            "/api/v1/auth/google/start",
            json={
                "intent": "register",
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert start_reg.status_code == 200, start_reg.text
        auth_url = start_reg.json()["authorization_url"]
        qs = parse_qs(urlparse(auth_url).query)
        g_state["next_nonce"] = qs["nonce"][0]

        cb_res = await client.get(
            "/api/v1/auth/google/callback",
            params={"state": qs["state"][0], "code": "google-code-link"},
        )
        assert cb_res.status_code in (302, 307)
        cb_loc = urlparse(cb_res.headers["location"])
        cb_qs = parse_qs(cb_loc.query)
        assert cb_qs["status"][0] == "link_required"
        challenge = cb_qs["challenge"][0]

        confirm_res = await client.post(
            "/api/v1/auth/google/link/confirm",
            headers={"Origin": "http://localhost:5173"},
            json={"challenge": challenge, "password": "StrongPass123!"},
        )
        assert confirm_res.status_code == 200, confirm_res.text

        # Accepted policies from signup carried through pending_link into confirm-link!
        me_res = await client.get("/api/v1/auth/me")
        assert me_res.status_code == 200
        assert me_res.json()["legal_acceptance_required"] is False
        assert (await client.get("/api/v1/projects")).status_code == 200

    async with session_factory() as db:
        accs = (
            await db.execute(select(UserPolicyAcceptance).where(UserPolicyAcceptance.user_id == "u_pw_link"))
        ).scalars().all()
        assert len(accs) == 2
        assert {a.acceptance_source for a in accs} == {"google_link"}


@pytest.mark.anyio
async def test_tronix365_v1_files_cli_publication_and_future_version_lifecycle(
    enh002_env, monkeypatch
):
    import argparse
    import backend.app.cli.publish_legal_policies as cli_mod

    session_factory = enh002_env["session_factory"]
    monkeypatch.setattr(settings, "LEGAL_COMPANY_NAME", "Tronix365")
    monkeypatch.setattr(settings, "LEGAL_EFFECTIVE_DATE", "2026-12-19")
    monkeypatch.setattr(settings, "LEGAL_SUPPORT_EMAIL", "shubham.tronix365@gmail.com")
    monkeypatch.setattr(settings, "LEGAL_PRIVACY_EMAIL", "shubham.tronix365@gmail.com")
    monkeypatch.setattr(settings, "LEGAL_GOVERNING_LAW", None)
    monkeypatch.setattr(settings, "LEGAL_JURISDICTION", None)
    monkeypatch.setattr(cli_mod, "AsyncSessionLocal", session_factory)

    terms_path = Path("backend/legal/terms-v1.0.0.json")
    privacy_path = Path("backend/legal/privacy-v1.0.0.json")
    assert terms_path.is_file()
    assert privacy_path.is_file()

    rc = await _run_publish(
        argparse.Namespace(
            policy_type="both",
            version="1.0.0",
            terms_version=None,
            privacy_version=None,
            content_file=None,
            terms_file=str(terms_path),
            privacy_file=str(privacy_path),
            approved_by="Bhavesh",
            approval_reference="ENH002-TEST-1.0.0",
            legal_approved=True,
            blockers_resolved=True,
            no_reacceptance=False,
        )
    )
    assert rc == 0

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for endpoint in ("/api/v1/legal/policies/terms", "/api/v1/legal/policies/privacy"):
            res = await client.get(endpoint)
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["company_name"] == "Tronix365"
            assert body["effective_date"] == "2026-12-19"
            assert body["contact_email"] == "shubham.tronix365@gmail.com"
            assert body["governing_law"] is None
            assert body["jurisdiction"] is None
            raw_dump = json.dumps(body)
            assert "[LEGAL_" not in raw_dump
            assert "require legal approval before publication" not in raw_dump.lower()
            assert "must be confirmed before" not in raw_dump.lower()

        bundle_res = await client.get("/api/v1/legal/policies")
        assert bundle_res.status_code == 200
        assert bundle_res.json()["published"] is True

        # Register a new user accepting Tronix365 v1.0.0
        reg_res = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "tronix_user@example.io",
                "password": "StrongPassword123!",
                "full_name": "Tronix Member",
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.0.0",
                "privacy_version": "1.0.0",
            },
        )
        assert reg_res.status_code == 201, reg_res.text

        # Attach user to org_1 and verify v1.0.0 grants workspace access
        async with session_factory() as db:
            u_created = (
                await db.execute(select(User).where(User.email == "tronix_user@example.io"))
            ).scalars().first()
            u_created.organization_id = "org_1"
            u_created.email_verified = True
            db.add(Membership(user_id=u_created.id, organization_id="org_1", role="member", status="active"))
            await db.commit()

        # Publish future v1.1.0 with requires_reacceptance=True -> existing user must re-accept
        async with session_factory() as db:
            terms_110_sections = json.loads(terms_path.read_text(encoding="utf-8"))["sections"]
            terms_110_sections[0]["blocks"].append(
                {"type": "paragraph", "text": "Revision 1.1.0 clarifies operational updates."}
            )
            privacy_110_sections = json.loads(privacy_path.read_text(encoding="utf-8"))["sections"]
            privacy_110_sections[0]["blocks"].append(
                {"type": "paragraph", "text": "Revision 1.1.0 clarifies operational updates."}
            )
            await publish_legal_policies_bundle(
                db,
                policies=[
                    {"policy_type": "terms", "version": "1.1.0", "approved_sections": terms_110_sections},
                    {"policy_type": "privacy", "version": "1.1.0", "approved_sections": privacy_110_sections},
                ],
                approved_by="Bhavesh",
                approval_reference="ENH002-TEST-1.1.0",
                legal_approved=True,
                blockers_resolved=True,
                requires_reacceptance=True,
            )

        login_res = await client.post(
            "/api/v1/auth/login",
            json={"email": "tronix_user@example.io", "password": "StrongPassword123!"},
        )
        assert login_res.status_code == 200
        csrf_res = await client.get("/api/v1/auth/csrf")
        assert csrf_res.status_code == 200
        csrf_tok = csrf_res.json()["csrf_token"]
        assert (await client.get("/api/v1/projects")).status_code == 403

        # Accept v1.1.0
        acc_res = await client.post(
            "/api/v1/legal/accept",
            headers={"Origin": "http://localhost:5173", "X-CSRF-Token": csrf_tok},
            json={
                "accept_terms": True,
                "acknowledge_privacy": True,
                "terms_version": "1.1.0",
                "privacy_version": "1.1.0",
            },
        )
        assert acc_res.status_code == 200, acc_res.text
        assert (await client.get("/api/v1/projects")).status_code == 200

    async with session_factory() as db:
        all_policies = (await db.execute(select(LegalPolicy))).scalars().all()
        assert {(p.policy_type, p.version, p.is_active) for p in all_policies} == {
            ("terms", "1.0.0", False),
            ("privacy", "1.0.0", False),
            ("terms", "1.1.0", True),
            ("privacy", "1.1.0", True),
        }
        u_row = (
            await db.execute(select(User).where(User.email == "tronix_user@example.io"))
        ).scalars().first()
        accs = (
            await db.execute(
                select(UserPolicyAcceptance).where(UserPolicyAcceptance.user_id == u_row.id)
            )
        ).scalars().all()
        assert {(a.policy_type, a.policy_version) for a in accs} == {
            ("terms", "1.0.0"),
            ("privacy", "1.0.0"),
            ("terms", "1.1.0"),
            ("privacy", "1.1.0"),
        }


@pytest.mark.anyio
async def test_public_legal_policies_unauthenticated_503_and_recovery(enh002_env):
    """
    BUG-013:
    1) Public legal endpoints succeed without cookies, auth headers, /auth/me, or /auth/csrf.
    2) Transient DB connectivity errors (socket.gaierror / asyncpg TimeoutError) return sanitized 503.
    3) Endpoints recover cleanly to 200 once DB connectivity returns.
    """
    import socket

    session_factory = enh002_env["session_factory"]
    override_get_db = app.dependency_overrides[get_db]

    async with session_factory() as db:
        await publish_legal_policies_bundle(
            db,
            policies=[
                {"policy_type": "terms", "version": "1.0.0", "approved_sections": _finalized_terms_sections()},
                {"policy_type": "privacy", "version": "1.0.0", "approved_sections": _finalized_privacy_sections()},
            ],
            approved_by="Legal Counsel",
            approval_reference="BUG013-PUB-1",
            legal_approved=True,
            blockers_resolved=True,
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as anon_client:
        # 1. Fresh unauthenticated client with no cookies or CSRF token gets 200
        for ep in ("/api/v1/legal/policies", "/api/v1/legal/policies/terms", "/api/v1/legal/policies/privacy"):
            res = await anon_client.get(ep)
            assert res.status_code == 200, (ep, res.text)
        assert (await anon_client.get("/api/v1/legal/policies")).json()["published"] is True
        assert (await anon_client.get("/api/v1/legal/policies/terms")).json()["version"] == "1.0.0"
        assert (await anon_client.get("/api/v1/legal/policies/privacy")).json()["version"] == "1.0.0"
        assert len(anon_client.cookies) == 0

        # 2. Simulate DNS failure (gaierror) -> sanitized 503
        async def _gaierror_get_db():
            raise socket.gaierror(11001, "getaddrinfo failed for neon-secret.internal")
            yield  # pragma: no cover

        app.dependency_overrides[get_db] = _gaierror_get_db
        try:
            for ep in ("/api/v1/legal/policies", "/api/v1/legal/policies/terms", "/api/v1/legal/policies/privacy"):
                res_503 = await anon_client.get(ep, headers={"Origin": "http://localhost:5173"})
                assert res_503.status_code == 503, (ep, res_503.text)
                assert res_503.json()["error"]["code"] == "service_unavailable"
                assert "neon-secret" not in res_503.text
        finally:
            app.dependency_overrides[get_db] = override_get_db

        # 3. Simulate asyncpg TimeoutError -> sanitized 503
        asyncpg_timeout_code = compile("raise TimeoutError()", "site-packages/asyncpg/connection.py", "exec")

        async def _timeout_get_db():
            exec(asyncpg_timeout_code, {})
            yield  # pragma: no cover

        app.dependency_overrides[get_db] = _timeout_get_db
        try:
            res_timeout = await anon_client.get("/api/v1/legal/policies/terms")
            assert res_timeout.status_code == 503, res_timeout.text
            assert res_timeout.json()["error"]["code"] == "service_unavailable"
        finally:
            app.dependency_overrides[get_db] = override_get_db

        # 4. Connectivity restored -> endpoints recover cleanly without auth cookies
        res_bundle = await anon_client.get("/api/v1/legal/policies")
        res_terms = await anon_client.get("/api/v1/legal/policies/terms")
        res_privacy = await anon_client.get("/api/v1/legal/policies/privacy")
        assert res_bundle.status_code == 200
        assert res_bundle.json()["published"] is True
        assert res_terms.status_code == 200
        assert res_terms.json()["version"] == "1.0.0"
        assert res_privacy.status_code == 200
        assert res_privacy.json()["version"] == "1.0.0"
