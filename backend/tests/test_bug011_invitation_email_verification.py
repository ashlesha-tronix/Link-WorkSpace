"""
BUG-011 — Email verification after secure email invitation acceptance tests.

Runs completely isolated against in-memory SQLite and mocked Brevo HTTP transport.
Never touches Neon PostgreSQL, never sends real emails, and never mutates .env.
"""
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
import httpx
import pytest
from sqlalchemy import create_engine, inspect as sa_inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.app.core.config import settings
from backend.app.core.security import get_password_hash, hash_token_sha256
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import (
    AuditLog,
    Membership,
    Organization,
    OrganizationJoinCode,
    SupportRequest,
    User,
    UserInvitation,
)
from backend.app.services.email_service import email_service


def _make_brevo_transport(recorder: List[Dict[str, Any]], responses: List[httpx.Response]):
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        recorder.append(
            {
                "url": str(request.url),
                "payload": body,
            }
        )
        if responses:
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return httpx.Response(201, json={"messageId": f"<msg_{len(recorder)}@brevo.test>"})

    return httpx.MockTransport(handler)


@pytest.fixture
async def bug011_env(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "testing")
    monkeypatch.setattr(settings, "REQUIRE_EMAIL_VERIFICATION", True)
    monkeypatch.setattr(settings, "MANUAL_INVITATION_LINKS_ENABLED", False)
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-secret-key-1234567890")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "noreply@liveworkspace.io")
    monkeypatch.setattr(settings, "BREVO_SENDER_NAME", "Live Workspace")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.liveworkspace.io")
    monkeypatch.setattr(settings, "BREVO_MAX_RETRIES", 1)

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
        org = Organization(
            id="org_main",
            name="Acme Workspace",
            slug="acme-workspace",
            support_email="org.support@acme.io",
            created_at=now,
        )
        db.add(org)

        admin = User(
            id="u_admin",
            email="admin@acme.io",
            hashed_password=pw_hash,
            full_name="Acme Admin",
            role="admin",
            is_active=True,
            email_verified=True,
            onboarding_completed=True,
            organization_id="org_main",
            created_at=now,
        )
        existing_unverified = User(
            id="u_existing_unver",
            email="existing.unverified@acme.io",
            hashed_password=pw_hash,
            full_name="Existing Unverified",
            role="member",
            is_active=True,
            email_verified=False,
            verification_token_hash="stale-hash-before-invite",
            verification_token_expires_at=now + timedelta(hours=12),
            onboarding_completed=False,
            organization_id=None,
            created_at=now,
        )
        join_code_user = User(
            id="u_join_user",
            email="joincode.user@acme.io",
            hashed_password=pw_hash,
            full_name="Join Code User",
            role="member",
            is_active=True,
            email_verified=False,
            onboarding_completed=False,
            organization_id=None,
            created_at=now,
        )
        other_user = User(
            id="u_other",
            email="other.person@acme.io",
            hashed_password=pw_hash,
            full_name="Other User",
            role="member",
            is_active=True,
            email_verified=False,
            onboarding_completed=False,
            organization_id=None,
            created_at=now,
        )
        db.add_all([admin, existing_unverified, join_code_user, other_user])
        db.add(
            Membership(
                id="mem_admin",
                user_id="u_admin",
                organization_id="org_main",
                role="admin",
                status="active",
                joined_at=now,
            )
        )
        await db.commit()

    yield {"session_factory": session_factory, "monkeypatch": monkeypatch}

    email_service.set_transport(None)
    app.dependency_overrides.clear()
    await engine.dispose()


def _extract_invite_token(recorder_entry: Dict[str, Any]) -> str:
    invite_url = recorder_entry["payload"]["textContent"].split("Accept Invitation: ")[1].splitlines()[0]
    return parse_qs(urlparse(invite_url).query)["token"][0]


@pytest.mark.anyio
async def test_new_registration_email_invitation_verifies_email_and_enables_support_confirmation(bug011_env):
    session_factory = bug011_env["session_factory"]
    recorder: List[Dict[str, Any]] = []
    email_service.set_transport(_make_brevo_transport(recorder, []))

    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as admin_client,
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as invitee_client,
    ):
        admin_login = await admin_client.post(
            "/api/v1/auth/login", json={"email": "admin@acme.io", "password": "StrongPass123!"}
        )
        admin_csrf = admin_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)

        # Admin invites new external hire strictly via Brevo email (manual links disabled)
        inv_res = await admin_client.post(
            "/api/v1/users/invite",
            headers={"X-CSRF-Token": admin_csrf},
            json={"email": "New.Hire+team@acme.io", "role": "member"},
        )
        assert inv_res.status_code == 200, inv_res.text
        assert inv_res.json()["email_accepted"] is True
        assert "manual_invite_token" not in inv_res.json()
        inv_id = inv_res.json()["invitation_id"]
        invite_tok = _extract_invite_token(recorder[0])

        async with session_factory() as db:
            db_inv = (await db.execute(select(UserInvitation).where(UserInvitation.id == inv_id))).scalar_one()
            assert db_inv.verifies_email_on_accept is True
            assert db_inv.delivery_channel == "email"

        # New hire registers and signs in without clicking registration verification email
        reg_res = await invitee_client.post(
            "/api/v1/auth/register",
            json={
                "email": "new.hire+team@acme.io",
                "password": "StrongPass123!",
                "full_name": "New Hire",
            },
        )
        assert reg_res.status_code == 201
        assert reg_res.json()["email_verified"] is False

        login_res = await invitee_client.post(
            "/api/v1/auth/login",
            json={"email": "new.hire+team@acme.io", "password": "StrongPass123!"},
        )
        assert login_res.status_code == 200
        assert login_res.json()["user"]["email_verified"] is False
        inv_csrf = login_res.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)

        # Accepting valid single-use email invitation verifies email atomically
        acc_res = await invitee_client.post(
            "/api/v1/users/invitations/accept",
            headers={"X-CSRF-Token": inv_csrf},
            json={"token": invite_tok},
        )
        assert acc_res.status_code == 200, acc_res.text
        acc_body = acc_res.json()
        assert acc_body["email_verified"] is True
        assert acc_body["email_verified_by_invitation"] is True
        assert acc_body["organization_id"] == "org_main"

        # Immediate /auth/me refresh returns email_verified=True and active org membership
        me_res = await invitee_client.get("/api/v1/auth/me")
        assert me_res.status_code == 200
        assert me_res.json()["email_verified"] is True
        assert me_res.json()["organization_id"] == "org_main"

        # Single-use token replay fails cleanly
        replay_res = await invitee_client.post(
            "/api/v1/users/invitations/accept",
            headers={"X-CSRF-Token": inv_csrf},
            json={"token": invite_tok},
        )
        assert replay_res.status_code == 400

        # Help & Support still checks user.email_verified and now dispatches requester confirmation
        recorder.clear()
        sup_res = await invitee_client.post(
            "/api/v1/support/requests",
            headers={"X-CSRF-Token": inv_csrf},
            json={
                "support_type": "organization",
                "category": "role_change",
                "subject": "Verified requester support",
                "message": "Now my email is verified through invitation acceptance.",
            },
        )
        assert sup_res.status_code == 201, sup_res.text
        sup_body = sup_res.json()
        assert sup_body["requester_delivery_state"] == "provider_accepted"
        assert len(recorder) == 2  # recipient + requester confirmation

        async with session_factory() as db:
            u = (await db.execute(select(User).where(User.email == "new.hire+team@acme.io"))).scalar_one()
            assert u.email_verified is True
            assert u.verification_token_hash is None
            aud = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.actor_id == u.id,
                        AuditLog.action == "invitation_accepted",
                    )
                )
            ).scalar_one()
            assert "email verified via email invitation" in (aud.details or "")


@pytest.mark.anyio
async def test_existing_unverified_account_and_resend_recovery_verify_email(bug011_env):
    session_factory = bug011_env["session_factory"]
    recorder: List[Dict[str, Any]] = []
    # Initial invite delivery fails with 503; resend succeeds
    email_service.set_transport(
        _make_brevo_transport(
            recorder,
            [httpx.Response(503, json={"message": "Down"}), httpx.Response(503, json={"message": "Down"})],
        )
    )

    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as admin_client,
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as existing_client,
    ):
        admin_login = await admin_client.post(
            "/api/v1/auth/login", json={"email": "admin@acme.io", "password": "StrongPass123!"}
        )
        admin_csrf = admin_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)

        inv_fail = await admin_client.post(
            "/api/v1/users/invite",
            headers={"X-CSRF-Token": admin_csrf},
            json={"email": "existing.unverified@acme.io", "role": "lead"},
        )
        assert inv_fail.status_code == 200
        assert inv_fail.json()["email_accepted"] is False
        inv_id = inv_fail.json()["invitation_id"]

        async with session_factory() as db:
            db_inv = (await db.execute(select(UserInvitation).where(UserInvitation.id == inv_id))).scalar_one()
            assert db_inv.verifies_email_on_accept is False
            assert db_inv.delivery_channel == "delivery_failed"

        # Resend via Brevo recovers exclusive email provenance
        recorder.clear()
        email_service.set_transport(_make_brevo_transport(recorder, []))
        resend_res = await admin_client.post(
            f"/api/v1/users/invitations/{inv_id}/resend",
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert resend_res.status_code == 200
        assert resend_res.json()["email_accepted"] is True
        invite_tok = _extract_invite_token(recorder[0])

        # Existing unverified user logs in & accepts -> email_verified flips True, stale verification hash cleared
        u_login = await existing_client.post(
            "/api/v1/auth/login",
            json={"email": "existing.unverified@acme.io", "password": "StrongPass123!"},
        )
        u_csrf = u_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)
        acc = await existing_client.post(
            "/api/v1/users/invitations/accept",
            headers={"X-CSRF-Token": u_csrf},
            json={"token": invite_tok},
        )
        assert acc.status_code == 200
        assert acc.json()["email_verified"] is True
        assert acc.json()["email_verified_by_invitation"] is True

        async with session_factory() as db:
            u = (await db.execute(select(User).where(User.id == "u_existing_unver"))).scalar_one()
            assert u.email_verified is True
            assert u.verification_token_hash is None
            assert u.verification_token_expires_at is None


@pytest.mark.anyio
async def test_manual_links_mismatched_expired_revoked_and_join_codes_never_verify_email(bug011_env):
    session_factory = bug011_env["session_factory"]
    monkeypatch = bug011_env["monkeypatch"]
    recorder: List[Dict[str, Any]] = []
    email_service.set_transport(_make_brevo_transport(recorder, []))

    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as admin_client,
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as existing_client,
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as other_client,
        httpx.AsyncClient(transport=transport, base_url="http://testserver") as join_client,
    ):
        admin_login = await admin_client.post(
            "/api/v1/auth/login", json={"email": "admin@acme.io", "password": "StrongPass123!"}
        )
        admin_csrf = admin_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)

        # 1. Manual link exposure enabled -> even if Brevo also runs, link was returned in-band to inviter -> MUST NOT verify
        monkeypatch.setattr(settings, "MANUAL_INVITATION_LINKS_ENABLED", True)
        manual_inv = await admin_client.post(
            "/api/v1/users/invite",
            headers={"X-CSRF-Token": admin_csrf},
            json={"email": "existing.unverified@acme.io", "role": "member"},
        )
        assert manual_inv.status_code == 200
        manual_tok = manual_inv.json()["manual_invite_token"]

        # Wrong user (email mismatch) -> 403 and remains unverified
        other_login = await other_client.post(
            "/api/v1/auth/login", json={"email": "other.person@acme.io", "password": "StrongPass123!"}
        )
        other_csrf = other_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)
        mismatch_res = await other_client.post(
            "/api/v1/users/invitations/accept",
            headers={"X-CSRF-Token": other_csrf},
            json={"token": manual_tok},
        )
        assert mismatch_res.status_code == 403

        # Matching user accepts manual link -> membership active, email_verified stays False
        ex_login = await existing_client.post(
            "/api/v1/auth/login", json={"email": "existing.unverified@acme.io", "password": "StrongPass123!"}
        )
        ex_csrf = ex_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)
        acc_manual = await existing_client.post(
            "/api/v1/users/invitations/accept",
            headers={"X-CSRF-Token": ex_csrf},
            json={"token": manual_tok},
        )
        assert acc_manual.status_code == 200
        assert acc_manual.json()["email_verified"] is False
        assert acc_manual.json()["email_verified_by_invitation"] is False

        # Help & Support still skips unverified requester confirmation
        sup_unver = await existing_client.post(
            "/api/v1/support/requests",
            headers={"X-CSRF-Token": ex_csrf},
            json={
                "support_type": "organization",
                "category": "role_change",
                "subject": "Unverified requester check",
                "message": "Manual link acceptance must keep support confirmation skipped.",
            },
        )
        assert sup_unver.status_code == 201
        assert sup_unver.json()["requester_delivery_state"] == "skipped_unverified"

        # 2. Expired and revoked email invitations fail without verifying email
        monkeypatch.setattr(settings, "MANUAL_INVITATION_LINKS_ENABLED", False)
        recorder.clear()
        exp_inv_res = await admin_client.post(
            "/api/v1/users/invite",
            headers={"X-CSRF-Token": admin_csrf},
            json={"email": "other.person@acme.io", "role": "member"},
        )
        assert exp_inv_res.status_code == 200
        exp_inv_id = exp_inv_res.json()["invitation_id"]
        exp_tok = _extract_invite_token(recorder[0])

        async with session_factory() as db:
            exp_inv = (await db.execute(select(UserInvitation).where(UserInvitation.id == exp_inv_id))).scalar_one()
            exp_inv.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            await db.commit()

        assert (
            await other_client.post(
                "/api/v1/users/invitations/accept",
                headers={"X-CSRF-Token": other_csrf},
                json={"token": exp_tok},
            )
        ).status_code == 400

        # New email invite revoked before acceptance -> 400 and unverified
        recorder.clear()
        rev_inv_res = await admin_client.post(
            "/api/v1/users/invite",
            headers={"X-CSRF-Token": admin_csrf},
            json={"email": "other.person@acme.io", "role": "member"},
        )
        assert rev_inv_res.status_code == 200
        rev_inv_id = rev_inv_res.json()["invitation_id"]
        rev_tok = _extract_invite_token(recorder[0])
        await admin_client.post(
            f"/api/v1/users/invitations/{rev_inv_id}/revoke",
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert (
            await other_client.post(
                "/api/v1/users/invitations/accept",
                headers={"X-CSRF-Token": other_csrf},
                json={"token": rev_tok},
            )
        ).status_code == 400

        # 3. Join-code join request + admin approval MUST NOT verify email
        jc_gen = await admin_client.post(
            "/api/v1/organizations/org_main/join-code",
            headers={"X-CSRF-Token": admin_csrf},
            json={"expires_in_days": 7},
        )
        assert jc_gen.status_code == 200, jc_gen.text
        plain_code = jc_gen.json()["code"]

        join_login = await join_client.post(
            "/api/v1/auth/login", json={"email": "joincode.user@acme.io", "password": "StrongPass123!"}
        )
        join_csrf = join_login.cookies.get(settings.AUTH_COOKIE_CSRF_NAME)
        jr_res = await join_client.post(
            "/api/v1/organizations/join",
            headers={"X-CSRF-Token": join_csrf},
            json={"code": plain_code, "message": "Please approve"},
        )
        assert jr_res.status_code in (200, 201), jr_res.text
        jr_id = jr_res.json()["id"]

        app_res = await admin_client.post(
            f"/api/v1/organizations/org_main/join-requests/{jr_id}/approve",
            headers={"X-CSRF-Token": admin_csrf},
        )
        assert app_res.status_code == 200, app_res.text

        join_me = await join_client.get("/api/v1/auth/me")
        assert join_me.status_code == 200
        assert join_me.json()["organization_id"] == "org_main"
        assert join_me.json()["email_verified"] is False

        async with session_factory() as db:
            for uid in ("u_existing_unver", "u_other", "u_join_user"):
                u = (await db.execute(select(User).where(User.id == uid))).scalar_one()
                assert u.email_verified is False


def test_alembic_033_upgrade_and_downgrade_isolated_sqlite():
    repo_root = Path(__file__).resolve().parents[2]
    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(repo_root / "backend" / "migrations"))

    script = ScriptDirectory.from_config(alembic_cfg)
    assert len(script.get_heads()) == 1
    assert script.get_revision("033_invitation_email_verification_provenance") is not None

    spec = importlib.util.spec_from_file_location(
        "mig_033",
        str(repo_root / "backend" / "migrations" / "versions" / "033_invitation_email_verification_provenance.py"),
    )
    mig_033 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig_033)
    assert mig_033.revision == "033_invitation_email_verification_provenance"
    assert mig_033.down_revision == "032_support_requests_and_org_support_email"

    sync_engine = create_engine("sqlite:///:memory:")
    try:
        with sync_engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE user_invitations ("
                    "id VARCHAR(36) PRIMARY KEY, "
                    "email VARCHAR(255) NOT NULL, "
                    "organization_id VARCHAR(36) NOT NULL, "
                    "status VARCHAR(50))"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO user_invitations (id, email, organization_id, status) "
                    "VALUES ('inv_legacy', 'legacy@acme.io', 'org_1', 'pending')"
                )
            )
            mc = MigrationContext.configure(conn)
            with Operations.context(mc):
                mig_033.upgrade()

        insp = sa_inspect(sync_engine)
        cols = {c["name"] for c in insp.get_columns("user_invitations")}
        assert "delivery_channel" in cols
        assert "verifies_email_on_accept" in cols

        with sync_engine.connect() as conn:
            row = conn.execute(
                text("SELECT delivery_channel, verifies_email_on_accept FROM user_invitations WHERE id = 'inv_legacy'")
            ).first()
            assert row[0] is None
            assert bool(row[1]) is False

        with sync_engine.begin() as conn:
            mc = MigrationContext.configure(conn)
            with Operations.context(mc):
                mig_033.downgrade()

        insp_after = sa_inspect(sync_engine)
        cols_after = {c["name"] for c in insp_after.get_columns("user_invitations")}
        assert "delivery_channel" not in cols_after
        assert "verifies_email_on_accept" not in cols_after
    finally:
        sync_engine.dispose()
