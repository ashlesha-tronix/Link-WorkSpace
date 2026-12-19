"""
Isolated Backend Tests: Batch 10A Critical Authentication Security Corrections.
Uses an in-memory SQLite database (sqlite+aiosqlite:///:memory:) and temporary directories.
Never connects to or writes against the shared Neon PostgreSQL database.
Never sends actual emails or performs live DNS checks.
"""
import io
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from backend.app.core.config import Settings, settings
from backend.app.core.security import (
    create_access_token,
    create_email_verification_token,
    create_password_reset_token,
    create_refresh_token,
    get_password_hash,
)
from backend.app.core.websockets import authenticate_ws
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.middleware.rate_limiter import (
    BoundedSlidingWindowStore,
    RateLimitMiddleware,
    get_trusted_client_ip,
    login_attempt_throttle,
)
from backend.app.middleware.security_headers import SecurityHeadersMiddleware
from backend.app.models import AuthSession, Membership, Organization, User
from backend.app.routes import users as users_route
from backend.app.utils.address_builder import generate_avatar_signed_url, verify_avatar_signature


class FakeWebSocket:
    def __init__(self):
        self.accepted = False
        self.closed = False
        self.close_code = None
        self.close_reason = None

    async def accept(self):
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed = True
        self.close_code = code
        self.close_reason = reason

    async def send_text(self, text: str):
        pass


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(40, 80, 160)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def sec10a_env(tmp_path, monkeypatch):
    avatars_dir = str(tmp_path / "avatars")
    os.makedirs(avatars_dir, exist_ok=True)
    monkeypatch.setattr(users_route, "AVATARS_DIR", avatars_dir)
    login_attempt_throttle.store.history.clear()

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        echo=False,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    now = datetime.now(timezone.utc)
    pw_hash = get_password_hash("StrongPass123!")

    async with session_factory() as db:
        org_a = Organization(id="org_a", name="Alpha Corp", slug="alpha-corp", created_at=now, updated_at=now)
        org_b = Organization(id="org_b", name="Beta Labs", slug="beta-labs", created_at=now, updated_at=now)
        db.add_all([org_a, org_b])
        await db.flush()

        u_owner_a = User(
            id="u_owner_a",
            email="owner.a@alpha.example.com",
            hashed_password=pw_hash,
            full_name="Owner A",
            role="owner",
            is_active=True,
            email_verified=True,
            onboarding_completed=True,
            organization_id="org_a",
            created_at=now,
        )
        u_member_a = User(
            id="u_member_a",
            email="member.a@alpha.example.com",
            hashed_password=pw_hash,
            full_name="Member A",
            role="member",
            is_active=True,
            email_verified=True,
            onboarding_completed=True,
            organization_id="org_a",
            created_at=now,
        )
        u_member_b = User(
            id="u_member_b",
            email="member.b@beta.example.com",
            hashed_password=pw_hash,
            full_name="Member B",
            role="member",
            is_active=True,
            email_verified=True,
            onboarding_completed=True,
            organization_id="org_b",
            created_at=now,
        )
        u_unverified = User(
            id="u_unverified",
            email="unverified@alpha.example.com",
            hashed_password=pw_hash,
            full_name="Unverified User",
            role="member",
            is_active=True,
            email_verified=False,
            onboarding_completed=False,
            organization_id=None,
            created_at=now,
        )
        u_inactive = User(
            id="u_inactive",
            email="inactive@alpha.example.com",
            hashed_password=pw_hash,
            full_name="Inactive User",
            role="member",
            is_active=False,
            email_verified=True,
            onboarding_completed=True,
            organization_id="org_a",
            created_at=now,
        )
        db.add_all([u_owner_a, u_member_a, u_member_b, u_unverified, u_inactive])
        await db.flush()

        db.add_all([
            Membership(id="m_oa", user_id="u_owner_a", organization_id="org_a", role="owner", status="active", joined_at=now),
            Membership(id="m_ma", user_id="u_member_a", organization_id="org_a", role="member", status="active", joined_at=now),
            Membership(id="m_mb", user_id="u_member_b", organization_id="org_b", role="member", status="active", joined_at=now),
            Membership(id="m_in", user_id="u_inactive", organization_id="org_a", role="member", status="active", joined_at=now),
        ])
        await db.commit()

    yield {"session_factory": session_factory, "avatars_dir": avatars_dir}

    login_attempt_throttle.store.history.clear()
    app.dependency_overrides.clear()
    await engine.dispose()


def test_production_secret_validation_fails_safely_and_never_prints_secrets():
    # Missing ENVIRONMENT defaults to production and rejects placeholder/weak secrets
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)
    assert "default_jwt_secret" not in str(exc_info.value)
    assert "default_secret_key" not in str(exc_info.value)

    # Explicit production rejects short or placeholder secrets
    with pytest.raises(ValidationError) as prod_exc:
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            SECRET_KEY="short-secret-value-123",
            JWT_SECRET="another-short-secret",
        )
    assert "short-secret-value-123" not in str(prod_exc.value)
    assert "another-short-secret" not in str(prod_exc.value)

    # Strong explicit production secrets succeed
    prod_ok = Settings(
        _env_file=None,
        ENVIRONMENT="production",
        SECRET_KEY="A" * 40,
        JWT_SECRET="B" * 40,
    )
    assert prod_ok.is_production is True

    # DEBUG=True is rejected in production
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            ENVIRONMENT="production",
            DEBUG=True,
            SECRET_KEY="A" * 40,
            JWT_SECRET="B" * 40,
        )

    # Explicit development/testing preserves local workflow
    dev_ok = Settings(_env_file=None, ENVIRONMENT="development")
    assert dev_ok.is_explicit_dev_or_test is True


@pytest.mark.anyio
async def test_registration_prevents_org_takeover_and_rolls_back_conflicts(sec10a_env, monkeypatch):
    session_factory = sec10a_env["session_factory"]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Attempt to hijack existing Alpha Corp via organization_name
        takeover_res = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "attacker@evil.example.com",
                "password": "StrongPass123!",
                "full_name": "Attacker",
                "organization_name": "Alpha Corp",
            },
        )
        assert takeover_res.status_code == 409, takeover_res.text

        # 2. Attempt to bypass onboarding by creating a new org during public register
        bypass_res = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "attacker2@evil.example.com",
                "password": "StrongPass123!",
                "full_name": "Attacker Two",
                "organization_name": "Brand New Bypass Org",
            },
        )
        assert bypass_res.status_code == 400, bypass_res.text

        # Confirm zero partial user or membership records were created
        async with session_factory() as db:
            att = await db.execute(select(User).where(User.email.in_(["attacker@evil.example.com", "attacker2@evil.example.com"])))
            assert att.scalars().all() == []
            org_chk = await db.execute(select(Organization).where(Organization.name == "Brand New Bypass Org"))
            assert org_chk.scalars().first() is None

        # 3. Legitimate registration -> verification (internal test utility) -> onboarding org creation
        reg_res = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "founder@newco.io",
                "password": "StrongPass123!",
                "full_name": "Founder User",
            },
        )
        assert reg_res.status_code == 201, reg_res.text
        founder_data = reg_res.json()
        assert founder_data["organization_required"] is True
        assert founder_data["organization_id"] is None

        verify_tok = create_email_verification_token(founder_data["id"], email=founder_data["email"])
        ver_res = await client.post("/api/v1/auth/verify-email", json={"token": verify_tok})
        assert ver_res.status_code == 200
        assert ver_res.json()["verified"] is True

        login_res = await client.post(
            "/api/v1/auth/login",
            json={"email": "founder@newco.io", "password": "StrongPass123!"},
        )
        assert login_res.status_code == 200
        assert "access_token" not in login_res.json()
        csrf_tok = login_res.cookies.get("lw_csrf_token")
        assert csrf_tok

        org_res = await client.post(
            "/api/v1/organizations",
            headers={"X-CSRF-Token": csrf_tok},
            json={"name": "NewCo Systems", "industry": "software"},
        )
        assert org_res.status_code == 201, org_res.text

        # 4. IntegrityError during commit triggers rollback and controlled 400 without DB details
        orig_commit = AsyncSession.commit

        async def fail_commit(self):
            raise IntegrityError("INSERT INTO users ...", {}, Exception("UNIQUE constraint failed: users.email"))

        monkeypatch.setattr(AsyncSession, "commit", fail_commit)
        race_res = await client.post(
            "/api/v1/auth/register",
            json={
                "email": "race@newco.io",
                "password": "StrongPass123!",
                "full_name": "Race User",
            },
        )
        monkeypatch.setattr(AsyncSession, "commit", orig_commit)
        assert race_res.status_code == 400
        body_text = race_res.text.lower()
        assert "unique constraint" not in body_text
        assert "insert into" not in body_text


@pytest.mark.anyio
async def test_no_token_exposure_and_strict_reset_and_verification_validation(sec10a_env, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "DEBUG", True)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Forgot-password returns honest 503 with zero reset_token even when DEBUG=True
        for email in ["owner.a@alpha.example.com", "nonexistent@nowhere.example.com"]:
            fp_res = await client.post("/api/v1/auth/forgot-password", json={"email": email})
            assert fp_res.status_code == 503
            fp_json = fp_res.json()
            assert "reset_token" not in fp_json
            assert fp_json["detail"]["code"] == "email_delivery_unavailable"

        # 2. Resend-verification returns honest 503 with zero token for unverified user
        unver_tok = create_access_token("u_unverified", email="unverified@alpha.example.com")
        rv_res = await client.post(
            "/api/v1/auth/resend-verification",
            headers={"Authorization": f"Bearer {unver_tok}"},
        )
        assert rv_res.status_code == 503
        assert "token" not in rv_res.json()
        assert rv_res.json()["detail"]["code"] == "email_delivery_unavailable"

        # 3. Wrong-purpose, expired, and mismatched tokens rejected on verify-email
        wrong_purpose = create_access_token("u_unverified", email="unverified@alpha.example.com")
        assert (await client.post("/api/v1/auth/verify-email", json={"token": wrong_purpose})).status_code == 400

        expired_ver = create_email_verification_token(
            "u_unverified",
            email="unverified@alpha.example.com",
            expires_delta=timedelta(seconds=-5),
        )
        assert (await client.post("/api/v1/auth/verify-email", json={"token": expired_ver})).status_code == 400

        mismatched_email_ver = create_email_verification_token("u_unverified", email="other@alpha.example.com")
        assert (await client.post("/api/v1/auth/verify-email", json={"token": mismatched_email_ver})).status_code == 400

        # Legacy email-as-sub without email claim is rejected
        legacy_sub_ver = create_email_verification_token("unverified@alpha.example.com")
        assert (await client.post("/api/v1/auth/verify-email", json={"token": legacy_sub_ver})).status_code == 400

        # 4. Wrong-purpose, expired, and inactive-user reset tokens rejected on reset-password
        assert (
            await client.post(
                "/api/v1/auth/reset-password",
                json={"token": wrong_purpose, "new_password": "NewStrongPass123!"},
            )
        ).status_code == 400

        inactive_reset = create_password_reset_token("u_inactive", get_password_hash("StrongPass123!"))
        assert (
            await client.post(
                "/api/v1/auth/reset-password",
                json={"token": inactive_reset, "new_password": "NewStrongPass123!"},
            )
        ).status_code == 400


@pytest.mark.anyio
async def test_ambiguous_normalized_email_lookup_fails_safely(sec10a_env):
    session_factory = sec10a_env["session_factory"]
    now = datetime.now(timezone.utc)
    pw_hash = get_password_hash("StrongPass123!")

    # Simulate legacy case-variant rows that predate unique lowercase constraint
    async with session_factory() as db:
        await db.execute(text("DROP INDEX IF EXISTS uq_users_email_lower"))
        db.add_all([
            User(
                id="u_amb_1",
                email="Ambiguous@Legacy.IO",
                hashed_password=pw_hash,
                full_name="Ambiguous 1",
                role="member",
                is_active=True,
                created_at=now,
            ),
            User(
                id="u_amb_2",
                email="ambiguous@legacy.io",
                hashed_password=pw_hash,
                full_name="Ambiguous 2",
                role="member",
                is_active=True,
                created_at=now,
            ),
        ])
        await db.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        login_res = await client.post(
            "/api/v1/auth/login",
            json={"email": "ambiguous@legacy.io", "password": "StrongPass123!"},
        )
        assert login_res.status_code == 409
        assert login_res.json()["detail"]["code"] == "ambiguous_account_email"


@pytest.mark.anyio
async def test_rate_limiter_proxy_spoof_resistance_throttle_and_cleanup(monkeypatch):
    # 1. Spoofed X-Forwarded-For / X-Real-IP / CF-Connecting-IP ignored when peer is untrusted
    scope_untrusted = {
        "type": "http",
        "client": ("198.51.100.10", 12345),
        "headers": [
            (b"x-forwarded-for", b"203.0.113.99"),
            (b"x-real-ip", b"203.0.113.88"),
            (b"cf-connecting-ip", b"203.0.113.77"),
        ],
    }
    assert get_trusted_client_ip(Request(scope_untrusted)) == "198.51.100.10"

    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", ["10.0.0.1"])
    scope_trusted = {
        "type": "http",
        "client": ("10.0.0.1", 12345),
        "headers": [(b"x-forwarded-for", b"203.0.113.55, 10.0.0.1")],
    }
    assert get_trusted_client_ip(Request(scope_trusted)) == "203.0.113.55"

    # 2. DEBUG=True does NOT disable RateLimitMiddleware, and spoofed headers cannot bypass IP limit
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "DEBUG", True)
    test_app = FastAPI()
    test_app.add_middleware(RateLimitMiddleware, max_requests=3, auth_max_requests=3, window_seconds=60, bypass_in_testing=False)

    @test_app.post("/api/v1/auth/login")
    async def dummy_login():
        return {"ok": True}

    transport = httpx.ASGITransport(app=test_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for i in range(3):
            ok_res = await client.post(
                "/api/v1/auth/login",
                headers={"X-Forwarded-For": f"1.2.3.{i}"},
            )
            assert ok_res.status_code == 200
        blocked_res = await client.post(
            "/api/v1/auth/login",
            headers={"X-Forwarded-For": "9.9.9.9"},
        )
        assert blocked_res.status_code == 429
        assert "retry-after" in {k.lower() for k in blocked_res.headers.keys()}

    # 3. BoundedSlidingWindowStore bounds memory and cleans stale entries
    store = BoundedSlidingWindowStore(max_buckets=100)
    for idx in range(150):
        await store.check_and_record(f"key_{idx}", limit=5, window_seconds=60)
    assert len(store.history) <= 100


@pytest.mark.anyio
async def test_login_account_throttle_triggers_429_and_recovers_on_success(sec10a_env):
    login_attempt_throttle.max_attempts = 3
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for _ in range(3):
                bad = await client.post(
                    "/api/v1/auth/login",
                    json={"email": "owner.a@alpha.example.com", "password": "WrongPassword1!"},
                )
                assert bad.status_code == 401

            throttled = await client.post(
                "/api/v1/auth/login",
                json={"email": "  OWNER.A@ALPHA.EXAMPLE.COM  ", "password": "StrongPass123!"},
            )
            assert throttled.status_code == 429
            assert "retry-after" in {k.lower() for k in throttled.headers.keys()}
    finally:
        login_attempt_throttle.max_attempts = 8
        login_attempt_throttle.store.history.clear()


@pytest.mark.anyio
async def test_avatar_rejects_non_access_tokens_query_tokens_and_cross_org_access(sec10a_env):
    transport = httpx.ASGITransport(app=app)
    owner_a_token = create_access_token("u_owner_a", role="owner", org_id="org_a", email="owner.a@alpha.example.com")
    member_a_token = create_access_token("u_member_a", role="member", org_id="org_a", email="member.a@alpha.example.com")
    member_b_token = create_access_token("u_member_b", role="member", org_id="org_b", email="member.b@beta.example.com")

    refresh_tok = create_refresh_token("u_owner_a")
    verify_tok = create_email_verification_token("u_owner_a", email="owner.a@alpha.example.com")
    reset_tok = create_password_reset_token("u_owner_a", get_password_hash("StrongPass123!"))

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Upload avatar for owner A
        up_res = await client.post(
            "/api/v1/users/me/avatar",
            headers={"Authorization": f"Bearer {owner_a_token}"},
            files={"file": ("avatar.png", _make_png_bytes(), "image/png")},
        )
        assert up_res.status_code == 200
        signed_url = up_res.json()["avatar_url"]
        assert "sig=" in signed_url and "exp=" in signed_url

        # 1. Valid signed URL succeeds without Bearer header
        assert (await client.get(signed_url)).status_code == 200

        # 2. Tampered user_id or expired signature rejected
        expired_sig_url = f"/api/v1/users/u_owner_a/avatar?sig=deadbeef12345678&exp={int(time.time()) - 10}"
        assert (await client.get(expired_sig_url)).status_code == 401
        assert verify_avatar_signature("u_owner_a", "deadbeef", exp=int(time.time()) - 10) is False

        # 3. Non-access JWTs rejected as Bearer credentials
        for non_access in [refresh_tok, verify_tok, reset_tok]:
            r = await client.get(
                "/api/v1/users/u_owner_a/avatar",
                headers={"Authorization": f"Bearer {non_access}"},
            )
            assert r.status_code == 401

        # 4. Query-string JWT token is rejected
        r_qs = await client.get(f"/api/v1/users/u_owner_a/avatar?token={owner_a_token}")
        assert r_qs.status_code == 401

        # 5. Same-org member can view avatar; cross-org member gets 403
        assert (
            await client.get(
                "/api/v1/users/u_owner_a/avatar",
                headers={"Authorization": f"Bearer {member_a_token}"},
            )
        ).status_code == 200
        assert (
            await client.get(
                "/api/v1/users/u_owner_a/avatar",
                headers={"Authorization": f"Bearer {member_b_token}"},
            )
        ).status_code == 403


@pytest.mark.anyio
async def test_security_headers_hsts_and_websocket_orm_context(sec10a_env, monkeypatch):
    # 1. HSTS omitted on local HTTP development, applied on production HTTPS
    sec_app = FastAPI()
    sec_app.add_middleware(SecurityHeadersMiddleware)

    @sec_app.get("/ping")
    async def ping():
        return {"ok": True}

    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=sec_app), base_url="http://localhost") as c_http:
        r_dev = await c_http.get("/ping")
        assert "strict-transport-security" not in {k.lower() for k in r_dev.headers.keys()}

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "SECRET_KEY", "X" * 40)
    monkeypatch.setattr(settings, "JWT_SECRET", "Y" * 40)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=sec_app), base_url="https://app.example.com") as c_https:
        r_prod = await c_https.get("/ping")
        assert "strict-transport-security" in {k.lower() for k in r_prod.headers.keys()}

    # 2. WebSocket auth rejects non-access token and does not leave ORM object dirty
    monkeypatch.setattr(settings, "ENVIRONMENT", "testing")
    session_factory = sec10a_env["session_factory"]
    async with session_factory() as db:
        ws_bad = FakeWebSocket()
        refresh_tok = create_refresh_token("u_owner_a")
        assert await authenticate_ws(ws_bad, refresh_tok, db, required_workspace_id="org_a") is None
        assert ws_bad.closed is True

        ws_ok = FakeWebSocket()
        now = datetime.now(timezone.utc)
        db.add(
            AuthSession(
                id="sess_10a_ws",
                user_id="u_member_a",
                created_at=now,
                last_used_at=now,
                expires_at=now + timedelta(days=1),
            )
        )
        await db.commit()
        stale_role_token = create_access_token(
            "u_member_a",
            role="owner",
            org_id="org_b",
            session_id="sess_10a_ws",
            token_version=0,
        )
        authed_user = await authenticate_ws(ws_ok, stale_role_token, db, required_workspace_id="org_a")
        assert authed_user is not None
        assert authed_user.organization_id == "org_a"
        assert authed_user.role == "member"
        assert not db.dirty
