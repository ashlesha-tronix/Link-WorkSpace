"""
Isolated Backend Regression Tests for BUG-009:
Restricted/private project visibility normalization, All Projects & dashboard counts,
RBAC & owner governance, cross-org isolation, related resource filtering, /users/me queue,
and immediate membership grant/revocation with WebSocket signals.

Uses in-memory SQLite (sqlite+aiosqlite:///:memory:) and mocked WS broadcasts.
Never touches the shared Neon PostgreSQL database.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.app.core.security import create_access_token, get_password_hash
from backend.app.core.websockets import ws_manager
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import (
    Discussion,
    Membership,
    Organization,
    Project,
    ProjectMember,
    RCARecord,
    Task,
    Ticket,
    User,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def bug009_env():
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
        org_a = Organization(id="org_a", name="Alpha Org", slug="alpha-org", created_at=now, updated_at=now)
        org_b = Organization(id="org_b", name="Beta Org", slug="beta-org", created_at=now, updated_at=now)
        db.add_all([org_a, org_b])
        await db.flush()

        users = [
            User(
                id="u_owner",
                email="owner@alpha.example.com",
                hashed_password=pw_hash,
                full_name="Owner User",
                role="owner",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_admin",
                email="admin@alpha.example.com",
                hashed_password=pw_hash,
                full_name="Admin User",
                role="admin",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_lead",
                email="lead@alpha.example.com",
                hashed_password=pw_hash,
                full_name="Team Lead User",
                role="lead",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_manager",
                email="manager@alpha.example.com",
                hashed_password=pw_hash,
                full_name="Manager User",
                role="manager",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_alloc",
                email="alloc@alpha.example.com",
                hashed_password=pw_hash,
                full_name="Allocated Member",
                role="member",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_nonmember",
                email="nonmember@alpha.example.com",
                hashed_password=pw_hash,
                full_name="NonMember User",
                role="member",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_viewer",
                email="viewer@alpha.example.com",
                hashed_password=pw_hash,
                full_name="Viewer User",
                role="viewer",
                is_active=True,
                email_verified=True,
                onboarding_completed=True,
                organization_id="org_a",
                created_at=now,
            ),
            User(
                id="u_orgb",
                email="user@beta.example.com",
                hashed_password=pw_hash,
                full_name="Beta User",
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
            Membership(id="mem_owner", user_id="u_owner", organization_id="org_a", role="owner", status="active", joined_at=now),
            Membership(id="mem_admin", user_id="u_admin", organization_id="org_a", role="admin", status="active", joined_at=now),
            Membership(id="mem_lead", user_id="u_lead", organization_id="org_a", role="lead", status="active", joined_at=now),
            Membership(id="mem_manager", user_id="u_manager", organization_id="org_a", role="manager", status="active", joined_at=now),
            Membership(id="mem_alloc", user_id="u_alloc", organization_id="org_a", role="member", status="active", joined_at=now),
            Membership(id="mem_nonmember", user_id="u_nonmember", organization_id="org_a", role="member", status="active", joined_at=now),
            Membership(id="mem_viewer", user_id="u_viewer", organization_id="org_a", role="viewer", status="active", joined_at=now),
            Membership(id="mem_orgb", user_id="u_orgb", organization_id="org_b", role="owner", status="active", joined_at=now),
        ])
        await db.flush()

        # Public project + two restricted projects: one canonical 'restricted', one legacy/mixed 'Private '
        proj_pub = Project(
            id="proj_pub",
            name="Workspace Public App",
            key="PUB",
            status="active",
            visibility="organization",
            lead_id="u_owner",
            organization_id="org_a",
            created_at=now,
            updated_at=now,
        )
        proj_res = Project(
            id="proj_res",
            name="Restricted Core Vault",
            key="RES",
            status="active",
            visibility="restricted",
            lead_id="u_owner",
            organization_id="org_a",
            created_at=now,
            updated_at=now,
        )
        proj_priv_legacy = Project(
            id="proj_priv",
            name="Legacy Private Ops",
            key="PRV",
            status="active",
            visibility="Private ",
            lead_id="u_owner",
            organization_id="org_a",
            created_at=now,
            updated_at=now,
        )
        db.add_all([proj_pub, proj_res, proj_priv_legacy])
        await db.flush()

        db.add_all([
            ProjectMember(id="pm_res_alloc", project_id="proj_res", user_id="u_alloc", role="member", created_at=now),
            ProjectMember(id="pm_priv_alloc", project_id="proj_priv", user_id="u_alloc", role="member", created_at=now),
        ])
        await db.flush()

        task_pub = Task(
            id="task_pub",
            task_number="TSK-PUB-1",
            title="Public UI Task",
            status="todo",
            priority="medium",
            project_id="proj_pub",
            assignee_id="u_nonmember",
            reporter_id="u_owner",
            organization_id="org_a",
            created_at=now,
        )
        task_res = Task(
            id="task_res",
            task_number="TSK-RES-1",
            title="Vault Key Rotation",
            status="in_progress",
            priority="high",
            project_id="proj_res",
            assignee_id="u_alloc",
            reporter_id="u_owner",
            organization_id="org_a",
            created_at=now,
        )
        task_priv = Task(
            id="task_priv",
            task_number="TSK-PRV-1",
            title="Private Audit Prep",
            status="todo",
            priority="high",
            project_id="proj_priv",
            assignee_id="u_alloc",
            reporter_id="u_owner",
            organization_id="org_a",
            created_at=now,
        )
        db.add_all([task_pub, task_res, task_priv])
        await db.flush()

        tkt_pub = Ticket(
            id="tkt_pub",
            ticket_number="TKT-PUB-1",
            title="Public Login Bug",
            severity="major",
            status="open",
            project_id="proj_pub",
            reporter_id="u_nonmember",
            assignee_id="u_nonmember",
            created_at=now,
        )
        tkt_res = Ticket(
            id="tkt_res",
            ticket_number="TKT-RES-1",
            title="Restricted Vault Incident",
            severity="critical",
            status="open",
            project_id="proj_res",
            reporter_id="u_owner",
            assignee_id="u_alloc",
            created_at=now,
        )
        tkt_priv = Ticket(
            id="tkt_priv",
            ticket_number="TKT-PRV-1",
            title="Legacy Private Breach",
            severity="blocker",
            status="open",
            project_id="proj_priv",
            reporter_id="u_owner",
            assignee_id="u_alloc",
            created_at=now,
        )
        db.add_all([tkt_pub, tkt_res, tkt_priv])
        await db.flush()

        db.add_all([
            Discussion(
                id="disc_res",
                title="Confidential Security Thread",
                content="Private key details",
                project_id="proj_res",
                author_id="u_owner",
                created_at=now,
            ),
            RCARecord(
                id="rca_res",
                ticket_id="tkt_res",
                organization_id="org_a",
                author_id="u_alloc",
                title="Restricted RCA Draft",
                severity="critical",
                root_cause="Restricted root cause",
                immediate_mitigation="Rotated key",
                status="draft",
                created_at=now,
                updated_at=now,
            ),
        ])
        await db.commit()

    def make_headers(uid: str, role: str, org_id: str, email: str):
        tok = create_access_token(subject=uid, role=role, org_id=org_id, email=email)
        return {"Authorization": f"Bearer {tok}"}

    headers = {
        "owner": make_headers("u_owner", "owner", "org_a", "owner@alpha.example.com"),
        "admin": make_headers("u_admin", "admin", "org_a", "admin@alpha.example.com"),
        "lead": make_headers("u_lead", "lead", "org_a", "lead@alpha.example.com"),
        "manager": make_headers("u_manager", "manager", "org_a", "manager@alpha.example.com"),
        "alloc": make_headers("u_alloc", "member", "org_a", "alloc@alpha.example.com"),
        "nonmember": make_headers("u_nonmember", "member", "org_a", "nonmember@alpha.example.com"),
        "viewer": make_headers("u_viewer", "viewer", "org_a", "viewer@alpha.example.com"),
        "orgb": make_headers("u_orgb", "owner", "org_b", "user@beta.example.com"),
    }

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield {"client": client, "headers": headers, "db_factory": session_factory}
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.anyio
async def test_visibility_normalization_and_validation(bug009_env):
    client = bug009_env["client"]
    h = bug009_env["headers"]

    # Creating with 'private' or mixed-case 'Restricted' normalizes cleanly to 'restricted'
    r_priv = await client.post(
        "/api/v1/projects",
        headers=h["owner"],
        json={"name": "Created Private", "key": "CPR", "visibility": "private"},
    )
    assert r_priv.status_code in (200, 201), r_priv.text
    assert r_priv.json()["visibility"] == "restricted"

    # Non-member & unallocated Team Lead cannot see the newly created 'private' project
    for role_key in ("nonmember", "lead"):
        r_hidden_list = await client.get("/api/v1/projects", headers=h[role_key])
        assert r_hidden_list.status_code == 200
        assert [p["id"] for p in r_hidden_list.json()] == ["proj_pub"]

    # Invalid visibility strings are rejected instead of falling through as open projects
    r_invalid = await client.post(
        "/api/v1/projects",
        headers=h["owner"],
        json={"name": "Bad Vis", "key": "BAD", "visibility": "secret_unrecognized"},
    )
    assert r_invalid.status_code == 422


@pytest.mark.anyio
async def test_restricted_access_across_roles_counts_metrics_and_cross_org(bug009_env):
    client = bug009_env["client"]
    h = bug009_env["headers"]

    # 1. Allocated member & Organization Owner see all 3 projects and metrics
    for allowed_role in ("alloc", "owner"):
        r_proj = await client.get("/api/v1/projects", headers=h[allowed_role])
        assert r_proj.status_code == 200
        assert {p["id"] for p in r_proj.json()} == {"proj_pub", "proj_res", "proj_priv"}

        r_scope_res = await client.get("/api/v1/projects?scope=restricted", headers=h[allowed_role])
        assert r_scope_res.status_code == 200
        assert {p["id"] for p in r_scope_res.json()} == {"proj_res", "proj_priv"}

        r_dash = await client.get("/api/v1/dashboard/metrics", headers=h[allowed_role])
        assert r_dash.status_code == 200
        assert r_dash.json()["total_projects"] == 3
        assert r_dash.json()["total_tasks"] == 3

    # 2. Non-member, non-member Team Lead, non-member Admin, and non-member Manager only see public project & public counts
    for restricted_role in ("nonmember", "lead", "admin", "manager"):
        r_proj = await client.get("/api/v1/projects", headers=h[restricted_role])
        assert r_proj.status_code == 200
        assert [p["id"] for p in r_proj.json()] == ["proj_pub"]

        r_scope_res = await client.get("/api/v1/projects?scope=restricted", headers=h[restricted_role])
        assert r_scope_res.status_code == 200
        assert r_scope_res.json() == []

        r_dash = await client.get("/api/v1/dashboard/metrics", headers=h[restricted_role])
        assert r_dash.status_code == 200
        assert r_dash.json()["total_projects"] == 1
        assert r_dash.json()["total_tasks"] == 1

        r_filters = await client.get("/api/v1/dashboard/filters", headers=h[restricted_role])
        assert r_filters.status_code == 200
        assert [p["id"] for p in r_filters.json()["projects"]] == ["proj_pub"]

        r_progress = await client.get("/api/v1/dashboard/project-progress", headers=h[restricted_role])
        assert r_progress.status_code == 200
        assert [p["id"] for p in r_progress.json()] == ["proj_pub"]

        # Direct API access to restricted and legacy 'Private ' projects is denied with 404
        for sec_pid in ("proj_res", "proj_priv"):
            assert (await client.get(f"/api/v1/projects/{sec_pid}", headers=h[restricted_role])).status_code == 404
            assert (await client.get(f"/api/v1/projects/{sec_pid}/overview", headers=h[restricted_role])).status_code == 404

        # Related resources, search & analytics exclude restricted/legacy-private projects
        r_tasks = await client.get("/api/v1/tasks?page_size=50", headers=h[restricted_role])
        assert r_tasks.status_code == 200
        assert [t["id"] for t in r_tasks.json()["items"]] == ["task_pub"]

        r_tickets = await client.get("/api/v1/tickets", headers=h[restricted_role])
        assert r_tickets.status_code == 200
        assert [t["id"] for t in r_tickets.json()] == ["tkt_pub"]

        r_search = await client.get("/api/v1/search?q=Private", headers=h[restricted_role])
        assert r_search.status_code == 200
        assert r_search.json()["total_matches"] == 0

        r_disc = await client.get("/api/v1/discussions", headers=h[restricted_role])
        assert r_disc.status_code == 200
        assert r_disc.json() == []

        r_an_sum = await client.get("/api/v1/analytics/summary", headers=h[restricted_role])
        assert r_an_sum.status_code == 200
        assert r_an_sum.json()["total_projects"] == 1
        assert r_an_sum.json()["total_tickets"] == 1

        r_an_dash = await client.get("/api/v1/analytics/dashboard?time_horizon=30d", headers=h[restricted_role])
        assert r_an_dash.status_code == 200
        assert r_an_dash.json()["kpis"]["total_tickets"] == 1

        # Task-project mismatch leak prevention during ticket creation
        r_create_leak = await client.post(
            "/api/v1/tickets",
            headers=h[restricted_role],
            json={
                "title": "Probe Restricted Task",
                "severity": "major",
                "project_id": "proj_pub",
                "task_id": "task_res",
            },
        )
        assert r_create_leak.status_code == 404

    # 3. Cross-organization isolation: Org B owner cannot see any Org A project
    r_orgb = await client.get("/api/v1/projects", headers=h["orgb"])
    assert r_orgb.status_code == 200
    assert r_orgb.json() == []
    assert (await client.get("/api/v1/projects/proj_pub", headers=h["orgb"])).status_code == 404
    assert (await client.get("/api/v1/projects/proj_res", headers=h["orgb"])).status_code == 404


@pytest.mark.anyio
async def test_membership_add_remove_and_visibility_change_revokes_access_and_me_queue(bug009_env, monkeypatch):
    client = bug009_env["client"]
    h = bug009_env["headers"]

    ws_user_events = []
    ws_org_events = []

    async def fake_broadcast_to_users(org_id, user_ids, event_name, payload):
        ws_user_events.append((org_id, set(user_ids), event_name, payload))

    async def fake_broadcast(org_id, event_name, payload):
        ws_org_events.append((org_id, event_name, payload))

    monkeypatch.setattr(ws_manager, "broadcast_to_users", fake_broadcast_to_users)
    monkeypatch.setattr(ws_manager, "broadcast", fake_broadcast)

    # Confirm allocated user sees restricted ticket, task & RCA in /users/me initially
    r_me_before = await client.get("/api/v1/users/me", headers=h["alloc"])
    assert r_me_before.status_code == 200
    me_before = r_me_before.json()
    assert me_before["active_queue"]["open_tickets_count"] == 2
    assert me_before["active_queue"]["tasks_count"] == 2
    assert me_before["active_queue"]["rcas_count"] == 1
    assert any(item["id"] == "tkt_res" for item in me_before["active_queue"]["top_items"])

    # Remove allocated member from proj_res and proj_priv
    r_remove_res = await client.delete("/api/v1/projects/proj_res/members/pm_res_alloc", headers=h["owner"])
    assert r_remove_res.status_code == 200
    assert any(
        ev[1] == {"u_alloc"} and ev[2] == "project_access_changed" and ev[3]["project_id"] == "proj_res"
        for ev in ws_user_events
    )

    # Immediate revocation: proj_res gone from list, metrics, tickets, tasks, and /users/me!
    r_list_after = await client.get("/api/v1/projects", headers=h["alloc"])
    assert {p["id"] for p in r_list_after.json()} == {"proj_pub", "proj_priv"}
    assert (await client.get("/api/v1/projects/proj_res", headers=h["alloc"])).status_code == 404
    assert (await client.get("/api/v1/tickets/tkt_res", headers=h["alloc"])).status_code == 404
    assert (await client.get("/api/v1/tasks/task_res", headers=h["alloc"])).status_code == 404

    r_me_after = await client.get("/api/v1/users/me", headers=h["alloc"])
    assert r_me_after.status_code == 200
    me_after = r_me_after.json()
    assert me_after["active_queue"]["open_tickets_count"] == 1
    assert me_after["active_queue"]["tasks_count"] == 1
    assert me_after["active_queue"]["rcas_count"] == 0
    assert all(item["id"] != "tkt_res" for item in me_after["active_queue"]["top_items"])

    # Re-add nonmember to proj_res: immediately grants access and emits project_access_changed
    ws_user_events.clear()
    r_add = await client.post(
        "/api/v1/projects/proj_res/members",
        headers=h["owner"],
        json={"user_id": "u_nonmember", "role": "member"},
    )
    assert r_add.status_code in (200, 201), r_add.text
    assert any(
        ev[1] == {"u_nonmember"} and ev[2] == "project_access_changed" and ev[3]["project_id"] == "proj_res"
        for ev in ws_user_events
    )
    assert (await client.get("/api/v1/projects/proj_res", headers=h["nonmember"])).status_code == 200

    # Restrict proj_pub (organization -> restricted) and confirm nonmember loses access + empty org WS signal
    ws_org_events.clear()
    r_restrict = await client.patch(
        "/api/v1/projects/proj_pub",
        headers=h["owner"],
        json={"visibility": "restricted"},
    )
    assert r_restrict.status_code == 200
    assert r_restrict.json()["visibility"] == "restricted"
    assert ("org_a", "project_access_changed", {}) in ws_org_events
    assert (await client.get("/api/v1/projects/proj_pub", headers=h["nonmember"])).status_code == 404


@pytest.mark.anyio
async def test_bug010_creator_auto_membership_and_revocation(bug009_env):
    client = bug009_env["client"]
    h = bug009_env["headers"]

    # 1. Org Team Lead creates a restricted project with a DIFFERENT Project Lead (u_owner)
    #    and another contributor (u_alloc), without listing themselves.
    r_res = await client.post(
        "/api/v1/projects",
        headers=h["lead"],
        json={
            "name": "Lead Created Restricted",
            "key": "LCR",
            "visibility": "restricted",
            "lead_id": "u_owner",
            "contributor_ids": ["u_alloc"],
        },
    )
    assert r_res.status_code in (200, 201), r_res.text
    res_proj = r_res.json()
    assert res_proj["lead_id"] == "u_owner"
    members_by_uid = {m["user_id"]: m for m in res_proj["members"]}
    assert set(members_by_uid.keys()) == {"u_owner", "u_alloc", "u_lead"}
    assert members_by_uid["u_owner"]["role"] == "owner"
    assert members_by_uid["u_alloc"]["role"] == "developer"
    # Creator receives contributor role without unnecessary escalation to project owner/lead
    assert members_by_uid["u_lead"]["role"] == "developer"

    # Creator immediately sees and accesses the restricted project
    assert (await client.get(f"/api/v1/projects/{res_proj['id']}", headers=h["lead"])).status_code == 200

    # 2. Removing creator membership revokes restricted access (no permanent creator bypass)
    creator_member_id = members_by_uid["u_lead"]["id"]
    r_rm = await client.delete(
        f"/api/v1/projects/{res_proj['id']}/members/{creator_member_id}",
        headers=h["owner"],
    )
    assert r_rm.status_code == 200
    assert (await client.get(f"/api/v1/projects/{res_proj['id']}", headers=h["lead"])).status_code == 404

    # 3. Org Admin creating an org-visible project with u_lead as Project Lead gets 'admin' without duplicates
    r_org = await client.post(
        "/api/v1/projects",
        headers=h["admin"],
        json={
            "name": "Admin Created Open",
            "key": "ACO",
            "visibility": "organization",
            "lead_id": "u_lead",
            "contributor_ids": ["u_admin", "u_alloc"],
        },
    )
    assert r_org.status_code in (200, 201), r_org.text
    org_proj = r_org.json()
    assert len(org_proj["members"]) == 3
    org_members_by_uid = {m["user_id"]: m for m in org_proj["members"]}
    assert set(org_members_by_uid.keys()) == {"u_lead", "u_admin", "u_alloc"}
    assert org_members_by_uid["u_lead"]["role"] == "owner"


@pytest.mark.anyio
async def test_bug007_custom_ticket_completion_period(bug009_env):
    client = bug009_env["client"]
    h = bug009_env["headers"]

    custom_dl = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0)

    # 1. Authorized regular member creates a ticket with a custom completion deadline
    r_custom = await client.post(
        "/api/v1/tickets",
        headers=h["alloc"],
        json={
            "title": "Member custom completion window",
            "severity": "major",
            "project_id": "proj_pub",
            "assignee_id": "u_owner",
            "deadline": custom_dl.isoformat(),
        },
    )
    assert r_custom.status_code in (200, 201), r_custom.text
    created = r_custom.json()
    assert datetime.fromisoformat(created["deadline"].replace("Z", "+00:00")) == custom_dl
    assert created["ack_status"] == "pending"
    assert created["sla_summary"]["resolution_deadline"] is not None

    # Persisted on GET /tickets/{id}
    r_get = await client.get(f"/api/v1/tickets/{created['id']}", headers=h["alloc"])
    assert r_get.status_code == 200
    assert (
        datetime.fromisoformat(r_get.json()["deadline"].replace("Z", "+00:00")).replace(tzinfo=None)
        == custom_dl.replace(tzinfo=None)
    )

    # 2. Past completion deadline rejected with 422
    past_dl = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0)
    r_past = await client.post(
        "/api/v1/tickets",
        headers=h["alloc"],
        json={
            "title": "Past deadline invalid",
            "severity": "major",
            "project_id": "proj_pub",
            "deadline": past_dl.isoformat(),
        },
    )
    assert r_past.status_code == 422

    # 3. Leaving deadline omitted preserves SLA policy default target
    r_default = await client.post(
        "/api/v1/tickets",
        headers=h["alloc"],
        json={
            "title": "Default SLA resolution window",
            "severity": "critical",
            "project_id": "proj_pub",
        },
    )
    assert r_default.status_code in (200, 201), r_default.text
    assert r_default.json()["deadline"] is not None

    # 4. Read-only Viewer cannot create tickets or set deadlines, and member cannot alter workspace SLA config
    r_viewer = await client.post(
        "/api/v1/tickets",
        headers=h["viewer"],
        json={
            "title": "Viewer blocked",
            "severity": "minor",
            "project_id": "proj_pub",
            "deadline": custom_dl.isoformat(),
        },
    )
    assert r_viewer.status_code == 403

    r_sla_cfg = await client.patch(
        "/api/v1/settings/sla",
        headers=h["alloc"],
        json={"targets": {}},
    )
    assert r_sla_cfg.status_code == 403
