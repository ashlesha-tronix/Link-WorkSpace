import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.app.core.security import create_access_token, get_password_hash
from backend.app.core.websockets import ws_manager
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import (
    AuditLog,
    Membership,
    Notification,
    Organization,
    Project,
    ProjectMember,
    RCARecord,
    Ticket,
    User,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="function")
async def rca_env():
    """Isolated in-memory SQLite database for Batch 2 RCA tests; never touches shared DB."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
        echo=False,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    now = _utc_now()
    pw = get_password_hash("TestPass123!")

    async with session_factory() as db:
        db.add_all(
            [
                Organization(id="org_1", name="Alpha Corp", slug="alpha", created_at=now),
                Organization(id="org_2", name="Beta Corp", slug="beta", created_at=now),
            ]
        )
        db.add_all(
            [
                User(
                    id="u_owner",
                    email="owner@alpha.example.com",
                    hashed_password=pw,
                    full_name="Owner Alpha",
                    role="owner",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_1",
                    created_at=now,
                ),
                User(
                    id="u_admin",
                    email="admin@alpha.example.com",
                    hashed_password=pw,
                    full_name="Admin Alpha",
                    role="admin",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_1",
                    created_at=now,
                ),
                User(
                    id="u_mgr",
                    email="mgr@alpha.example.com",
                    hashed_password=pw,
                    full_name="Manager Alpha",
                    role="manager",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_1",
                    notification_preferences=json.dumps({"rca": False}),
                    created_at=now,
                ),
                User(
                    id="u_lead",
                    email="lead@alpha.example.com",
                    hashed_password=pw,
                    full_name="Lead Alpha",
                    role="lead",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_1",
                    created_at=now,
                ),
                User(
                    id="u_member",
                    email="member@alpha.example.com",
                    hashed_password=pw,
                    full_name="Member Alpha",
                    role="member",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_1",
                    created_at=now,
                ),
                User(
                    id="u_member2",
                    email="member2@alpha.example.com",
                    hashed_password=pw,
                    full_name="Member Two",
                    role="member",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_1",
                    created_at=now,
                ),
                User(
                    id="u_viewer",
                    email="viewer@alpha.example.com",
                    hashed_password=pw,
                    full_name="Viewer Alpha",
                    role="viewer",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_1",
                    created_at=now,
                ),
                User(
                    id="u_viewer_contrib",
                    email="vcontrib@alpha.example.com",
                    hashed_password=pw,
                    full_name="Viewer Contributor",
                    role="viewer",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_1",
                    created_at=now,
                ),
                User(
                    id="u_other_org",
                    email="owner@beta.example.com",
                    hashed_password=pw,
                    full_name="Beta Owner",
                    role="owner",
                    is_active=True,
                    email_verified=True,
                    organization_id="org_2",
                    created_at=now,
                ),
            ]
        )
        await db.flush()

        db.add_all(
            [
                Membership(id=str(uuid.uuid4()), user_id="u_owner", organization_id="org_1", role="owner", status="active", joined_at=now),
                Membership(id=str(uuid.uuid4()), user_id="u_admin", organization_id="org_1", role="admin", status="active", joined_at=now),
                Membership(id=str(uuid.uuid4()), user_id="u_mgr", organization_id="org_1", role="manager", status="active", joined_at=now),
                Membership(id=str(uuid.uuid4()), user_id="u_lead", organization_id="org_1", role="lead", status="active", joined_at=now),
                Membership(id=str(uuid.uuid4()), user_id="u_member", organization_id="org_1", role="member", status="active", joined_at=now),
                Membership(id=str(uuid.uuid4()), user_id="u_member2", organization_id="org_1", role="member", status="active", joined_at=now),
                Membership(id=str(uuid.uuid4()), user_id="u_viewer", organization_id="org_1", role="viewer", status="active", joined_at=now),
                Membership(id=str(uuid.uuid4()), user_id="u_viewer_contrib", organization_id="org_1", role="viewer", status="active", joined_at=now),
                Membership(id=str(uuid.uuid4()), user_id="u_other_org", organization_id="org_2", role="owner", status="active", joined_at=now),
            ]
        )

        db.add_all(
            [
                Project(
                    id="proj_open",
                    name="Core API",
                    key="CORE",
                    visibility="organization",
                    organization_id="org_1",
                    lead_id="u_lead",
                    created_at=now,
                ),
                Project(
                    id="proj_secret",
                    name="Zero Trust Vault",
                    key="ZTV",
                    visibility="restricted",
                    organization_id="org_1",
                    lead_id="u_lead",
                    created_at=now,
                ),
                Project(
                    id="proj_admin_viewer",
                    name="Audit Restricted Check",
                    key="ARC",
                    visibility="organization",
                    organization_id="org_1",
                    lead_id="u_owner",
                    created_at=now,
                ),
                Project(
                    id="proj_beta",
                    name="Beta Project",
                    key="BETA",
                    visibility="organization",
                    organization_id="org_2",
                    lead_id="u_other_org",
                    created_at=now,
                ),
            ]
        )
        await db.flush()

        db.add_all(
            [
                ProjectMember(id=str(uuid.uuid4()), project_id="proj_open", user_id="u_viewer_contrib", role="developer"),
                ProjectMember(id=str(uuid.uuid4()), project_id="proj_secret", user_id="u_lead", role="lead"),
                ProjectMember(id=str(uuid.uuid4()), project_id="proj_secret", user_id="u_member", role="developer"),
                ProjectMember(id=str(uuid.uuid4()), project_id="proj_admin_viewer", user_id="u_admin", role="viewer"),
            ]
        )

        db.add_all(
            [
                Ticket(
                    id="tkt_open_1",
                    ticket_number="TKT-101",
                    title="API gateway 502 burst",
                    severity="critical",
                    status="resolved",
                    project_id="proj_open",
                    reporter_id="u_mgr",
                    assignee_id="u_member",
                    created_at=now,
                    updated_at=now,
                ),
                Ticket(
                    id="tkt_open_2",
                    ticket_number="TKT-102",
                    title="Cache stampede on login",
                    severity="blocker",
                    status="passed",
                    project_id="proj_open",
                    reporter_id="u_lead",
                    assignee_id="u_lead",
                    created_at=now,
                    updated_at=now,
                ),
                Ticket(
                    id="tkt_secret_1",
                    ticket_number="TKT-201",
                    title="HSM key rotation timeout",
                    severity="blocker",
                    status="in_progress",
                    project_id="proj_secret",
                    reporter_id="u_lead",
                    assignee_id="u_member",
                    created_at=now,
                    updated_at=now,
                ),
                Ticket(
                    id="tkt_adm_view",
                    ticket_number="TKT-301",
                    title="Admin viewer test ticket",
                    severity="major",
                    status="open",
                    project_id="proj_admin_viewer",
                    reporter_id="u_owner",
                    assignee_id="u_member",
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        await db.commit()

    def tok(uid, role, org_id="org_1"):
        return {
            "Authorization": f"Bearer {create_access_token(subject=uid, role=role, org_id=org_id)}"
        }

    headers = {
        "owner": tok("u_owner", "owner"),
        "admin": tok("u_admin", "admin"),
        "mgr": tok("u_mgr", "manager"),
        "lead": tok("u_lead", "lead"),
        "member": tok("u_member", "member"),
        "member2": tok("u_member2", "member"),
        "viewer": tok("u_viewer", "viewer"),
        "viewer_contrib": tok("u_viewer_contrib", "viewer"),
        "other_org": tok("u_other_org", "owner", "org_2"),
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield {
            "client": client,
            "headers": headers,
            "db_factory": session_factory,
        }

    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.anyio
async def test_rca_creation_validation_structured_fields_and_ticket_sync(rca_env):
    client = rca_env["client"]
    h = rca_env["headers"]

    # 1. Eligible tickets excludes restricted proj_secret for non-member admin & member2
    r_elig_admin = await client.get("/api/v1/rca/eligible-tickets", headers=h["admin"])
    assert r_elig_admin.status_code == 200
    assert "tkt_secret_1" not in {t["id"] for t in r_elig_admin.json()}
    # Admin is project-level viewer on proj_admin_viewer -> excluded from writable eligible tickets
    assert "tkt_adm_view" not in {t["id"] for t in r_elig_admin.json()}
    assert "tkt_open_1" in {t["id"] for t in r_elig_admin.json()}

    # 2. Schema validation: invalid severity & short fields -> 422
    r_bad_sev = await client.post(
        "/api/v1/rca",
        headers=h["member"],
        json={
            "ticket_id": "tkt_open_1",
            "title": "Valid Title",
            "severity": "catastrophic",
            "root_cause": "Connection pool exhausted",
            "immediate_mitigation": "Increased pool limit",
        },
    )
    assert r_bad_sev.status_code == 422

    # Submitting immediately without five_whys & preventative_actions -> 422
    r_bad_submit = await client.post(
        "/api/v1/rca",
        headers=h["member"],
        json={
            "ticket_id": "tkt_open_1",
            "title": "Gateway 502 RCA",
            "severity": "critical",
            "root_cause": "Connection pool exhausted",
            "immediate_mitigation": "Increased pool limit",
            "five_whys": [],
            "preventative_actions": [],
            "submit_for_review": True,
        },
    )
    assert r_bad_submit.status_code == 422

    # 3. Create structured draft RCA as member
    r_create = await client.post(
        "/api/v1/rca",
        headers=h["member"],
        json={
            "ticket_id": "tkt_open_1",
            "title": "RCA: API Gateway 502 Burst",
            "severity": "critical",
            "impact_summary": "12% of checkout requests timed out for 14m.",
            "root_cause": "Upstream connection pool saturation during deploy.",
            "immediate_mitigation": "Rolled back canary and doubled upstream pool size.",
            "five_whys": [
                "Why 1: Envoy returned 502 upstream reset.",
                "Why 2: Pool queue reached max connections.",
            ],
            "preventative_actions": [
                "Add pool saturation Prometheus alert.",
                "Enforce graceful drain timeout in deploy pipeline.",
            ],
        },
    )
    assert r_create.status_code == 201
    rca = r_create.json()
    assert rca["status"] == "draft"
    assert rca["author_id"] == "u_member"
    assert rca["author_name"] == "Member Alpha"
    assert rca["project_id"] == "proj_open"
    assert rca["project_name"] == "Core API"
    assert len(rca["five_whys"]) == 2
    assert len(rca["preventative_actions"]) == 2
    assert rca["can_edit"] is True
    assert rca["can_submit"] is True
    assert rca["can_approve"] is False

    # 4. Duplicate RCA for same ticket -> 400
    r_dup = await client.post(
        "/api/v1/rca",
        headers=h["member"],
        json={
            "ticket_id": "tkt_open_1",
            "title": "Duplicate RCA",
            "root_cause": "Dup",
            "immediate_mitigation": "Dup",
        },
    )
    assert r_dup.status_code == 400

    # 5. Ticket detail returns hydrated rca_record & eligible-tickets no longer lists tkt_open_1
    r_tkt = await client.get("/api/v1/tickets/tkt_open_1", headers=h["member"])
    assert r_tkt.status_code == 200
    tkt_rca = r_tkt.json()["rca_record"]
    assert tkt_rca is not None
    assert tkt_rca["id"] == rca["id"]
    assert tkt_rca["author_name"] == "Member Alpha"
    assert len(tkt_rca["five_whys"]) == 2
    assert len(tkt_rca["preventative_actions"]) == 2

    r_elig_after = await client.get("/api/v1/rca/eligible-tickets", headers=h["member"])
    assert "tkt_open_1" not in {t["id"] for t in r_elig_after.json()}


@pytest.mark.anyio
async def test_rca_workflow_transitions_immutability_notifications_and_audit(rca_env):
    client = rca_env["client"]
    h = rca_env["headers"]
    db_factory = rca_env["db_factory"]

    # Create draft as member
    r_create = await client.post(
        "/api/v1/rca",
        headers=h["member"],
        json={
            "ticket_id": "tkt_open_1",
            "title": "Gateway Saturation RCA",
            "severity": "critical",
            "root_cause": "Initial root cause",
            "immediate_mitigation": "Initial mitigation",
            "five_whys": ["Why 1: Pool full"],
            "preventative_actions": ["Add alert"],
        },
    )
    assert r_create.status_code == 201
    rca_id = r_create.json()["id"]

    # Cannot approve a draft RCA directly -> 409
    assert (await client.post(f"/api/v1/rca/{rca_id}/approve", headers=h["lead"])).status_code == 409

    # Another non-leader member cannot edit someone else's draft -> 403
    assert (
        await client.patch(
            f"/api/v1/rca/{rca_id}",
            headers=h["member2"],
            json={"title": "Hijacked"},
        )
    ).status_code == 403

    # Author edits draft -> 200
    r_patch = await client.patch(
        f"/api/v1/rca/{rca_id}",
        headers=h["member"],
        json={"root_cause": "Updated deterministic root cause"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["root_cause"] == "Updated deterministic root cause"

    # Submit draft -> under_review
    r_sub = await client.post(f"/api/v1/rca/{rca_id}/submit", headers=h["member"])
    assert r_sub.status_code == 200
    assert r_sub.json()["status"] == "under_review"

    # Notifications sent to authorized reviewers (owner, admin, lead), NOT actor (u_member), NOT opted-out u_mgr!
    async with db_factory() as db:
        notifs = (
            await db.execute(
                select(Notification).where(
                    Notification.target_id == rca_id,
                    Notification.type == "rca_submitted",
                )
            )
        ).scalars().all()
        notif_uids = {n.user_id for n in notifs}
        assert "u_lead" in notif_uids
        assert "u_owner" in notif_uids
        assert "u_admin" in notif_uids
        assert "u_member" not in notif_uids
        assert "u_mgr" not in notif_uids  # opted out via {"rca": false}
        assert "u_viewer" not in notif_uids

    # Cannot edit while under_review -> 409
    assert (
        await client.patch(
            f"/api/v1/rca/{rca_id}",
            headers=h["member"],
            json={"title": "Sneaky edit"},
        )
    ).status_code == 409

    # Lead returns RCA to draft with feedback reason -> 200
    r_ret = await client.post(
        f"/api/v1/rca/{rca_id}/return-to-draft",
        headers=h["lead"],
        json={"reason": "Please include load test threshold in preventive actions."},
    )
    assert r_ret.status_code == 200
    assert r_ret.json()["status"] == "draft"
    assert any(
        ev["action"] == "rca_returned_to_draft"
        and ev["reason"] == "Please include load test threshold in preventive actions."
        for ev in r_ret.json()["audit_events"]
    )

    # Member updates and resubmits -> under_review
    assert (
        await client.patch(
            f"/api/v1/rca/{rca_id}",
            headers=h["member"],
            json={"preventative_actions": ["Add alert", "Run 2x peak load test in CI"]},
        )
    ).status_code == 200
    assert (await client.post(f"/api/v1/rca/{rca_id}/submit", headers=h["member"])).status_code == 200

    # Ordinary member or Viewer cannot approve -> 403
    assert (await client.post(f"/api/v1/rca/{rca_id}/approve", headers=h["member2"])).status_code == 403
    assert (await client.post(f"/api/v1/rca/{rca_id}/approve", headers=h["viewer"])).status_code == 403
    assert (await client.post(f"/api/v1/rca/{rca_id}/approve", headers=h["viewer_contrib"])).status_code == 403

    # Lead approves -> 200
    r_app = await client.post(f"/api/v1/rca/{rca_id}/approve", headers=h["lead"])
    assert r_app.status_code == 200
    app_data = r_app.json()
    assert app_data["status"] == "approved"
    assert app_data["approved_by_id"] == "u_lead"
    assert app_data["approved_by_name"] == "Lead Alpha"
    assert app_data["approved_at"] is not None

    # Approved RCA is strictly immutable against edits, return-to-draft, re-approval, or legacy ticket overwrite
    assert (
        await client.patch(f"/api/v1/rca/{rca_id}", headers=h["owner"], json={"title": "Overwrite"})
    ).status_code == 409
    assert (
        await client.post(f"/api/v1/rca/{rca_id}/return-to-draft", headers=h["owner"], json={})
    ).status_code == 409
    assert (await client.post(f"/api/v1/rca/{rca_id}/approve", headers=h["owner"])).status_code == 409
    assert (
        await client.post(
            "/api/v1/rca/ticket/tkt_open_1",
            headers=h["owner"],
            json={"rca_trigger": "Overwrite", "rca_mitigation": "Overwrite"},
        )
    ).status_code == 409

    # Close approved RCA -> closed
    r_close = await client.post(f"/api/v1/rca/{rca_id}/close", headers=h["owner"])
    assert r_close.status_code == 200
    assert r_close.json()["status"] == "closed"

    # AuditLog entries recorded with real actors
    async with db_factory() as db:
        logs = (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.organization_id == "org_1",
                    AuditLog.action.like("rca_%"),
                )
            )
        ).scalars().all()
        actions = {l.action for l in logs}
        assert {"rca_created", "rca_updated", "rca_submitted", "rca_returned_to_draft", "rca_approved", "rca_closed"} <= actions


@pytest.mark.anyio
async def test_rca_security_isolation_restricted_projects_viewer_and_ticket_closure(rca_env, monkeypatch):
    client = rca_env["client"]
    h = rca_env["headers"]
    db_factory = rca_env["db_factory"]

    ws_user_mock = AsyncMock()
    monkeypatch.setattr(ws_manager, "broadcast_payload_to_users", ws_user_mock)

    # 1. Create & submit RCA inside restricted proj_secret as authorized member (u_member)
    r_sec = await client.post(
        "/api/v1/rca",
        headers=h["member"],
        json={
            "ticket_id": "tkt_secret_1",
            "title": "Secret HSM Timeout RCA",
            "severity": "blocker",
            "root_cause": "Key cache miss under failover",
            "immediate_mitigation": "Pin secondary HSM slot",
            "five_whys": ["Why 1: Cache cold"],
            "preventative_actions": ["Warm key cache on boot"],
            "submit_for_review": True,
        },
    )
    assert r_sec.status_code == 201
    sec_id = r_sec.json()["id"]

    # Restricted WS broadcast targets ONLY authorized users (owner, lead, member), never admin/member2/viewer
    assert ws_user_mock.await_count >= 1
    recipients_arg = ws_user_mock.await_args_list[-1].args[1]
    assert "u_admin" not in recipients_arg
    assert "u_member2" not in recipients_arg
    assert "u_viewer" not in recipients_arg

    # 2. Cross-org, non-member Admin, outsider member2, and Viewer cannot see restricted RCA
    for denied in ("other_org", "admin", "member2", "viewer"):
        assert (await client.get(f"/api/v1/rca/{sec_id}", headers=h[denied])).status_code == 404
        r_list = await client.get("/api/v1/rca", headers=h[denied])
        assert sec_id not in {r["id"] for r in r_list.json()}
        r_paged = await client.get("/api/v1/rca/paged", headers=h[denied])
        assert sec_id not in {r["id"] for r in r_paged.json()["items"]}

    # 3. Restricted notification leaks zero data to non-member admin
    r_admin_notifs = await client.get("/api/v1/notifications/", headers=h["admin"])
    assert not any(n.get("target_id") == sec_id for n in r_admin_notifs.json()["items"])

    # 4. Revoke u_member from proj_secret -> previously issued notification on sec_id is filtered out
    async with db_factory() as db:
        db.add(
            Notification(
                id="notif_sec_rca_rev",
                user_id="u_member",
                organization_id="org_1",
                type="rca_submitted",
                title="Secret RCA",
                body="Secret update",
                target_id=sec_id,
                target_type="rca",
                target_route=f"/workspace/rca/{sec_id}",
                is_read=False,
                created_at=_utc_now(),
            )
        )
        await db.commit()

    r_mem_n1 = await client.get("/api/v1/notifications/", headers=h["member"])
    assert any(n["id"] == "notif_sec_rca_rev" for n in r_mem_n1.json()["items"])

    async with db_factory() as db:
        pm_res = await db.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == "proj_secret",
                ProjectMember.user_id == "u_member",
            )
        )
        pm = pm_res.scalars().first()
        await db.delete(pm)
        await db.commit()

    r_mem_n2 = await client.get("/api/v1/notifications/", headers=h["member"])
    assert not any(n["id"] == "notif_sec_rca_rev" for n in r_mem_n2.json()["items"])

    # 5. Viewer restrictions on open project: read allowed, create/edit/approve denied (403)
    assert (
        await client.post(
            "/api/v1/rca",
            headers=h["viewer"],
            json={
                "ticket_id": "tkt_open_2",
                "title": "Viewer Blocked",
                "root_cause": "Blocked",
                "immediate_mitigation": "Blocked",
            },
        )
    ).status_code == 403

    # Viewer with explicit contributor role on proj_open CAN create draft, CANNOT approve
    r_vc = await client.post(
        "/api/v1/rca",
        headers=h["viewer_contrib"],
        json={
            "ticket_id": "tkt_open_2",
            "title": "Cache Stampede RCA",
            "severity": "blocker",
            "root_cause": "Missing mutex on cold cache key",
            "immediate_mitigation": "Pre-warmed cache keys",
            "five_whys": ["Why 1: Cache expired simultaneously"],
            "preventative_actions": ["Add singleflight lock"],
            "submit_for_review": True,
        },
    )
    assert r_vc.status_code == 201
    vc_id = r_vc.json()["id"]
    assert (await client.post(f"/api/v1/rca/{vc_id}/approve", headers=h["viewer_contrib"])).status_code == 403

    # Project-level viewer Admin on proj_admin_viewer cannot create or approve RCA there (403)
    assert (
        await client.post(
            "/api/v1/rca",
            headers=h["admin"],
            json={
                "ticket_id": "tkt_adm_view",
                "title": "Admin Viewer Blocked",
                "root_cause": "Blocked",
                "immediate_mitigation": "Blocked",
            },
        )
    ).status_code == 403

    # 6. Paged filtering & summary counts reflect only authorized records
    r_lead_paged = await client.get(
        "/api/v1/rca/paged?project_id=proj_secret&severity=blocker",
        headers=h["lead"],
    )
    assert r_lead_paged.status_code == 200
    assert r_lead_paged.json()["total"] == 1
    assert r_lead_paged.json()["summary"]["total"] == 2
    assert r_lead_paged.json()["summary"]["under_review"] == 2

    # 7. Preserve existing ticket Verify & Close & Manager/Lead governance
    # Manager closes resolved tkt_open_1; Lead verifies & closes passed tkt_open_2
    assert (
        await client.post("/api/v1/tickets/tkt_open_1/close", headers=h["mgr"], json={"message": "Verified"})
    ).status_code == 200
    assert (
        await client.post("/api/v1/tickets/tkt_open_2/close", headers=h["lead"], json={"message": "Verified"})
    ).status_code == 200


@pytest.mark.anyio
async def test_rca_version_history_lifecycle_immutability_and_stale_protection(rca_env):
    client = rca_env["client"]
    h = rca_env["headers"]
    db_factory = rca_env["db_factory"]

    # 1. Creating and editing a draft does NOT create a submitted version
    r_create = await client.post(
        "/api/v1/rca",
        headers=h["member"],
        json={
            "ticket_id": "tkt_open_1",
            "title": "Versioned Gateway RCA",
            "severity": "critical",
            "timeline": "10:00 Alert | 10:05 Canary rollback",
            "root_cause": "Initial draft root cause",
            "immediate_mitigation": "Initial draft mitigation",
            "five_whys": ["Why 1: Initial why"],
            "preventative_actions": ["Initial alert"],
        },
    )
    assert r_create.status_code == 201
    rca_id = r_create.json()["id"]
    assert r_create.json()["current_version"] == 0
    assert r_create.json()["version_count"] == 0
    assert r_create.json()["timeline"] == "10:00 Alert | 10:05 Canary rollback"

    r_edit_draft = await client.patch(
        f"/api/v1/rca/{rca_id}",
        headers=h["member"],
        json={
            "root_cause": "Draft v1 refined root cause",
            "timeline": "10:00 Alert | 10:05 Canary rollback | 10:12 Pool scaled",
        },
    )
    assert r_edit_draft.status_code == 200
    assert r_edit_draft.json()["current_version"] == 0
    assert r_edit_draft.json()["version_count"] == 0

    r_vers_0 = await client.get(f"/api/v1/rca/{rca_id}/versions", headers=h["member"])
    assert r_vers_0.status_code == 200
    assert r_vers_0.json()["has_history"] is False
    assert r_vers_0.json()["total"] == 0

    # 2. First submission creates Version 1
    r_sub1 = await client.post(
        f"/api/v1/rca/{rca_id}/submit",
        headers=h["member"],
        json={"expected_version": 0},
    )
    assert r_sub1.status_code == 200
    s1 = r_sub1.json()
    assert s1["status"] == "under_review"
    assert s1["current_version"] == 1
    assert s1["version_count"] == 1
    assert s1["submitted_by_id"] == "u_member"
    assert s1["submitted_at"] is not None

    # Duplicate submit while already under_review is rejected with 409
    assert (
        await client.post(f"/api/v1/rca/{rca_id}/submit", headers=h["member"], json={"expected_version": 1})
    ).status_code == 409

    # 3. Return to draft requires meaningful reviewer feedback (missing/short -> 422)
    assert (
        await client.post(
            f"/api/v1/rca/{rca_id}/return-to-draft",
            headers=h["lead"],
            json={"reason": "fix", "expected_version": 1},
        )
    ).status_code == 422

    # Member cannot return to draft; only leadership can
    assert (
        await client.post(
            f"/api/v1/rca/{rca_id}/return-to-draft",
            headers=h["member"],
            json={"reason": "Self return should be blocked"},
        )
    ).status_code == 403

    # Stale expected_version on return-to-draft or approve -> 409
    assert (
        await client.post(
            f"/api/v1/rca/{rca_id}/return-to-draft",
            headers=h["lead"],
            json={"reason": "Stale version check", "expected_version": 99},
        )
    ).status_code == 409
    assert (
        await client.post(
            f"/api/v1/rca/{rca_id}/approve",
            headers=h["lead"],
            json={"expected_version": 99},
        )
    ).status_code == 409

    # Valid Return to Draft records changes_requested on Version 1 and unlocks draft
    r_ret = await client.post(
        f"/api/v1/rca/{rca_id}/return-to-draft",
        headers=h["lead"],
        json={
            "reason": "Include circuit breaker threshold and load test runbook link.",
            "expected_version": 1,
        },
    )
    assert r_ret.status_code == 200
    ret_data = r_ret.json()
    assert ret_data["status"] == "draft"
    assert ret_data["current_version"] == 1
    assert ret_data["review_feedback"] == "Include circuit breaker threshold and load test runbook link."
    assert ret_data["reviewed_by_id"] == "u_lead"

    # 4. Author edits draft and resubmits -> creates Version 2 without altering Version 1 snapshot
    assert (
        await client.patch(
            f"/api/v1/rca/{rca_id}",
            headers=h["member"],
            json={
                "root_cause": "Version 2 root cause with circuit breaker metrics",
                "preventative_actions": ["Initial alert", "Enforce circuit breaker threshold"],
            },
        )
    ).status_code == 200

    r_sub2 = await client.post(
        f"/api/v1/rca/{rca_id}/submit",
        headers=h["member"],
        json={"expected_version": 1},
    )
    assert r_sub2.status_code == 200
    assert r_sub2.json()["current_version"] == 2
    assert r_sub2.json()["version_count"] == 2

    # Check Version 1 snapshot remained completely immutable
    r_v1 = await client.get(f"/api/v1/rca/{rca_id}/versions/1", headers=h["viewer"])
    assert r_v1.status_code == 200
    v1 = r_v1.json()
    assert v1["version_number"] == 1
    assert v1["root_cause"] == "Draft v1 refined root cause"
    assert v1["preventative_actions"] == ["Initial alert"]
    assert v1["review_status"] == "changes_requested"
    assert v1["review_feedback"] == "Include circuit breaker threshold and load test runbook link."
    assert v1["is_current"] is False

    # 5. Stale approval targeting v1 is rejected; approving v2 updates v2 only
    assert (
        await client.post(
            f"/api/v1/rca/{rca_id}/approve",
            headers=h["lead"],
            json={"expected_version": 1},
        )
    ).status_code == 409

    r_app = await client.post(
        f"/api/v1/rca/{rca_id}/approve",
        headers=h["lead"],
        json={"expected_version": 2, "feedback": "Verified circuit breaker thresholds."},
    )
    assert r_app.status_code == 200
    assert r_app.json()["status"] == "approved"
    assert r_app.json()["current_version"] == 2

    r_v2 = await client.get(f"/api/v1/rca/{rca_id}/versions/2", headers=h["member"])
    assert r_v2.status_code == 200
    assert r_v2.json()["review_status"] == "approved"
    assert r_v2.json()["is_current"] is True
    assert r_v2.json()["review_feedback"] == "Verified circuit breaker thresholds."

    # Version 1 remains changes_requested
    r_v1_after = await client.get(f"/api/v1/rca/{rca_id}/versions/1", headers=h["member"])
    assert r_v1_after.json()["review_status"] == "changes_requested"

    # 6. Closing preserves approved version
    r_close = await client.post(
        f"/api/v1/rca/{rca_id}/close",
        headers=h["owner"],
        json={"expected_version": 2},
    )
    assert r_close.status_code == 200
    assert r_close.json()["status"] == "closed"
    r_v2_closed = await client.get(f"/api/v1/rca/{rca_id}/versions/2", headers=h["member"])
    assert r_v2_closed.json()["review_status"] == "approved"

    # 7. Cross-org & restricted project isolation on version history endpoints
    assert (await client.get(f"/api/v1/rca/{rca_id}/versions", headers=h["other_org"])).status_code == 404
    assert (await client.get(f"/api/v1/rca/{rca_id}/versions/1", headers=h["other_org"])).status_code == 404

    r_sec = await client.post(
        "/api/v1/rca",
        headers=h["member"],
        json={
            "ticket_id": "tkt_secret_1",
            "title": "Secret Versioned RCA",
            "root_cause": "Secret fault",
            "immediate_mitigation": "Secret fix",
            "five_whys": ["Why 1: Secret"],
            "preventative_actions": ["Secret guardrail"],
            "submit_for_review": True,
        },
    )
    sec_id = r_sec.json()["id"]
    assert (await client.get(f"/api/v1/rca/{sec_id}/versions", headers=h["admin"])).status_code == 404
    assert (await client.get(f"/api/v1/rca/{sec_id}/versions/1", headers=h["admin"])).status_code == 404
    assert (await client.get(f"/api/v1/rca/{sec_id}/versions/1", headers=h["lead"])).status_code == 200

    # 8. Legacy pre-migration RCA without version snapshots remains accessible
    async with db_factory() as db:
        legacy_id = f"rca_legacy_{uuid.uuid4().hex[:6]}"
        db.add(
            RCARecord(
                id=legacy_id,
                ticket_id="tkt_open_2",
                organization_id="org_1",
                author_id="u_lead",
                title="Legacy Approved RCA",
                root_cause="Legacy cause",
                immediate_mitigation="Legacy fix",
                status="approved",
                current_version=0,
                approved_by_id="u_owner",
                approved_at=_utc_now(),
                created_at=_utc_now(),
            )
        )
        await db.commit()

    r_leg = await client.get(f"/api/v1/rca/{legacy_id}", headers=h["viewer"])
    assert r_leg.status_code == 200
    assert r_leg.json()["current_version"] == 0
    assert r_leg.json()["version_count"] == 0
    r_leg_vers = await client.get(f"/api/v1/rca/{legacy_id}/versions", headers=h["viewer"])
    assert r_leg_vers.status_code == 200
    assert r_leg_vers.json()["has_history"] is False
    assert r_leg_vers.json()["items"] == []


def test_alembic_024_upgrade_and_downgrade_isolated_sqlite(tmp_path):
    """Verify migration 024_rca_version_history upgrade and downgrade against an isolated SQLite DB."""
    import os
    import sqlite3
    import subprocess
    import sys

    db_file = tmp_path / "test_mig_024.db"
    conn = sqlite3.connect(str(db_file))
    try:
        # Build minimal pre-024 schema tables and stamp alembic_version at 023_merge_022_heads
        conn.executescript(
            """
            CREATE TABLE alembic_version (version_num VARCHAR(64) NOT NULL PRIMARY KEY);
            INSERT INTO alembic_version (version_num) VALUES ('023_merge_022_heads');
            CREATE TABLE organizations (id VARCHAR(36) PRIMARY KEY);
            CREATE TABLE users (id VARCHAR(36) PRIMARY KEY);
            CREATE TABLE tickets (id VARCHAR(36) PRIMARY KEY);
            CREATE TABLE rca_records (
                id VARCHAR(36) PRIMARY KEY,
                ticket_id VARCHAR(36) NOT NULL UNIQUE,
                organization_id VARCHAR(36) NOT NULL,
                author_id VARCHAR(36) NOT NULL,
                title VARCHAR(255) NOT NULL,
                incident_date DATETIME,
                severity VARCHAR(50) NOT NULL DEFAULT 'critical',
                five_whys TEXT,
                root_cause TEXT NOT NULL,
                immediate_mitigation TEXT NOT NULL,
                preventative_actions TEXT,
                impact_summary TEXT,
                status VARCHAR(50) NOT NULL DEFAULT 'draft',
                approved_by_id VARCHAR(36),
                approved_at DATETIME,
                created_at DATETIME NOT NULL,
                updated_at DATETIME
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    env["SYNC_DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    env.pop("DATABASE_URL_POOLED", None)

    up_res = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "024_rca_version_history"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert up_res.returncode == 0, f"Alembic upgrade failed: {up_res.stderr}"

    conn = sqlite3.connect(str(db_file))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(rca_records)").fetchall()}
        assert {
            "timeline",
            "current_version",
            "submitted_by_id",
            "submitted_at",
            "reviewed_by_id",
            "reviewed_at",
            "review_feedback",
        } <= cols
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "rca_versions" in tables
        ver_cols = {row[1] for row in conn.execute("PRAGMA table_info(rca_versions)").fetchall()}
        assert {"rca_id", "version_number", "review_status", "review_feedback", "timeline"} <= ver_cols
    finally:
        conn.close()

    down_res = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "023_merge_022_heads"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert down_res.returncode == 0, f"Alembic downgrade failed: {down_res.stderr}"

    conn = sqlite3.connect(str(db_file))
    try:
        cols_after = {row[1] for row in conn.execute("PRAGMA table_info(rca_records)").fetchall()}
        assert "timeline" not in cols_after
        assert "current_version" not in cols_after
        assert "review_feedback" not in cols_after
        tables_after = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "rca_versions" not in tables_after
    finally:
        conn.close()
