import csv
import io
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.app.core.security import create_access_token
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import (
    AuditLog,
    Membership,
    Notification,
    Organization,
    Project,
    ProjectMember,
    Ticket,
    TicketActivity,
    User,
    WorkspaceSetting,
)
from backend.app.services.sla import (
    add_working_minutes,
    add_working_seconds,
    compute_ticket_sla_details,
    parse_and_validate_sla_thresholds,
    resolve_effective_sla_policy,
)
from backend.app.services.sla_alerts import (
    evaluate_and_dispatch_sla_alerts,
    run_bounded_sla_evaluation,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(iso_str: str) -> datetime:
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="function")
async def sla_env():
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

    org1_id = f"org1_{uuid.uuid4().hex[:8]}"
    org2_id = f"org2_{uuid.uuid4().hex[:8]}"
    u_owner_id = f"u_own_{uuid.uuid4().hex[:8]}"
    u_admin_id = f"u_adm_{uuid.uuid4().hex[:8]}"
    u_member_id = f"u_mem_{uuid.uuid4().hex[:8]}"
    u_viewer_id = f"u_viw_{uuid.uuid4().hex[:8]}"
    u_susp_id = f"u_susp_{uuid.uuid4().hex[:8]}"
    u_org2_id = f"u_o2_{uuid.uuid4().hex[:8]}"

    p_public_id = f"p_pub_{uuid.uuid4().hex[:8]}"
    p_restricted_id = f"p_res_{uuid.uuid4().hex[:8]}"
    p_org2_id = f"p_o2_{uuid.uuid4().hex[:8]}"

    async with session_factory() as session:
        session.add_all(
            [
                Organization(id=org1_id, name="SLA Org One", slug="sla-org-1", created_at=_utc_now()),
                Organization(id=org2_id, name="SLA Org Two", slug="sla-org-2", created_at=_utc_now()),
            ]
        )

        users = [
            User(
                id=u_owner_id,
                email="owner@sla1.com",
                hashed_password="pw",
                full_name="Org Owner",
                role="owner",
                is_active=True,
                email_verified=True,
                organization_id=org1_id,
                created_at=_utc_now(),
            ),
            User(
                id=u_admin_id,
                email="admin@sla1.com",
                hashed_password="pw",
                full_name="Org Admin",
                role="admin",
                is_active=True,
                email_verified=True,
                organization_id=org1_id,
                created_at=_utc_now(),
            ),
            User(
                id=u_member_id,
                email="member@sla1.com",
                hashed_password="pw",
                full_name="Lead Engineer",
                role="member",
                is_active=True,
                email_verified=True,
                organization_id=org1_id,
                created_at=_utc_now(),
            ),
            User(
                id=u_viewer_id,
                email="viewer@sla1.com",
                hashed_password="pw",
                full_name="Org Viewer",
                role="viewer",
                is_active=True,
                email_verified=True,
                organization_id=org1_id,
                created_at=_utc_now(),
            ),
            User(
                id=u_susp_id,
                email="susp@sla1.com",
                hashed_password="pw",
                full_name="Suspended Member",
                role="member",
                is_active=True,
                email_verified=True,
                organization_id=org1_id,
                created_at=_utc_now(),
            ),
            User(
                id=u_org2_id,
                email="owner@sla2.com",
                hashed_password="pw",
                full_name="Other Org Owner",
                role="owner",
                is_active=True,
                email_verified=True,
                organization_id=org2_id,
                created_at=_utc_now(),
            ),
        ]
        session.add_all(users)

        session.add_all(
            [
                Membership(user_id=u_owner_id, organization_id=org1_id, role="owner", status="active"),
                Membership(user_id=u_admin_id, organization_id=org1_id, role="admin", status="active"),
                Membership(user_id=u_member_id, organization_id=org1_id, role="member", status="active"),
                Membership(user_id=u_viewer_id, organization_id=org1_id, role="viewer", status="active"),
                Membership(user_id=u_susp_id, organization_id=org1_id, role="member", status="suspended"),
                Membership(user_id=u_org2_id, organization_id=org2_id, role="owner", status="active"),
            ]
        )

        session.add_all(
            [
                Project(
                    id=p_public_id,
                    name="Core Public Platform",
                    key="PUB",
                    organization_id=org1_id,
                    visibility="public",
                    created_at=_utc_now(),
                ),
                Project(
                    id=p_restricted_id,
                    name="Confidential Vault",
                    key="SEC",
                    organization_id=org1_id,
                    visibility="restricted",
                    lead_id=u_member_id,
                    created_at=_utc_now(),
                ),
                Project(
                    id=p_org2_id,
                    name="Beta Org Project",
                    key="BET",
                    organization_id=org2_id,
                    visibility="public",
                    created_at=_utc_now(),
                ),
            ]
        )
        session.add(
            ProjectMember(
                project_id=p_public_id,
                user_id=u_owner_id,
                role="owner",
            )
        )
        session.add(
            ProjectMember(
                project_id=p_public_id,
                user_id=u_member_id,
                role="member",
            )
        )
        session.add(
            ProjectMember(
                project_id=p_restricted_id,
                user_id=u_member_id,
                role="lead",
            )
        )

        # Configure org1 SLA policy explicitly
        session.add(
            WorkspaceSetting(
                id=f"ws_{uuid.uuid4().hex[:8]}",
                organization_id=org1_id,
                timezone="UTC",
                working_schedule="24x7 Continuous Tier-1 Operations",
                holidays_observed="",
                sla_config=json.dumps({
                    "configured": True,
                    "timezone": "UTC",
                    "working_schedule": "24x7 Continuous Tier-1 Operations",
                    "pause_on_hold": True,
                    "holidays": [],
                    "targets": {
                        "blocker": {
                            "response_value": 15,
                            "response_unit": "Minutes",
                            "resolution_value": 4,
                            "resolution_unit": "Hours",
                        },
                        "critical": {
                            "response_value": 30,
                            "response_unit": "Minutes",
                            "resolution_value": 8,
                            "resolution_unit": "Hours",
                        },
                        "major": {
                            "response_value": 2,
                            "response_unit": "Hours",
                            "resolution_value": 24,
                            "resolution_unit": "Hours",
                        },
                        "minor": {
                            "response_value": 8,
                            "response_unit": "Hours",
                            "resolution_value": 72,
                            "resolution_unit": "Hours",
                        },
                    },
                }),
            )
        )
        await session.commit()

    def token_hdr(uid: str, role: str, org_id: str):
        tok = create_access_token(uid, role=role, org_id=org_id)
        return {"Authorization": f"Bearer {tok}"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield {
            "client": client,
            "session_factory": session_factory,
            "org1_id": org1_id,
            "org2_id": org2_id,
            "u_owner_id": u_owner_id,
            "u_admin_id": u_admin_id,
            "u_member_id": u_member_id,
            "u_viewer_id": u_viewer_id,
            "u_susp_id": u_susp_id,
            "u_org2_id": u_org2_id,
            "p_public_id": p_public_id,
            "p_restricted_id": p_restricted_id,
            "p_org2_id": p_org2_id,
            "hdr_owner": token_hdr(u_owner_id, "owner", org1_id),
            "hdr_admin": token_hdr(u_admin_id, "admin", org1_id),
            "hdr_member": token_hdr(u_member_id, "member", org1_id),
            "hdr_viewer": token_hdr(u_viewer_id, "viewer", org1_id),
            "hdr_susp": token_hdr(u_susp_id, "member", org1_id),
            "hdr_org2": token_hdr(u_org2_id, "owner", org2_id),
        }

    app.dependency_overrides.clear()
    await engine.dispose()


def test_working_hours_weekends_holidays_timezone_and_dst():
    """Verify business hours (08:00-18:00 Mon-Fri), weekends, configured holidays, and DST transitions."""
    policy = resolve_effective_sla_policy(
        sla_config={
            "configured": True,
            "timezone": "America/New_York",
            "working_schedule": "Standard Business Hours",
            "holidays": ["2026-07-03"],
            "pause_on_hold": True,
            "targets": {
                "blocker": {"response_value": 30, "response_unit": "Minutes", "resolution_value": 4, "resolution_unit": "Hours"}
            },
        }
    )
    assert policy.is_business_hours is True
    assert str(policy.tz) == "America/New_York"

    # Case 1: Friday 2026-07-03 is a holiday; Thursday 2026-07-02 16:00 EDT (20:00 UTC) + 4h resolution (240m):
    # Thu 16:00-18:00 = 2h used. Fri 07-03 skipped (holiday), Sat 07-04 & Sun 07-05 skipped (weekend).
    # Resumes Mon 2026-07-06 08:00 EDT + remaining 2h = Mon 2026-07-06 10:00 EDT (14:00 UTC).
    start_utc = datetime(2026, 7, 2, 20, 0, tzinfo=timezone.utc)
    dl_utc = add_working_minutes(start_utc, 240, policy)
    assert dl_utc == datetime(2026, 7, 6, 14, 0, tzinfo=timezone.utc)

    # Case 2: DST spring-forward in America/New_York (2026-03-08):
    # Fri 2026-03-06 17:00 EST (22:00 UTC) + 2h working:
    # Fri 17:00-18:00 EST = 1h used. Next Mon 2026-03-09 is EDT (UTC-4)!
    # Mon 08:00-09:00 EDT = 1h used -> Mon 2026-03-09 09:00 EDT = 13:00 UTC!
    pre_dst_utc = datetime(2026, 3, 6, 22, 0, tzinfo=timezone.utc)
    post_dst_dl = add_working_minutes(pre_dst_utc, 120, policy)
    assert post_dst_dl == datetime(2026, 3, 9, 13, 0, tzinfo=timezone.utc)


def test_compute_ticket_sla_details_pause_completed_warning_breach_and_untracked():
    """Verify warning threshold, breach, completed state, pause_on_hold freeze, and untracked tickets."""
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    sla_config = {
        "configured": True,
        "timezone": "UTC",
        "working_schedule": "24x7 Continuous Tier-1 Operations",
        "pause_on_hold": True,
        "targets": {
            "blocker": {"response_value": 15, "response_unit": "Minutes", "resolution_value": 120, "resolution_unit": "Minutes"},
        },
    }

    class DummyTicket:
        def __init__(self, **kw):
            self.activities = []
            for k, v in kw.items():
                setattr(self, k, v)

    # 1. Approaching breach (<25% of 120m = 30m -> 10m left is warning + urgent <15m)
    t_warn = DummyTicket(
        id="t-warn",
        severity="blocker",
        status="wip",
        created_at=now - timedelta(minutes=110),
        deadline=now + timedelta(minutes=10),
        first_response_at=now - timedelta(minutes=105),
    )
    d_warn = compute_ticket_sla_details(t_warn, sla_config=sla_config, now=now)
    assert d_warn["state"] == "approaching_breach"
    assert d_warn["is_approaching_breach"] is True
    assert d_warn["is_at_risk_urgent"] is True
    assert d_warn["response_met"] is True
    assert d_warn["remaining_seconds"] == 600

    # 2. Paused on hold freezes countdown cleanly
    t_hold = DummyTicket(
        id="t-hold",
        severity="blocker",
        status="on_hold",
        created_at=now - timedelta(minutes=60),
        deadline=now + timedelta(minutes=60),
        first_response_at=now - timedelta(minutes=55),
        activities=[
            TicketActivity(
                id="a1",
                ticket_id="t-hold",
                actor_id="u1",
                action="placed_on_hold",
                created_at=now - timedelta(minutes=30),
            )
        ],
    )
    d_hold = compute_ticket_sla_details(t_hold, sla_config=sla_config, now=now)
    assert d_hold["state"] == "paused"
    assert d_hold["is_paused"] is True
    assert d_hold["total_paused_seconds"] == 1800
    assert d_hold["remaining_seconds"] == 5400

    # 3. Completed within SLA (using closed activity timestamp)
    t_done = DummyTicket(
        id="t-done",
        severity="blocker",
        status="closed",
        created_at=now - timedelta(minutes=90),
        deadline=now + timedelta(minutes=30),
        first_response_at=now - timedelta(minutes=80),
        activities=[
            TicketActivity(
                id="a2",
                ticket_id="t-done",
                actor_id="u1",
                action="closed",
                created_at=now - timedelta(minutes=15),
            )
        ],
    )
    d_done = compute_ticket_sla_details(t_done, sla_config=sla_config, now=now)
    assert d_done["state"] == "resolution_completed"
    assert d_done["resolution_completed"] is True
    assert d_done["resolution_met"] is True

    # 4. Untracked ticket without SLA target or policy
    t_untracked = DummyTicket(
        id="t-none",
        severity="unknown_tier",
        status="open",
        created_at=now - timedelta(minutes=10),
        deadline=None,
        first_response_at=None,
    )
    d_untracked = compute_ticket_sla_details(t_untracked, sla_config=None, now=now)
    assert d_untracked["state"] == "sla_not_configured"


@pytest.mark.anyio
async def test_pause_resume_extends_deadline_and_mutations_never_reset_sla(sla_env):
    """Verify hold/resume extends deadline by paused working duration, while reassign/severity/reopen do not reset SLA."""
    client = sla_env["client"]
    hdr_owner = sla_env["hdr_owner"]
    hdr_member = sla_env["hdr_member"]
    session_factory = sla_env["session_factory"]

    # Create a ticket assigned to Lead Engineer (u_member_id)
    r_create = await client.post(
        "/api/v1/tickets/",
        headers=hdr_owner,
        json={
            "title": "API Gateway Latency Spike",
            "severity": "minor",
            "project_id": sla_env["p_public_id"],
            "assignee_id": sla_env["u_member_id"],
        },
    )
    assert r_create.status_code == 201
    t = r_create.json()
    tid = t["id"]
    orig_deadline = _parse_dt(t["deadline"])
    assert t["sla_summary"]["state"] in ("within_sla", "approaching_breach")

    # Severity change must NOT reset deadline or created_at
    r_assign = await client.patch(
        f"/api/v1/tickets/{tid}",
        headers=hdr_owner,
        json={"severity": "major"},
    )
    assert r_assign.status_code == 200
    assert _parse_dt(r_assign.json()["deadline"]) == orig_deadline

    # Acknowledge ticket (does NOT satisfy first response or start work), start work, then respond publicly
    r_ack = await client.post(f"/api/v1/tickets/{tid}/accept", headers=hdr_member)
    assert r_ack.status_code == 200
    assert r_ack.json()["status"] == "open"
    assert r_ack.json()["first_response_at"] is None
    r_start = await client.post(f"/api/v1/tickets/{tid}/start-work", headers=hdr_member)
    assert r_start.status_code == 200
    assert r_start.json()["status"] == "in_progress"
    assert r_start.json()["work_started_at"] is not None
    assert r_start.json()["first_response_at"] is None
    r_resp = await client.post(
        f"/api/v1/tickets/{tid}/comments",
        headers=hdr_member,
        json={"content": "Investigating incident now; sharing initial triage findings."},
    )
    assert r_resp.status_code == 201
    r_chk = await client.get(f"/api/v1/tickets/{tid}", headers=hdr_member)
    assert r_chk.json()["sla_summary"]["first_response_at"] is not None

    # Place on hold and simulate 20 minutes of hold time in TicketActivity
    r_hold = await client.post(
        f"/api/v1/tickets/{tid}/hold",
        headers=hdr_member,
        json={"reason": "Waiting on upstream provider"},
    )
    assert r_hold.status_code == 200
    assert r_hold.json()["sla_summary"]["state"] == "paused"

    async with session_factory() as db:
        backdated_hold = _utc_now() - timedelta(minutes=20)
        act = (
            await db.execute(
                select(TicketActivity).where(
                    TicketActivity.ticket_id == tid,
                    TicketActivity.action == "placed_on_hold",
                )
            )
        ).scalars().first()
        act.created_at = backdated_hold
        t_row = (await db.execute(select(Ticket).where(Ticket.id == tid))).scalar_one()
        t_row.paused_at = backdated_hold
        await db.commit()

    # Resume -> deadline advances by ~20 minutes
    r_res = await client.post(f"/api/v1/tickets/{tid}/resume", headers=hdr_member)
    assert r_res.status_code == 200
    extended_dl = _parse_dt(r_res.json()["deadline"])
    delta_mins = (extended_dl - orig_deadline).total_seconds() / 60.0
    assert 19.0 <= delta_mins <= 21.0

    # Pass to Owner for verification -> SLA deadline must NOT reset
    r_pass = await client.post(
        f"/api/v1/tickets/{tid}/pass",
        headers=hdr_member,
        json={
            "to_user_id": sla_env["u_owner_id"],
            "message": "Mitigation complete, passing for verification and close.",
        },
    )
    assert r_pass.status_code == 200
    assert _parse_dt(r_pass.json()["deadline"]) == extended_dl

    # Owner explicitly accepts handed-over ticket before closing -> SLA deadline must NOT reset
    r_owner_acc = await client.post(
        f"/api/v1/tickets/{tid}/accept",
        headers=hdr_owner,
    )
    assert r_owner_acc.status_code == 200
    assert _parse_dt(r_owner_acc.json()["deadline"]) == extended_dl

    # Close and reopen -> SLA deadline does NOT reset back to a fresh 4h/24h window
    r_close = await client.post(
        f"/api/v1/tickets/{tid}/close",
        headers=hdr_owner,
        json={"resolution_summary": "Mitigated"},
    )
    assert r_close.status_code == 200
    assert r_close.json()["sla_summary"]["resolution_completed"] is True

    r_reopen = await client.post(
        f"/api/v1/tickets/{tid}/reopen",
        headers=hdr_owner,
        json={"reason": "Regression detected"},
    )
    assert r_reopen.status_code == 200
    reopened_dl = _parse_dt(r_reopen.json()["deadline"])
    assert reopened_dl == extended_dl


@pytest.mark.anyio
async def test_overview_kpis_export_alerts_dedup_preferences_and_rbac_isolation(sla_env):
    """Verify overview metrics/denominators, CSV sanitization, alert dedup, preferences, and restricted-project/org RBAC."""
    client = sla_env["client"]
    session_factory = sla_env["session_factory"]
    now = _utc_now()

    # Seed realistic tickets in org1 (public + restricted) and org2 + untracked ticket
    t_pub_breach_id = f"t_pub_br_{uuid.uuid4().hex[:8]}"
    t_pub_warn_id = f"t_pub_wn_{uuid.uuid4().hex[:8]}"
    t_pub_ok_id = f"t_pub_ok_{uuid.uuid4().hex[:8]}"
    t_pub_untracked_id = f"t_pub_un_{uuid.uuid4().hex[:8]}"
    t_res_breach_id = f"t_res_br_{uuid.uuid4().hex[:8]}"
    t_org2_id = f"t_o2_{uuid.uuid4().hex[:8]}"

    async with session_factory() as db:
        db.add_all(
            [
                # Breached blocker in public project (also includes formula char in title for CSV check)
                Ticket(
                    id=t_pub_breach_id,
                    ticket_number="TCK-101",
                    title="=CMD('calc') Outage",
                    severity="blocker",
                    status="wip",
                    project_id=sla_env["p_public_id"],
                    assignee_id=sla_env["u_member_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=5),
                    deadline=now - timedelta(minutes=30),
                    first_response_at=now - timedelta(hours=4, minutes=50),
                ),
                # Approaching breach critical in public project (8h window -> 20m remaining <25%)
                Ticket(
                    id=t_pub_warn_id,
                    ticket_number="TCK-102",
                    title="Queue Consumer Lag",
                    severity="critical",
                    status="open",
                    project_id=sla_env["p_public_id"],
                    assignee_id=sla_env["u_member_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=7, minutes=40),
                    deadline=now + timedelta(minutes=20),
                ),
                # Completed within SLA major ticket
                Ticket(
                    id=t_pub_ok_id,
                    ticket_number="TCK-103",
                    title="UI Glitch Fixed",
                    severity="major",
                    status="closed",
                    project_id=sla_env["p_public_id"],
                    assignee_id=sla_env["u_member_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=3),
                    deadline=now + timedelta(hours=21),
                    first_response_at=now - timedelta(hours=2, minutes=30),
                ),
                # Untracked ticket (no deadline, custom unknown severity) -> excluded from compliance denominator
                Ticket(
                    id=t_pub_untracked_id,
                    ticket_number="TCK-104",
                    title="Unmapped Ticket",
                    severity="unmapped",
                    status="open",
                    project_id=sla_env["p_public_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=1),
                    deadline=None,
                ),
                # Restricted project breached blocker (invisible to Admin who is not a project member!)
                Ticket(
                    id=t_res_breach_id,
                    ticket_number="TCK-999",
                    title="Restricted Key Leak",
                    severity="blocker",
                    status="wip",
                    project_id=sla_env["p_restricted_id"],
                    assignee_id=sla_env["u_member_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=6),
                    deadline=now - timedelta(hours=2),
                    first_response_at=now - timedelta(hours=5, minutes=50),
                ),
                # Beta org breached ticket (cross-org isolation)
                Ticket(
                    id=t_org2_id,
                    ticket_number="BET-1",
                    title="Beta Incident",
                    severity="blocker",
                    status="open",
                    project_id=sla_env["p_org2_id"],
                    reporter_id=sla_env["u_org2_id"],
                    created_at=now - timedelta(hours=6),
                    deadline=now - timedelta(hours=1),
                ),
            ]
        )
        db.add(
            TicketActivity(
                id=f"act_{uuid.uuid4().hex[:8]}",
                ticket_id=t_pub_ok_id,
                actor_id=sla_env["u_member_id"],
                action="closed",
                created_at=now - timedelta(minutes=30),
            )
        )
        await db.commit()

    # 1. Owner sees ALL org1 projects (4 tracked: 2 breached, 1 approaching, 1 completed within SLA; 1 untracked)
    r_own = await client.get("/api/v1/sla/overview", headers=sla_env["hdr_owner"])
    assert r_own.status_code == 200
    ov_own = r_own.json()
    k_own = ov_own["kpis"]
    assert k_own["total_tickets_in_scope"] == 5
    assert k_own["total_sla_tracked"] == 4
    assert k_own["untracked_tickets"] == 1
    assert k_own["breached_count"] == 2
    assert k_own["approaching_breach_count"] == 1
    assert k_own["completed_within_sla_count"] == 1
    # Compliance = (4 - 2) / 4 = 50.0%
    assert k_own["compliance_pct"] == 50.0
    assert ov_own["policy"]["warning_threshold_is_default"] is True

    # Verify Beta ticket never leaks into Alpha overview
    nums_own = {row["ticket_number"] for row in ov_own["tickets"]}
    assert "BET-1" not in nums_own
    assert "TCK-999" in nums_own

    # 2. Admin (NOT member of restricted project) must NOT see TCK-999 in KPIs, metrics, alerts, CSV, or notifications!
    r_adm = await client.get("/api/v1/sla/overview", headers=sla_env["hdr_admin"])
    assert r_adm.status_code == 200
    ov_adm = r_adm.json()
    k_adm = ov_adm["kpis"]
    assert k_adm["total_tickets_in_scope"] == 4
    assert k_adm["total_sla_tracked"] == 3
    assert k_adm["breached_count"] == 1
    # Compliance for admin = (3 - 1) / 3 = 66.7%
    assert k_adm["compliance_pct"] == 66.7
    assert all(row["ticket_number"] != "TCK-999" for row in ov_adm["tickets"])

    r_adm_metrics = await client.get("/api/v1/sla/metrics", headers=sla_env["hdr_admin"])
    assert r_adm_metrics.status_code == 200
    assert r_adm_metrics.json()["breached_count"] == 1

    r_adm_alerts = await client.get("/api/v1/sla/alerts", headers=sla_env["hdr_admin"])
    assert r_adm_alerts.status_code == 200
    alert_nums_adm = {a["ticket_number"] for a in r_adm_alerts.json()["alerts"]}
    assert alert_nums_adm == {"TCK-101", "TCK-102"}
    assert "TCK-999" not in alert_nums_adm

    # 3. Verify GET reads are side-effect-free, then invoke bounded background evaluator & verify deduplication
    async with session_factory() as db:
        notifs_before_eval = (await db.execute(select(Notification))).scalars().all()
        assert len(notifs_before_eval) == 0

    eval_summary_1 = await run_bounded_sla_evaluation(
        session_factory=session_factory,
        batch_size=2,
        max_batches=10,
        now=now,
    )
    assert eval_summary_1["batches_processed"] >= 2
    assert eval_summary_1["organizations_evaluated"] == 2
    assert eval_summary_1["errors"] == 0
    assert eval_summary_1["breaches_sent"] >= 1

    async with session_factory() as db:
        notifs_after_eval1 = (await db.execute(select(Notification))).scalars().all()
        admin_notifs = [n for n in notifs_after_eval1 if n.user_id == sla_env["u_admin_id"]]
        owner_notifs = [n for n in notifs_after_eval1 if n.user_id == sla_env["u_owner_id"]]
        # Admin NEVER receives notification for restricted project TCK-999
        assert not any("TCK-999" in (n.title or "") or "TCK-999" in (n.body or "") for n in admin_notifs)
        assert any("TCK-999" in (n.title or "") or "TCK-999" in (n.body or "") for n in owner_notifs)
        # TCK-102 has both an unacknowledged breached first-response AND urgent resolution SLA evaluated independently
        t102_notifs = [n for n in owner_notifs if n.target_id == t_pub_warn_id]
        assert any("Response" in (n.title or "") for n in t102_notifs)
        assert any("Resolution" in (n.title or "") for n in t102_notifs)
        count_before = len(notifs_after_eval1)

    # Re-running bounded evaluation & API POST /evaluate-alerts must NOT duplicate notifications
    eval_summary_2 = await run_bounded_sla_evaluation(
        session_factory=session_factory,
        organization_id=sla_env["org1_id"],
        batch_size=2,
        max_batches=10,
        now=now,
    )
    assert eval_summary_2["warnings_sent"] == 0
    assert eval_summary_2["urgent_sent"] == 0
    assert eval_summary_2["breaches_sent"] == 0

    r_eval_api = await client.post("/api/v1/sla/evaluate-alerts", headers=sla_env["hdr_owner"])
    assert r_eval_api.status_code == 200
    assert r_eval_api.json()["breaches_sent"] == 0
    assert (await client.post("/api/v1/sla/evaluate-alerts", headers=sla_env["hdr_viewer"])).status_code == 403

    r_own_2 = await client.get("/api/v1/sla/overview", headers=sla_env["hdr_owner"])
    assert r_own_2.status_code == 200
    async with session_factory() as db:
        notifs_after = (await db.execute(select(Notification))).scalars().all()
        assert len(notifs_after) == count_before

    # 4. CSV export respects restricted project isolation and neutralizes formula injection
    r_csv = await client.get("/api/v1/sla/overview/export", headers=sla_env["hdr_admin"])
    assert r_csv.status_code == 200
    csv_text = r_csv.text
    assert "TCK-999" not in csv_text
    rows = list(csv.reader(io.StringIO(csv_text)))
    tck101_row = next(r for r in rows if r and r[0] == "TCK-101")
    assert tck101_row[1].startswith("'=CMD")

    # 5. Pagination & Filters
    r_page = await client.get("/api/v1/sla/overview?sla_state=breached&page=1&page_size=1", headers=sla_env["hdr_owner"])
    assert r_page.status_code == 200
    assert r_page.json()["total_tickets"] == 2
    assert len(r_page.json()["tickets"]) == 1

    # 6. Respect User.notification_preferences when muted -> new cycle does not notify muted user
    async with session_factory() as db:
        member = (await db.execute(select(User).where(User.id == sla_env["u_member_id"]))).scalar_one()
        member.notification_preferences = json.dumps({"in_app": False})
        t_new_br = Ticket(
            id=f"t_muted_{uuid.uuid4().hex[:8]}",
            ticket_number="TCK-105",
            title="Muted Pref Test",
            severity="blocker",
            status="wip",
            project_id=sla_env["p_public_id"],
            assignee_id=sla_env["u_member_id"],
            reporter_id=sla_env["u_owner_id"],
            created_at=now - timedelta(hours=5),
            deadline=now - timedelta(minutes=10),
        )
        db.add(t_new_br)
        await db.commit()
        ws = (await db.execute(select(WorkspaceSetting).where(WorkspaceSetting.organization_id == sla_env["org1_id"]))).scalar_one()
        dispatch_summary = await evaluate_and_dispatch_sla_alerts(
            db, [t_new_br], sla_env["org1_id"], workspace_setting=ws, now=now
        )
        assert dispatch_summary["breaches_sent"] >= 1
        t_muted_notifs = (
            await db.execute(select(Notification).where(Notification.target_id == t_new_br.id))
        ).scalars().all()
        assert all(n.user_id != sla_env["u_member_id"] for n in t_muted_notifs)
        assert any(n.user_id == sla_env["u_owner_id"] for n in t_muted_notifs)

    # 7. Cross-org isolation, Suspended user 403, Viewer read-only enforcement, and SLA Config AuditLog
    r_org2 = await client.get("/api/v1/sla/overview", headers=sla_env["hdr_org2"])
    assert r_org2.status_code == 200
    assert {row["ticket_number"] for row in r_org2.json()["tickets"]} == {"BET-1"}

    r_susp = await client.get("/api/v1/sla/overview", headers=sla_env["hdr_susp"])
    assert r_susp.status_code == 403

    r_viewer_ov = await client.get("/api/v1/sla/overview", headers=sla_env["hdr_viewer"])
    assert r_viewer_ov.status_code == 200

    r_viewer_cfg = await client.patch(
        "/api/v1/settings/sla",
        headers=sla_env["hdr_viewer"],
        json={"timezone": "America/New_York"},
    )
    assert r_viewer_cfg.status_code == 403

    # Invalid timezone rejected with HTTP 422
    r_bad_tz = await client.patch(
        "/api/v1/settings/sla",
        headers=sla_env["hdr_owner"],
        json={"timezone": "Mars/Olympus_Mons"},
    )
    assert r_bad_tz.status_code == 422

    # Invalid SLA threshold range & ordering rejected with HTTP 422
    r_bad_thresh = await client.patch(
        "/api/v1/settings/sla",
        headers=sla_env["hdr_owner"],
        json={"thresholds": {"warning_consumed_pct": 90, "urgent_consumed_pct": 85}},
    )
    assert r_bad_thresh.status_code == 422

    # Valid SLA config update with custom thresholds writes AuditLog and applies to Overview
    r_good_cfg = await client.patch(
        "/api/v1/settings/sla",
        headers=sla_env["hdr_owner"],
        json={
            "timezone": "America/New_York",
            "thresholds": {"warning_consumed_pct": 80, "urgent_consumed_pct": 95},
        },
    )
    assert r_good_cfg.status_code == 200
    assert r_good_cfg.json()["config"]["thresholds"]["warning_consumed_pct"] == 80
    assert r_good_cfg.json()["config"]["thresholds"]["urgent_consumed_pct"] == 95
    ov_custom = (await client.get("/api/v1/sla/overview", headers=sla_env["hdr_owner"])).json()
    assert ov_custom["policy"]["warning_consumed_pct"] == 80
    assert ov_custom["policy"]["urgent_consumed_pct"] == 95
    assert ov_custom["policy"]["warning_threshold_is_default"] is False
    async with session_factory() as db:
        audits = (
            await db.execute(
                select(AuditLog).where(AuditLog.action == "sla_policy_updated")
            )
        ).scalars().all()
        assert len(audits) >= 1


def test_configurable_sla_thresholds_and_milestone_independence():
    """Verify configurable warning/urgent thresholds apply independently to Response vs Resolution SLA."""
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    # Default validation check
    assert parse_and_validate_sla_thresholds(None) == (75, 90, True)
    with pytest.raises(ValueError):
        parse_and_validate_sla_thresholds({"warning_consumed_pct": 95, "urgent_consumed_pct": 90}, strict=True)

    sla_cfg_80_95 = {
        "configured": True,
        "timezone": "UTC",
        "working_schedule": "24x7 Continuous Tier-1 Operations",
        "pause_on_hold": True,
        "thresholds": {"warning_consumed_pct": 80, "urgent_consumed_pct": 95},
        "targets": {
            "major": {
                "response_value": 100,
                "response_unit": "Minutes",
                "resolution_value": 1000,
                "resolution_unit": "Minutes",
            }
        },
    }

    class DummyTicket:
        def __init__(self, **kw):
            self.activities = []
            for k, v in kw.items():
                setattr(self, k, v)

    # Response elapsed = 85m/100m = 85% consumed (>=80% warning, <95% urgent)
    # Resolution elapsed = 85m/1000m = 8.5% consumed (<80% normal)
    t_resp_warn_only = DummyTicket(
        id="t-indep",
        severity="major",
        status="open",
        created_at=now - timedelta(minutes=85),
        deadline=now + timedelta(minutes=915),
        first_response_at=None,
    )
    d = compute_ticket_sla_details(t_resp_warn_only, sla_config=sla_cfg_80_95, now=now)
    assert d["response_elapsed_pct"] == 85.0
    assert d["response_status"] == "approaching_breach"
    assert d["response_is_approaching_breach"] is True
    assert d["response_is_at_risk_urgent"] is False
    assert d["state"] == "within_sla"
    assert d["is_approaching_breach"] is False
    assert d["warning_consumed_pct"] == 80
    assert d["urgent_consumed_pct"] == 95


def test_alembic_025_upgrade_backfill_and_downgrade_isolated_sqlite(tmp_path):
    """Verify migration 025_sla_lifecycle_columns upgrade, reliable legacy backfill, no fabricated timestamps, and downgrade."""
    import os
    import sqlite3
    import subprocess
    import sys

    db_file = tmp_path / "test_mig_025.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.executescript(
            """
            CREATE TABLE alembic_version (version_num VARCHAR(64) NOT NULL PRIMARY KEY);
            INSERT INTO alembic_version (version_num) VALUES ('024_rca_version_history');
            CREATE TABLE organizations (id VARCHAR(36) PRIMARY KEY);
            CREATE TABLE users (id VARCHAR(36) PRIMARY KEY);
            CREATE TABLE projects (
                id VARCHAR(36) PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                organization_id VARCHAR(36) NOT NULL
            );
            CREATE TABLE tickets (
                id VARCHAR(36) PRIMARY KEY,
                ticket_number VARCHAR(50) NOT NULL UNIQUE,
                title VARCHAR(255) NOT NULL,
                severity VARCHAR(50) DEFAULT 'major',
                status VARCHAR(50) DEFAULT 'open',
                project_id VARCHAR(36) NOT NULL,
                deadline DATETIME,
                first_response_at DATETIME,
                created_at DATETIME NOT NULL,
                updated_at DATETIME
            );
            CREATE TABLE ticket_activities (
                id VARCHAR(36) PRIMARY KEY,
                ticket_id VARCHAR(36) NOT NULL,
                actor_id VARCHAR(36) NOT NULL,
                action VARCHAR(100) NOT NULL,
                created_at DATETIME NOT NULL
            );

            INSERT INTO organizations (id) VALUES ('org_leg');
            INSERT INTO users (id) VALUES ('usr_leg');
            INSERT INTO projects (id, name, organization_id) VALUES ('proj_leg', 'Legacy Proj', 'org_leg');

            -- Closed ticket WITH real closed activity -> resolved_at backfilled
            INSERT INTO tickets (id, ticket_number, title, status, project_id, created_at, updated_at)
            VALUES ('t_closed_act', 'LEG-1', 'Closed with activity', 'closed', 'proj_leg', '2026-10-01T10:00:00+00:00', '2026-10-05T12:00:00+00:00');
            INSERT INTO ticket_activities (id, ticket_id, actor_id, action, created_at)
            VALUES ('a1', 't_closed_act', 'usr_leg', 'closed', '2026-10-01T15:30:00+00:00');

            -- Closed ticket WITHOUT closed activity -> resolved_at MUST remain NULL (no fabrication from updated_at)
            INSERT INTO tickets (id, ticket_number, title, status, project_id, created_at, updated_at)
            VALUES ('t_closed_no_act', 'LEG-2', 'Closed without activity', 'closed', 'proj_leg', '2026-10-01T10:00:00+00:00', '2026-10-05T12:00:00+00:00');

            -- Ticket with 1 completed hold (30m) + currently on_hold since 14:00
            INSERT INTO tickets (id, ticket_number, title, status, project_id, created_at)
            VALUES ('t_hold_hist', 'LEG-3', 'Hold history', 'on_hold', 'proj_leg', '2026-10-01T10:00:00+00:00');
            INSERT INTO ticket_activities (id, ticket_id, actor_id, action, created_at)
            VALUES
                ('h1', 't_hold_hist', 'usr_leg', 'placed_on_hold', '2026-10-01T11:00:00+00:00'),
                ('h2', 't_hold_hist', 'usr_leg', 'resumed', '2026-10-01T11:30:00+00:00'),
                ('h3', 't_hold_hist', 'usr_leg', 'placed_on_hold', '2026-10-01T14:00:00+00:00');
            """
        )
        conn.commit()
    finally:
        conn.close()

    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    env["SYNC_DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    env.pop("DATABASE_URL_POOLED", None)

    up = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "025_sla_lifecycle_columns"], env=env, capture_output=True, text=True)
    assert up.returncode == 0, f"Alembic upgrade failed: {up.stderr}"

    conn = sqlite3.connect(str(db_file))
    try:
        t_cols = {r[1] for r in conn.execute("PRAGMA table_info(tickets)").fetchall()}
        assert {
            "response_deadline",
            "resolved_at",
            "paused_at",
            "total_paused_seconds",
            "sla_cycle_version",
            "sla_policy_snapshot",
        } <= t_cols
        p_cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
        assert "sla_policy_mode" in p_cols
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"project_sla_policies", "ticket_sla_alert_events"} <= tables

        # Verify project inherits workspace by default
        mode = conn.execute("SELECT sla_policy_mode FROM projects WHERE id='proj_leg'").fetchone()[0]
        assert mode == "inherit_workspace"

        # Verify honest backfill
        row1 = conn.execute(
            "SELECT resolved_at, response_deadline, sla_policy_snapshot, sla_cycle_version FROM tickets WHERE id='t_closed_act'"
        ).fetchone()
        assert row1[0] is not None and "2026-10-01" in str(row1[0]) and "15:30" in str(row1[0])
        assert row1[1] is None  # not fabricated
        assert row1[2] is None  # not fabricated
        assert row1[3] == 1

        row2 = conn.execute("SELECT resolved_at FROM tickets WHERE id='t_closed_no_act'").fetchone()
        assert row2[0] is None  # no closed activity -> stays NULL

        row3 = conn.execute("SELECT total_paused_seconds, paused_at FROM tickets WHERE id='t_hold_hist'").fetchone()
        assert row3[0] == 1800
        assert row3[1] is not None and "14:00" in str(row3[1])
    finally:
        conn.close()

    down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "024_rca_version_history"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert down.returncode == 0, f"Alembic downgrade failed: {down.stderr}"

    conn = sqlite3.connect(str(db_file))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "project_sla_policies" not in tables
        assert "ticket_sla_alert_events" not in tables
        t_cols = {r[1] for r in conn.execute("PRAGMA table_info(tickets)").fetchall()}
        assert "response_deadline" not in t_cols and "sla_policy_snapshot" not in t_cols
        p_cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
        assert "sla_policy_mode" not in p_cols
    finally:
        conn.close()


@pytest.mark.anyio
async def test_project_sla_policies_persistent_lifecycle_and_snapshot_preservation(sla_env):
    """
    Verify:
    - Existing/new projects inherit workspace policy by default
    - Owner & authorized Admin can configure project-specific SLA policy; Manager/Lead/Member/Viewer -> 403
    - Admin without restricted project access -> 404
    - Historical ticket deadlines & policy snapshots stay preserved after policy edits
    - Persistent response_deadline, paused_at, total_paused_seconds, resolved_at, sla_cycle_version across lifecycle
    """
    from backend.app.models import TicketSLAAlertEvent

    client = sla_env["client"]
    session_factory = sla_env["session_factory"]

    # Seed a Manager/Team Lead user and a Project Lead (already u_member_id on public/restricted)
    u_mgr_id = f"u_mgr_{uuid.uuid4().hex[:8]}"
    async with session_factory() as db:
        db.add(
            User(
                id=u_mgr_id,
                email="manager@sla1.com",
                hashed_password="pw",
                full_name="Org Manager",
                role="manager",
                is_active=True,
                email_verified=True,
                organization_id=sla_env["org1_id"],
                created_at=_utc_now(),
            )
        )
        db.add(Membership(user_id=u_mgr_id, organization_id=sla_env["org1_id"], role="manager", status="active"))
        await db.commit()
    hdr_mgr = {"Authorization": f"Bearer {create_access_token(u_mgr_id, role='manager', org_id=sla_env['org1_id'])}"}

    # 1. Default mode is inherit_workspace
    r_get_def = await client.get(f"/api/v1/projects/{sla_env['p_public_id']}/sla-policy", headers=sla_env["hdr_owner"])
    assert r_get_def.status_code == 200
    assert r_get_def.json()["sla_policy_mode"] == "inherit_workspace"
    assert r_get_def.json()["effective_policy_source"] == "workspace"

    # 2. Create ticket #1 inheriting workspace policy -> persists response_deadline & workspace snapshot
    r_t1 = await client.post(
        "/api/v1/tickets/",
        headers=sla_env["hdr_owner"],
        json={
            "title": "Workspace Inherited Ticket",
            "severity": "major",
            "project_id": sla_env["p_public_id"],
            "assignee_id": sla_env["u_member_id"],
        },
    )
    assert r_t1.status_code == 201
    t1 = r_t1.json()
    assert t1["response_deadline"] is not None
    assert t1["sla_cycle_version"] == 1
    assert t1["sla_summary"]["policy_source"] == "workspace"
    t1_orig_dl = _parse_dt(t1["deadline"])
    t1_orig_resp_dl = _parse_dt(t1["response_deadline"])

    # 3. Authorization enforcement on PUT /projects/{id}/sla-policy
    proj_payload = {
        "sla_policy_mode": "project_specific",
        "timezone": "UTC",
        "working_schedule": "24x7 Continuous Tier-1 Operations",
        "pause_on_hold": True,
        "thresholds": {"warning_consumed_pct": 80, "urgent_consumed_pct": 95},
        "targets": {
            "blocker": {"response_value": 10, "response_unit": "minutes", "resolution_value": 60, "resolution_unit": "minutes"},
            "critical": {"response_value": 15, "response_unit": "minutes", "resolution_value": 120, "resolution_unit": "minutes"},
            "major": {"response_value": 30, "response_unit": "minutes", "resolution_value": 180, "resolution_unit": "minutes"},
            "minor": {"response_value": 60, "response_unit": "minutes", "resolution_value": 360, "resolution_unit": "minutes"},
        },
    }
    # Viewer, Member/Project Lead, and Manager MUST receive 403
    for hdr in (sla_env["hdr_viewer"], sla_env["hdr_member"], hdr_mgr):
        r_denied = await client.put(
            f"/api/v1/projects/{sla_env['p_public_id']}/sla-policy",
            headers=hdr,
            json=proj_payload,
        )
        assert r_denied.status_code == 403

    # Admin NOT in restricted project receives 404 on restricted project SLA policy
    r_res_adm = await client.put(
        f"/api/v1/projects/{sla_env['p_restricted_id']}/sla-policy",
        headers=sla_env["hdr_admin"],
        json=proj_payload,
    )
    assert r_res_adm.status_code == 404

    # Authorized Admin updates public project SLA policy -> 200
    r_set_proj = await client.put(
        f"/api/v1/projects/{sla_env['p_public_id']}/sla-policy",
        headers=sla_env["hdr_admin"],
        json=proj_payload,
    )
    assert r_set_proj.status_code == 200
    assert r_set_proj.json()["sla_policy_mode"] == "project_specific"
    assert r_set_proj.json()["effective_policy_source"] == "project"

    # 4. Ticket #1 keeps original workspace snapshot & deadlines!
    r_t1_after = await client.get(f"/api/v1/tickets/{t1['id']}", headers=sla_env["hdr_owner"])
    assert r_t1_after.status_code == 200
    assert _parse_dt(r_t1_after.json()["deadline"]) == t1_orig_dl
    assert _parse_dt(r_t1_after.json()["response_deadline"]) == t1_orig_resp_dl
    assert r_t1_after.json()["sla_summary"]["policy_source"] == "workspace"
    assert r_t1_after.json()["sla_summary"]["warning_consumed_pct"] == 75

    # 5. Ticket #2 created AFTER project override uses project targets (major = 30m resp / 180m res, 80%/95% thresholds)
    r_t2 = await client.post(
        "/api/v1/tickets/",
        headers=sla_env["hdr_owner"],
        json={
            "title": "Project Override Ticket",
            "severity": "major",
            "project_id": sla_env["p_public_id"],
            "assignee_id": sla_env["u_member_id"],
        },
    )
    assert r_t2.status_code == 201
    t2 = r_t2.json()
    assert t2["sla_summary"]["policy_source"] == "project"
    assert t2["sla_summary"]["response_target_minutes"] == 30
    assert t2["sla_summary"]["resolution_target_minutes"] == 180
    assert t2["sla_summary"]["warning_consumed_pct"] == 80
    assert t2["sla_summary"]["urgent_consumed_pct"] == 95

    # 6. Persistent accept -> start-work -> first response -> hold -> resume -> close -> reopen lifecycle on t2
    r_acc = await client.post(f"/api/v1/tickets/{t2['id']}/accept", headers=sla_env["hdr_member"])
    assert r_acc.status_code == 200
    assert r_acc.json()["status"] == "open"
    assert r_acc.json()["first_response_at"] is None

    r_sw = await client.post(f"/api/v1/tickets/{t2['id']}/start-work", headers=sla_env["hdr_member"])
    assert r_sw.status_code == 200
    assert r_sw.json()["status"] == "in_progress"
    assert r_sw.json()["work_started_at"] is not None

    r_fr = await client.post(
        f"/api/v1/tickets/{t2['id']}/comments",
        headers=sla_env["hdr_member"],
        json={"content": "Public responder triage message."},
    )
    assert r_fr.status_code == 201
    r_t2_after_fr = await client.get(f"/api/v1/tickets/{t2['id']}", headers=sla_env["hdr_member"])
    assert r_t2_after_fr.json()["first_response_at"] is not None

    r_hold = await client.post(f"/api/v1/tickets/{t2['id']}/hold", headers=sla_env["hdr_member"], json={"reason": "Pause"})
    assert r_hold.status_code == 200
    assert r_hold.json()["paused_at"] is not None
    assert r_hold.json()["first_response_at"] is not None

    async with session_factory() as db:
        t2_row = (await db.execute(select(Ticket).where(Ticket.id == t2["id"]))).scalar_one()
        t2_row.paused_at = _utc_now() - timedelta(minutes=15)
        await db.commit()

    r_res = await client.post(f"/api/v1/tickets/{t2['id']}/resume", headers=sla_env["hdr_member"])
    assert r_res.status_code == 200
    assert r_res.json()["paused_at"] is None
    assert r_res.json()["total_paused_seconds"] >= 850
    assert r_res.json()["sla_cycle_version"] == 1

    r_pass = await client.post(
        f"/api/v1/tickets/{t2['id']}/pass",
        headers=sla_env["hdr_member"],
        json={"to_user_id": sla_env["u_owner_id"], "message": "Passing to owner for verification."},
    )
    assert r_pass.status_code == 200

    r_owner_acc = await client.post(f"/api/v1/tickets/{t2['id']}/accept", headers=sla_env["hdr_owner"])
    assert r_owner_acc.status_code == 200

    r_close = await client.post(f"/api/v1/tickets/{t2['id']}/close", headers=sla_env["hdr_owner"], json={"resolution_summary": "Fixed"})
    assert r_close.status_code == 200
    assert r_close.json()["resolved_at"] is not None

    r_reopen = await client.post(f"/api/v1/tickets/{t2['id']}/reopen", headers=sla_env["hdr_owner"], json={"reason": "Re-test"})
    assert r_reopen.status_code == 200
    assert r_reopen.json()["resolved_at"] is None
    assert r_reopen.json()["sla_cycle_version"] == 2

    # Manual deadline change increments cycle cleanly
    new_dl = (_utc_now() + timedelta(hours=10)).isoformat()
    r_dl = await client.patch(
        f"/api/v1/tickets/{t2['id']}/deadline",
        headers=sla_env["hdr_owner"],
        json={"deadline": new_dl, "reason": "Customer agreed extension"},
    )
    assert r_dl.status_code == 200
    assert r_dl.json()["sla_cycle_version"] == 3


@pytest.mark.anyio
async def test_atomic_dedup_rollback_stale_suppression_and_fair_bounded_eval(sla_env):
    """
    Verify:
    - Transactional rollback when notification persistence fails leaves 0 alert event rows
    - Stale lower-level warnings do not fire once breach is reached
    - Legacy pre-025 notifications on cycle 1 are not replayed
    - Bounded round-robin evaluation gives fair progress across organizations when truncated
    - Manual POST /sla/evaluate-alerts strictly scopes to requesting Admin's accessible projects
    """
    from backend.app.models import TicketSLAAlertEvent

    client = sla_env["client"]
    session_factory = sla_env["session_factory"]
    now = _utc_now()

    t_rollback_id = f"t_rb_{uuid.uuid4().hex[:8]}"
    t_stale_id = f"t_st_{uuid.uuid4().hex[:8]}"
    t_legacy_id = f"t_lg_{uuid.uuid4().hex[:8]}"
    t_res_id = f"t_rs_{uuid.uuid4().hex[:8]}"

    async with session_factory() as db:
        db.add_all(
            [
                # Breached resolution ticket for rollback & atomic claim test
                Ticket(
                    id=t_rollback_id,
                    ticket_number="DED-1",
                    title="Rollback Test",
                    severity="blocker",
                    status="wip",
                    project_id=sla_env["p_public_id"],
                    assignee_id=sla_env["u_member_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=5),
                    deadline=now - timedelta(minutes=15),
                    first_response_at=now - timedelta(hours=4, minutes=50),
                ),
                # Ticket already breached resolution -> only breach fires, never stale warning/urgent
                Ticket(
                    id=t_stale_id,
                    ticket_number="DED-2",
                    title="Stale Warning Check",
                    severity="blocker",
                    status="wip",
                    project_id=sla_env["p_public_id"],
                    assignee_id=sla_env["u_member_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=5),
                    deadline=now - timedelta(minutes=5),
                    first_response_at=now - timedelta(hours=4, minutes=50),
                ),
                # Legacy cycle-1 ticket with pre-existing sla_warning notification -> no duplicate warning replay
                Ticket(
                    id=t_legacy_id,
                    ticket_number="DED-3",
                    title="Legacy Alert Compat",
                    severity="critical",
                    status="wip",
                    project_id=sla_env["p_public_id"],
                    assignee_id=sla_env["u_member_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=7),
                    deadline=now + timedelta(minutes=60),
                    first_response_at=now - timedelta(hours=6, minutes=45),
                ),
                # Restricted project breached ticket -> Admin manual /evaluate-alerts must skip it
                Ticket(
                    id=t_res_id,
                    ticket_number="SEC-BR-1",
                    title="Restricted Breach",
                    severity="blocker",
                    status="wip",
                    project_id=sla_env["p_restricted_id"],
                    assignee_id=sla_env["u_member_id"],
                    reporter_id=sla_env["u_owner_id"],
                    created_at=now - timedelta(hours=5),
                    deadline=now - timedelta(minutes=10),
                    first_response_at=now - timedelta(hours=4, minutes=55),
                ),
                # Second organization tickets for fair round-robin verification
                Ticket(
                    id=f"t_o2_a_{uuid.uuid4().hex[:6]}",
                    ticket_number="O2-1",
                    title="Org2 Breach A",
                    severity="blocker",
                    status="open",
                    project_id=sla_env["p_org2_id"],
                    reporter_id=sla_env["u_org2_id"],
                    created_at=now - timedelta(hours=5),
                    deadline=now - timedelta(minutes=5),
                ),
                Ticket(
                    id=f"t_o2_b_{uuid.uuid4().hex[:6]}",
                    ticket_number="O2-2",
                    title="Org2 Breach B",
                    severity="blocker",
                    status="open",
                    project_id=sla_env["p_org2_id"],
                    reporter_id=sla_env["u_org2_id"],
                    created_at=now - timedelta(hours=4),
                    deadline=now - timedelta(minutes=5),
                ),
            ]
        )
        # Seed legacy notifications for t_legacy_id cycle 1
        for uid in (sla_env["u_member_id"], sla_env["u_owner_id"]):
            db.add(
                Notification(
                    id=str(uuid.uuid4()),
                    user_id=uid,
                    organization_id=sla_env["org1_id"],
                    type="sla_warning",
                    title="SLA Resolution Urgent: DED-3",
                    body="Already notified before 025",
                    target_id=t_legacy_id,
                    target_type="ticket",
                    created_at=now - timedelta(minutes=2),
                )
            )
        await db.commit()

        # 1. Failed notification hook MUST rollback claimed TicketSLAAlertEvent rows cleanly
        def _boom(_db, _recipients):
            raise RuntimeError("Simulated notification persistence failure")

        t_rb = (await db.execute(select(Ticket).where(Ticket.id == t_rollback_id))).scalar_one()
        ws1 = (await db.execute(select(WorkspaceSetting).where(WorkspaceSetting.organization_id == sla_env["org1_id"]))).scalar_one()
        fail_res = await evaluate_and_dispatch_sla_alerts(
            db, [t_rb], sla_env["org1_id"], workspace_setting=ws1, now=now, notification_hook=_boom
        )
        assert fail_res["breaches_sent"] == 0
        evs_after_fail = (
            await db.execute(select(TicketSLAAlertEvent).where(TicketSLAAlertEvent.ticket_id == t_rollback_id))
        ).scalars().all()
        assert len(evs_after_fail) == 0

        # 2. Retry succeeds cleanly and claims exactly 1 event row (breach only, never stale warning/urgent)
        ok_res = await evaluate_and_dispatch_sla_alerts(db, [t_rb], sla_env["org1_id"], workspace_setting=ws1, now=now)
        assert ok_res["breaches_sent"] >= 1
        assert ok_res["warnings_sent"] == 0
        assert ok_res["urgent_sent"] == 0

        # Duplicate retry in same cycle is blocked atomically
        dup_res = await evaluate_and_dispatch_sla_alerts(db, [t_rb], sla_env["org1_id"], workspace_setting=ws1, now=now)
        assert dup_res == {"warnings_sent": 0, "urgent_sent": 0, "breaches_sent": 0}

        evs_t_rb = (
            await db.execute(select(TicketSLAAlertEvent).where(TicketSLAAlertEvent.ticket_id == t_rollback_id))
        ).scalars().all()
        assert len(evs_t_rb) == 1
        assert evs_t_rb[0].milestone == "resolution" and evs_t_rb[0].alert_level == "breach"

        # 3. Legacy DED-3 does not replay already-notified urgent/warning
        t_leg = (await db.execute(select(Ticket).where(Ticket.id == t_legacy_id))).scalar_one()
        leg_res = await evaluate_and_dispatch_sla_alerts(db, [t_leg], sla_env["org1_id"], workspace_setting=ws1, now=now)
        assert leg_res == {"warnings_sent": 0, "urgent_sent": 0, "breaches_sent": 0}

    # 4. Manual POST /sla/evaluate-alerts as Admin evaluates ONLY accessible projects (skips SEC-BR-1)
    r_adm_eval = await client.post("/api/v1/sla/evaluate-alerts", headers=sla_env["hdr_admin"])
    assert r_adm_eval.status_code == 200
    async with session_factory() as db:
        sec_evs = (
            await db.execute(select(TicketSLAAlertEvent).where(TicketSLAAlertEvent.ticket_id == t_res_id))
        ).scalars().all()
        assert len(sec_evs) == 0

    # 5. Fair round-robin bounded evaluation across org1 & org2 with tiny budget=2 (batch_size=1, max_batches=2)
    fair_res = await run_bounded_sla_evaluation(
        session_factory=session_factory,
        batch_size=1,
        max_batches=2,
        now=now,
    )
    assert fair_res["organizations_evaluated"] == 2
    assert fair_res["tickets_scanned"] == 2
    assert fair_res["errors"] == 0

