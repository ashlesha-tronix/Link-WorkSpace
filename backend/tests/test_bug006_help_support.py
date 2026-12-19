"""
Isolated Backend Regression Tests for BUG-006 (Technical & Organization Help & Support).

Uses an in-memory SQLite database (sqlite+aiosqlite:///:memory:) and mocked Brevo transport.
Never touches .env, the shared Neon PostgreSQL database, or real Brevo APIs.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import importlib.util
from pathlib import Path
from alembic import command as alembic_command
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
import httpx
import pytest
from sqlalchemy import create_engine, inspect as sa_inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.app.core.config import settings
from backend.app.core.security import create_access_token, get_password_hash
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import Membership, Organization, SupportRequest, User
from backend.app.routes import support as support_route
from backend.app.services.email_service import email_service
from backend.app.services.support_service import (
    DELIVERY_CANCELLED,
    DELIVERY_FAILED,
    DELIVERY_PROVIDER_ACCEPTED,
    DELIVERY_SKIPPED_UNVERIFIED,
    SUPPORT_MAX_DELIVERY_ATTEMPTS,
    process_pending_support_email_retries,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def support_env(monkeypatch):
    support_route._SUPPORT_RATE_LIMITS.clear()
    monkeypatch.setattr(settings, "BREVO_API_KEY", "xkeysib-test-secret-key-1234567890")
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", "noreply@example.com")
    monkeypatch.setattr(settings, "BREVO_SENDER_NAME", "Live Workspace")
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.example.com")
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", "techdesk@example.com")
    monkeypatch.setattr(settings, "BREVO_MAX_RETRIES", 0)

    sent_emails = []
    next_responses = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sent_emails.append(body)
        if next_responses:
            outcome = next_responses.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return httpx.Response(201, json={"messageId": f"<msg-{len(sent_emails)}@brevo.test>"})

    email_service.set_transport(httpx.MockTransport(handler))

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
    pw_hash = get_password_hash("TestPass123!")

    async with session_factory() as db:
        org_a = Organization(id="org_a", name="Alpha Workspace", slug="alpha-ws", created_at=now, updated_at=now)
        org_b = Organization(id="org_b", name="Beta Workspace", slug="beta-ws", created_at=now, updated_at=now)
        db.add_all([org_a, org_b])
        await db.flush()

        users = [
            User(
                id="u_owner_a",
                email="owner.a@example.com",
                hashed_password=pw_hash,
                full_name="Owner Alpha",
                role="owner",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_admin_a",
                email="admin.a@example.com",
                hashed_password=pw_hash,
                full_name="Admin Alpha",
                role="admin",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_member_a",
                email="member.a@example.com",
                hashed_password=pw_hash,
                full_name="Member Alpha",
                role="member",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_unverified_a",
                email="unverified.a@example.com",
                hashed_password=pw_hash,
                full_name="Unverified Alpha",
                role="member",
                is_active=True,
                email_verified=False,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_owner_b",
                email="owner.b@example.com",
                hashed_password=pw_hash,
                full_name="Owner Beta",
                role="owner",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_b",
                created_at=now,
            ),
        ]
        db.add_all(users)
        await db.flush()

        db.add_all([
            Membership(id="m_oa", user_id="u_owner_a", organization_id="org_a", role="owner", status="active", joined_at=now),
            Membership(id="m_aa", user_id="u_admin_a", organization_id="org_a", role="admin", status="active", joined_at=now),
            Membership(id="m_ma", user_id="u_member_a", organization_id="org_a", role="member", status="active", joined_at=now),
            Membership(id="m_ua", user_id="u_unverified_a", organization_id="org_a", role="member", status="active", joined_at=now),
            Membership(id="m_ob", user_id="u_owner_b", organization_id="org_b", role="owner", status="active", joined_at=now),
        ])
        await db.commit()

    def hdr(uid: str, role: str, org_id: str, email: str):
        tok = create_access_token(subject=uid, role=role, org_id=org_id, email=email)
        return {"Authorization": f"Bearer {tok}"}

    headers = {
        "owner_a": hdr("u_owner_a", "owner", "org_a", "owner.a@example.com"),
        "admin_a": hdr("u_admin_a", "admin", "org_a", "admin.a@example.com"),
        "member_a": hdr("u_member_a", "member", "org_a", "member.a@example.com"),
        "unverified_a": hdr("u_unverified_a", "member", "org_a", "unverified.a@example.com"),
        "owner_b": hdr("u_owner_b", "owner", "org_b", "owner.b@example.com"),
    }

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield {
                "client": client,
                "headers": headers,
                "db_factory": session_factory,
                "sent_emails": sent_emails,
                "next_responses": next_responses,
            }
    finally:
        email_service.set_transport(None)
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.anyio
async def test_owner_only_support_email_config_and_org_isolation(support_env):
    client = support_env["client"]
    h = support_env["headers"]

    # 1. New organizations start with support_email = None
    r_init = await client.get("/api/v1/settings/workspace", headers=h["owner_a"])
    assert r_init.status_code == 200
    assert r_init.json()["support_email"] is None

    # 2. Non-owners (admin, member) cannot set or remove organization support email
    for forbidden_role in ("admin_a", "member_a"):
        r_forbid = await client.patch(
            "/api/v1/settings/workspace",
            headers=h[forbidden_role],
            json={"support_email": "hijack@example.com"},
        )
        assert r_forbid.status_code == 403

    # Admin can still update unrelated workspace fields when support_email is omitted
    r_admin_ok = await client.patch(
        "/api/v1/settings/workspace",
        headers=h["admin_a"],
        json={"timezone": "UTC"},
    )
    assert r_admin_ok.status_code == 200
    assert r_admin_ok.json()["support_email"] is None

    # 3. Invalid email rejected with 422
    r_bad = await client.patch(
        "/api/v1/settings/workspace",
        headers=h["owner_a"],
        json={"support_email": "not-an-email"},
    )
    assert r_bad.status_code == 422

    # 4. Owner sets Org A support email; Org B remains completely isolated (None)
    r_save = await client.patch(
        "/api/v1/settings/workspace",
        headers=h["owner_a"],
        json={"support_email": "  OrgDesk.Alpha@Example.com  "},
    )
    assert r_save.status_code == 200
    assert r_save.json()["support_email"] == "orgdesk.alpha@example.com"

    r_orgb = await client.get("/api/v1/settings/workspace", headers=h["owner_b"])
    assert r_orgb.status_code == 200
    assert r_orgb.json()["support_email"] is None


@pytest.mark.anyio
async def test_technical_and_organization_support_routing_and_missing_configs(support_env, monkeypatch):
    client = support_env["client"]
    h = support_env["headers"]
    sent_emails = support_env["sent_emails"]

    # 1. Organization Support with no org email configured fails with 422 & NEVER routes to Technical Support
    r_cfg_unconf = await client.get("/api/v1/support/config", headers=h["member_a"])
    assert r_cfg_unconf.status_code == 200
    assert r_cfg_unconf.json()["technical_support_available"] is True
    assert r_cfg_unconf.json()["organization_support_available"] is False

    r_org_unconf = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "organization",
            "category": "permissions",
            "subject": "Need project access",
            "message": "Please grant contributor access.",
        },
    )
    assert r_org_unconf.status_code == 422
    assert len(sent_emails) == 0

    # 2. Technical Support routes exclusively to settings.SUPPORT_EMAIL + sends requester confirmation
    r_tech = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "technical",
            "category": "bug",
            "subject": "Crash with <script>alert(1)</script>",
            "message": "Steps to reproduce & <b>details</b>",
        },
    )
    assert r_tech.status_code == 201, r_tech.text
    tech_data = r_tech.json()
    assert tech_data["reference_code"].startswith("SUP-")
    assert tech_data["support_type"] == "technical"
    assert tech_data["recipient_delivery_state"] == DELIVERY_PROVIDER_ACCEPTED
    assert tech_data["requester_delivery_state"] == DELIVERY_PROVIDER_ACCEPTED
    assert "recipient_email" not in tech_data
    assert len(sent_emails) == 2
    assert sent_emails[0]["to"][0]["email"] == "techdesk@example.com"
    assert "<script>" not in sent_emails[0]["htmlContent"]
    assert "&lt;script&gt;" in sent_emails[0]["htmlContent"]
    assert tech_data["reference_code"] in sent_emails[0]["subject"]
    assert "Alpha Workspace" in sent_emails[0]["textContent"]
    assert sent_emails[1]["to"][0]["email"] == "member.a@example.com"
    assert tech_data["reference_code"] in sent_emails[1]["subject"]

    # 3. Owner configures Organization Support email -> takes effect immediately on next request!
    sent_emails.clear()
    r_set_org = await client.patch(
        "/api/v1/settings/workspace",
        headers=h["owner_a"],
        json={"support_email": "org-help@example.com"},
    )
    assert r_set_org.status_code == 200

    r_org_ok = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "organization",
            "category": "role_change",
            "subject": "Role update request",
            "message": "Requesting QA role on Core project.",
        },
    )
    assert r_org_ok.status_code == 201
    assert len(sent_emails) == 2
    assert sent_emails[0]["to"][0]["email"] == "org-help@example.com"
    assert sent_emails[1]["to"][0]["email"] == "member.a@example.com"

    # Org B remains unconfigured even while Org A is configured
    r_orgb_fail = await client.post(
        "/api/v1/support/requests",
        headers=h["owner_b"],
        json={
            "support_type": "organization",
            "category": "membership",
            "subject": "Invite check",
            "message": "Testing cross-tenant isolation.",
        },
    )
    assert r_orgb_fail.status_code == 422

    # 4. Removing org support email immediately stops future org support routing
    r_rm = await client.patch(
        "/api/v1/settings/workspace",
        headers=h["owner_a"],
        json={"support_email": ""},
    )
    assert r_rm.status_code == 200
    assert r_rm.json()["support_email"] is None
    assert (
        await client.post(
            "/api/v1/support/requests",
            headers=h["member_a"],
            json={
                "support_type": "organization",
                "category": "permissions",
                "subject": "After removal",
                "message": "Should be rejected cleanly.",
            },
        )
    ).status_code == 422

    # 5. Missing SUPPORT_EMAIL returns honest 503 unavailable state
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", None)
    assert (await client.get("/api/v1/support/config", headers=h["member_a"])).json()["technical_support_available"] is False
    r_no_tech = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "technical",
            "category": "performance",
            "subject": "Slow query",
            "message": "Report takes 10s",
        },
    )
    assert r_no_tech.status_code == 503


@pytest.mark.anyio
async def test_support_persistence_retries_restart_recovery_idempotency_and_legacy(support_env):
    client = support_env["client"]
    h = support_env["headers"]
    db_factory = support_env["db_factory"]
    sent_emails = support_env["sent_emails"]
    next_responses = support_env["next_responses"]

    # 1. Extra arbitrary recipient field rejected cleanly (extra="forbid")
    r_inject = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "technical",
            "category": "bug",
            "subject": "Inject test",
            "message": "Attempt arbitrary recipient",
            "recipient_email": "attacker@example.com",
        },
    )
    assert r_inject.status_code == 422

    # 2. Legacy payload omitting support_type defaults to 'technical' & works
    r_legacy = await client.post(
        "/api/v1/support/requests",
        headers=h["unverified_a"],
        json={
            "category": "incident",
            "subject": "Legacy client format",
            "message": "Still compatible with existing clients.",
        },
    )
    assert r_legacy.status_code == 201
    legacy_data = r_legacy.json()
    assert legacy_data["support_type"] == "technical"
    assert legacy_data["recipient_delivery_state"] == DELIVERY_PROVIDER_ACCEPTED
    assert legacy_data["requester_delivery_state"] == DELIVERY_SKIPPED_UNVERIFIED
    assert len(sent_emails) == 1  # Only recipient sent; unverified requester skipped

    # 3. Partial email failure (recipient succeeds, confirmation fails 503):
    #    request stays persisted, failed confirmation is retried on sweep WITHOUT resending recipient!
    sent_emails.clear()
    next_responses.extend([
        httpx.Response(201, json={"messageId": "<rec-ok-1@brevo.test>"}),
        httpx.Response(503, json={"message": "temporarily unavailable"}),
    ])

    r_partial = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "technical",
            "category": "crash",
            "subject": "Partial outage recovery",
            "message": "Need confirmation retry only.",
            "client_request_key": "idem-key-001",
        },
    )
    assert r_partial.status_code == 201
    part_data = r_partial.json()
    assert part_data["recipient_delivery_state"] == DELIVERY_PROVIDER_ACCEPTED
    assert part_data["requester_delivery_state"] == DELIVERY_FAILED

    # Idempotent replay returns existing request without sending extra emails
    r_replay = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "technical",
            "category": "crash",
            "subject": "Partial outage recovery",
            "message": "Need confirmation retry only.",
            "client_request_key": "idem-key-001",
        },
    )
    assert r_replay.status_code == 201
    assert r_replay.json()["id"] == part_data["id"]
    assert len(sent_emails) == 2

    # Simulate server restart recovery: advance due timestamp and run bounded retry sweep
    sent_emails.clear()
    async with db_factory() as db:
        row = (await db.execute(select(SupportRequest).where(SupportRequest.id == part_data["id"]))).scalars().first()
        assert row is not None
        row.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        await db.commit()

    processed = await process_pending_support_email_retries(session_factory=db_factory)
    assert processed == 1
    # Only confirmation email is sent on retry; recipient is NOT duplicated
    assert len(sent_emails) == 1
    assert sent_emails[0]["to"][0]["email"] == "member.a@example.com"

    async with db_factory() as db:
        row_after = (await db.execute(select(SupportRequest).where(SupportRequest.id == part_data["id"]))).scalars().first()
        assert row_after.recipient_delivery_state == DELIVERY_PROVIDER_ACCEPTED
        assert row_after.requester_delivery_state == DELIVERY_PROVIDER_ACCEPTED
        assert row_after.recipient_delivery_attempts == 1
        assert row_after.requester_delivery_attempts == 2
        assert row_after.next_retry_at is None

    # 4. Verify bounded max attempts stops retrying permanently failing items
    sent_emails.clear()
    async with db_factory() as db:
        bounded_req = SupportRequest(
            id="req_bounded_stop",
            reference_code="SUP-BOUNDED99",
            support_type="technical",
            user_id="u_member_a",
            organization_id="org_a",
            subject="Max retry cap",
            category="bug",
            message="Fail permanently",
            status="open",
            recipient_email="techdesk@example.com",
            recipient_delivery_state=DELIVERY_FAILED,
            recipient_delivery_attempts=SUPPORT_MAX_DELIVERY_ATTEMPTS - 1,
            requester_delivery_state=DELIVERY_PROVIDER_ACCEPTED,
            requester_delivery_attempts=1,
            requester_message_id="<already@brevo.test>",
            next_retry_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        db.add(bounded_req)
        await db.commit()

    next_responses.append(httpx.Response(503, json={"message": "down"}))
    await process_pending_support_email_retries(session_factory=db_factory)
    async with db_factory() as db:
        capped = (await db.execute(select(SupportRequest).where(SupportRequest.id == "req_bounded_stop"))).scalars().first()
        assert capped.recipient_delivery_attempts == SUPPORT_MAX_DELIVERY_ATTEMPTS
        assert capped.recipient_delivery_state == DELIVERY_FAILED
        assert capped.next_retry_at is None


def test_alembic_032_upgrade_and_downgrade_isolated_sqlite():
    repo_root = Path(__file__).resolve().parents[2]
    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(repo_root / "backend" / "migrations"))

    script = ScriptDirectory.from_config(alembic_cfg)
    assert len(script.get_heads()) == 1
    assert script.get_revision("032_support_requests_and_org_support_email") is not None

    spec = importlib.util.spec_from_file_location(
        "mig_032",
        str(repo_root / "backend" / "migrations" / "versions" / "032_support_requests_and_org_support_email.py"),
    )
    mig_032 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig_032)
    assert mig_032.revision == "032_support_requests_and_org_support_email"
    assert mig_032.down_revision == "031_ticket_ack_work_start_and_history"

    sync_engine = create_engine("sqlite:///:memory:")
    try:
        with sync_engine.begin() as conn:
            conn.execute(text("CREATE TABLE organizations (id VARCHAR(36) PRIMARY KEY, name VARCHAR(255) NOT NULL)"))
            conn.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(255) NOT NULL)"))
            conn.execute(
                text(
                    "CREATE TABLE support_requests ("
                    "id VARCHAR(36) PRIMARY KEY, "
                    "user_id VARCHAR(36) NOT NULL, "
                    "organization_id VARCHAR(36) NOT NULL, "
                    "subject VARCHAR(200) NOT NULL, "
                    "category VARCHAR(50) NOT NULL, "
                    "message TEXT NOT NULL, "
                    "status VARCHAR(50), "
                    "created_at DATETIME)"
                )
            )
            mc = MigrationContext.configure(conn)
            with Operations.context(mc):
                mig_032.upgrade()

        insp = sa_inspect(sync_engine)
        org_cols = {c["name"] for c in insp.get_columns("organizations")}
        sr_cols = {c["name"] for c in insp.get_columns("support_requests")}
        assert "support_email" in org_cols
        for col in ("reference_code", "support_type", "recipient_delivery_state", "requester_delivery_state", "next_retry_at", "client_request_key"):
            assert col in sr_cols

        with sync_engine.begin() as conn:
            mc = MigrationContext.configure(conn)
            with Operations.context(mc):
                mig_032.downgrade()

        insp_after = sa_inspect(sync_engine)
        assert "support_email" not in {c["name"] for c in insp_after.get_columns("organizations")}
        assert "reference_code" not in {c["name"] for c in insp_after.get_columns("support_requests")}
    finally:
        sync_engine.dispose()


@pytest.mark.anyio
async def test_atomic_retry_claiming_prevents_duplicate_dispatch_and_recovers_after_lease(tmp_path, support_env):
    sent_emails = support_env["sent_emails"]
    now = datetime.now(timezone.utc)

    db_file = tmp_path / "multi_worker.sqlite"
    worker_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    worker_engine_1 = create_async_engine(worker_url, connect_args={"check_same_thread": False, "timeout": 15})
    worker_engine_2 = create_async_engine(worker_url, connect_args={"check_same_thread": False, "timeout": 15})
    worker_factory_1 = async_sessionmaker(bind=worker_engine_1, class_=AsyncSession, expire_on_commit=False)
    worker_factory_2 = async_sessionmaker(bind=worker_engine_2, class_=AsyncSession, expire_on_commit=False)

    try:
        async with worker_engine_1.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with worker_factory_1() as db:
            db.add(Organization(id="org_a", name="Alpha Workspace", slug="alpha-ws", created_at=now, updated_at=now))
            db.add(
                User(
                    id="u_member_a",
                    email="member.a@example.com",
                    hashed_password="hash",
                    full_name="Member Alpha",
                    role="member",
                    is_active=True,
                    email_verified=True,
                    onboarding_completed=True,
                    organization_id="org_a",
                    created_at=now,
                )
            )
            await db.flush()
            db.add(
                SupportRequest(
                    id="req_concurrent_claim",
                    reference_code="SUP-CONC1234",
                    support_type="technical",
                    user_id="u_member_a",
                    organization_id="org_a",
                    subject="Concurrent claim check",
                    category="bug",
                    message="Only one worker may dispatch.",
                    status="open",
                    recipient_email="techdesk@example.com",
                    recipient_delivery_state=DELIVERY_FAILED,
                    recipient_delivery_attempts=1,
                    requester_delivery_state=DELIVERY_PROVIDER_ACCEPTED,
                    requester_delivery_attempts=1,
                    requester_message_id="<conf@brevo.test>",
                    next_retry_at=now - timedelta(seconds=5),
                )
            )
            await db.commit()

        # Two separate worker engines/processes race on the same due row -> only one wins the atomic claim
        counts = await asyncio.gather(
            process_pending_support_email_retries(session_factory=worker_factory_1, now=now),
            process_pending_support_email_retries(session_factory=worker_factory_2, now=now),
        )
        assert sorted(counts) == [0, 1]
        assert len(sent_emails) == 1

        # Simulated worker crash while holding lease: row with active lease is skipped, recovers after lease expires
        sent_emails.clear()
        async with worker_factory_1() as db:
            db.add(
                SupportRequest(
                    id="req_crashed_lease",
                    reference_code="SUP-LEASE567",
                    support_type="technical",
                    user_id="u_member_a",
                    organization_id="org_a",
                    subject="Crash lease recovery",
                    category="crash",
                    message="Recover after lease expires.",
                    status="open",
                    recipient_email="techdesk@example.com",
                    recipient_delivery_state=DELIVERY_FAILED,
                    recipient_delivery_attempts=1,
                    requester_delivery_state=DELIVERY_PROVIDER_ACCEPTED,
                    requester_delivery_attempts=1,
                    requester_message_id="<conf2@brevo.test>",
                    next_retry_at=now + timedelta(seconds=60),
                )
            )
            await db.commit()

        assert await process_pending_support_email_retries(session_factory=worker_factory_1, now=now) == 0
        recovered = await process_pending_support_email_retries(
            session_factory=worker_factory_2,
            now=now + timedelta(seconds=125),
        )
        assert recovered == 1
        assert len(sent_emails) == 1
    finally:
        await worker_engine_1.dispose()
        await worker_engine_2.dispose()


@pytest.mark.anyio
async def test_org_support_email_change_or_removal_halts_pending_retries_safely(support_env):
    client = support_env["client"]
    h = support_env["headers"]
    db_factory = support_env["db_factory"]
    sent_emails = support_env["sent_emails"]
    next_responses = support_env["next_responses"]

    # Configure initial Org A support email
    assert (
        await client.patch(
            "/api/v1/settings/workspace",
            headers=h["owner_a"],
            json={"support_email": "old.org@example.com"},
        )
    ).status_code == 200

    # Both recipient and requester fails initially (503) so both are queued for retry
    next_responses.extend([
        httpx.Response(503, json={"message": "down"}),
        httpx.Response(503, json={"message": "down"}),
    ])
    r1 = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "organization",
            "category": "permissions",
            "subject": "Org email change before retry",
            "message": "Sensitive org details must not leak to stale or wrong address.",
        },
    )
    assert r1.status_code == 201
    req_changed_id = r1.json()["id"]

    # Change org support email to new.org@example.com before retry fires
    assert (
        await client.patch(
            "/api/v1/settings/workspace",
            headers=h["owner_a"],
            json={"support_email": "new.org@example.com"},
        )
    ).status_code == 200

    sent_emails.clear()
    async with db_factory() as db:
        row = (await db.execute(select(SupportRequest).where(SupportRequest.id == req_changed_id))).scalars().first()
        row.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    await process_pending_support_email_retries(session_factory=db_factory)
    # Must NOT send recipient email to old.org@example.com OR new.org@example.com; only requester confirmation sent
    assert len(sent_emails) == 1
    assert sent_emails[0]["to"][0]["email"] == "member.a@example.com"

    async with db_factory() as db:
        row_after = (await db.execute(select(SupportRequest).where(SupportRequest.id == req_changed_id))).scalars().first()
        assert row_after.recipient_delivery_state == DELIVERY_CANCELLED
        assert row_after.recipient_last_error == "support_recipient_changed"
        assert row_after.requester_delivery_state == DELIVERY_PROVIDER_ACCEPTED
        assert row_after.next_retry_at is None

    # Create second pending request on new.org@example.com, then REMOVE support email before retry
    next_responses.extend([
        httpx.Response(503, json={"message": "down"}),
        httpx.Response(201, json={"messageId": "<ok-conf@brevo.test>"}),
    ])
    r2 = await client.post(
        "/api/v1/support/requests",
        headers=h["member_a"],
        json={
            "support_type": "organization",
            "category": "membership",
            "subject": "Org email removal before retry",
            "message": "Must halt when org email is removed.",
        },
    )
    assert r2.status_code == 201
    req_removed_id = r2.json()["id"]

    assert (
        await client.patch(
            "/api/v1/settings/workspace",
            headers=h["owner_a"],
            json={"support_email": ""},
        )
    ).status_code == 200

    sent_emails.clear()
    async with db_factory() as db:
        row2 = (await db.execute(select(SupportRequest).where(SupportRequest.id == req_removed_id))).scalars().first()
        row2.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()

    await process_pending_support_email_retries(session_factory=db_factory)
    assert len(sent_emails) == 0
    async with db_factory() as db:
        row2_after = (await db.execute(select(SupportRequest).where(SupportRequest.id == req_removed_id))).scalars().first()
        assert row2_after.recipient_delivery_state == DELIVERY_CANCELLED
        assert row2_after.recipient_last_error == "support_recipient_removed"
        assert row2_after.next_retry_at is None


def test_fail_closed_alembic_guard_blocks_remote_database(monkeypatch):
    repo_root = Path(__file__).resolve().parents[2]
    alembic_cfg = Config(str(repo_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(repo_root / "backend" / "migrations"))
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@ep-demo.aws.neon.tech/neondb?sslmode=require")
    with pytest.raises(RuntimeError, match="Fail-closed test DB guard"):
        alembic_command.upgrade(alembic_cfg, "head")
