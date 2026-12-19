"""
Isolated BUG-012 Attachment Provenance & Confidentiality Hardening regression tests.

Covers:
1. Abandoned internal note / comment composer uploads (`pending_comment`) remain private
   to the uploader and never leak into tickets, Central Files, stats, search, or WebSockets.
2. Public & internal ticket comment submissions atomically transition `pending_comment`
   to `ticket_comment_public` / `ticket_comment_internal`, preserving internal confidentiality.
3. Unauthorized cross-user, cross-ticket, cross-org, or already-linked attachment linking
   fails with 400 (`invalid_attachments`), including on handoffs (`/pass` & `/reassign`).
4. Discussion composer uploads (`pending_discussion`) remain private until post/reply commit,
   and discussion deletion cleans up abandoned pending uploads and S3 objects.
5. Ambiguous `legacy_unverified` records remain protected across ticket APIs, Central Files,
   search, preview, download, and deletion.
6. Direct ticket attachments (`ticket_direct`) preserve existing upload/preview/download/delete.
7. Alembic migration 035 upgrade, provenance backfill, ON DELETE CASCADE behavior under
   `PRAGMA foreign_keys=ON`, PostgreSQL DDL check, and downgrade on isolated SQLite.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from io import BytesIO
from typing import Any, Dict, List

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from botocore.exceptions import ClientError
import httpx
from PIL import Image
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.app.core.config import settings
from backend.app.core.security import create_access_token
from backend.app.core.websockets import ws_manager
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import (
    Discussion,
    DiscussionComment,
    Membership,
    Organization,
    Project,
    ProjectMember,
    Ticket,
    TicketAttachment,
    TicketComment,
    User,
)
from backend.app.services.storage_service import build_ticket_attachment_key, storage_service


def _utc(offset_minutes: int = 0) -> datetime:
    return datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=offset_minutes)


def _png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (6, 6), color=(20, 140, 210)).save(buf, format="PNG")
    return buf.getvalue()


PNG_BYTES = _png_bytes()


class _MockS3:
    def __init__(self, bucket: str = "test-bucket"):
        self.bucket = bucket
        self.objects: Dict[str, Dict[str, Any]] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "application/octet-stream", **kwargs):
        data = bytes(Body)
        self.objects[Key] = {"Body": data, "ContentType": ContentType, "ContentLength": len(data)}
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

    def get_object(self, Bucket: str, Key: str):
        obj = self.objects.get(Key)
        if obj is None:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey", "Message": "Missing"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "GetObject",
            )
        return {
            "Body": BytesIO(obj["Body"]),
            "ContentType": obj["ContentType"],
            "ContentLength": obj["ContentLength"],
            "ResponseMetadata": {"HTTPStatusCode": 200},
        }

    def head_object(self, Bucket: str, Key: str):
        obj = self.objects.get(Key)
        if obj is None:
            raise ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "HeadObject",
            )
        return {"ContentType": obj["ContentType"], "ContentLength": obj["ContentLength"]}

    def delete_object(self, Bucket: str, Key: str):
        self.objects.pop(Key, None)
        return {"ResponseMetadata": {"HTTPStatusCode": 204}}


@pytest_asyncio.fixture
async def prov_env(monkeypatch, tmp_path):
    upload_dir = tmp_path / "uploads"
    att_dir = upload_dir / "ticket_attachments"
    upload_dir.mkdir(parents=True, exist_ok=True)
    att_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(settings, "ENVIRONMENT", "testing")
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(settings, "ATTACHMENT_UPLOAD_DIR", str(att_dir))
    monkeypatch.setattr(settings, "STORAGE_PROVIDER", "s3")
    monkeypatch.setattr(settings, "AWS_ENDPOINT_URL_S3", "https://storage.example.test")
    monkeypatch.setattr(settings, "AWS_ACCESS_KEY_ID", "test-ak")
    monkeypatch.setattr(settings, "AWS_SECRET_ACCESS_KEY", "test-sk")
    monkeypatch.setattr(settings, "AWS_REGION", "ap-southeast-1")
    monkeypatch.setattr(settings, "S3_BUCKET", "test-bucket")

    mock_s3 = _MockS3()
    storage_service.set_s3_client(mock_s3)

    ws_events: List[Dict[str, Any]] = []

    async def _capture_ws(workspace_id, event_type, data, **kwargs):
        ws_events.append(
            {
                "workspace_id": workspace_id,
                "event_type": event_type,
                "data": data,
                "target_user_ids": None,
            }
        )

    async def _capture_ws_users(workspace_id, target_user_ids, event_type, data, **kwargs):
        ws_events.append(
            {
                "workspace_id": workspace_id,
                "event_type": event_type,
                "data": data,
                "target_user_ids": list(target_user_ids) if target_user_ids is not None else None,
            }
        )

    monkeypatch.setattr(ws_manager, "broadcast", _capture_ws)
    monkeypatch.setattr(ws_manager, "broadcast_to_users", _capture_ws_users)

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    org1 = "org_prov_1"
    org2 = "org_prov_2"
    u_owner = "u_prov_owner"
    u_lead = "u_prov_lead"
    u_reporter = "u_prov_reporter"
    u_org2 = "u_prov_org2"
    proj1 = "proj_prov_1"
    proj2 = "proj_prov_2"
    tkt1 = "tkt_prov_1"
    tkt2 = "tkt_prov_2"
    tkt_org2 = "tkt_prov_org2"
    disc1 = "disc_prov_1"
    disc2 = "disc_prov_2"

    async with session_factory() as db:
        db.add_all(
            [
                Organization(id=org1, name="Prov Org 1", slug="prov-org-1", created_at=_utc()),
                Organization(id=org2, name="Prov Org 2", slug="prov-org-2", created_at=_utc()),
            ]
        )
        db.add_all(
            [
                User(id=u_owner, email="owner@prov1.io", hashed_password="pw", full_name="Owner One", role="owner", is_active=True, email_verified=True, organization_id=org1, created_at=_utc()),
                User(id=u_lead, email="lead@prov1.io", hashed_password="pw", full_name="Lead One", role="member", is_active=True, email_verified=True, organization_id=org1, created_at=_utc()),
                User(id=u_reporter, email="rep@prov1.io", hashed_password="pw", full_name="Reporter One", role="member", is_active=True, email_verified=True, organization_id=org1, created_at=_utc()),
                User(id=u_org2, email="owner@prov2.io", hashed_password="pw", full_name="Owner Two", role="owner", is_active=True, email_verified=True, organization_id=org2, created_at=_utc()),
            ]
        )
        db.add_all(
            [
                Membership(user_id=u_owner, organization_id=org1, role="owner", status="active", joined_at=_utc()),
                Membership(user_id=u_lead, organization_id=org1, role="member", status="active", joined_at=_utc()),
                Membership(user_id=u_reporter, organization_id=org1, role="member", status="active", joined_at=_utc()),
                Membership(user_id=u_org2, organization_id=org2, role="owner", status="active", joined_at=_utc()),
            ]
        )
        db.add_all(
            [
                Project(id=proj1, name="Proj One", key="PRV1", organization_id=org1, visibility="organization", lead_id=u_lead, created_at=_utc()),
                Project(id=proj2, name="Proj Two", key="PRV2", organization_id=org2, visibility="organization", lead_id=u_org2, created_at=_utc()),
            ]
        )
        db.add_all(
            [
                ProjectMember(project_id=proj1, user_id=u_lead, role="member", created_at=_utc()),
                ProjectMember(project_id=proj1, user_id=u_reporter, role="member", created_at=_utc()),
                ProjectMember(project_id=proj2, user_id=u_org2, role="owner", created_at=_utc()),
            ]
        )
        db.add_all(
            [
                Ticket(
                    id=tkt1, ticket_number="PRV-101", title="Primary Ticket", description="desc",
                    project_id=proj1, reporter_id=u_reporter, assignee_id=u_lead,
                    ack_status="accepted", status="open", severity="medium",
                    created_at=_utc(), updated_at=_utc(),
                ),
                Ticket(
                    id=tkt2, ticket_number="PRV-102", title="Sibling Ticket", description="desc",
                    project_id=proj1, reporter_id=u_reporter, assignee_id=u_lead,
                    ack_status="accepted", status="open", severity="medium",
                    created_at=_utc(), updated_at=_utc(),
                ),
                Ticket(
                    id=tkt_org2, ticket_number="PRV2-101", title="Foreign Ticket", description="desc",
                    project_id=proj2, reporter_id=u_org2, assignee_id=u_org2,
                    ack_status="accepted", status="open", severity="medium",
                    created_at=_utc(), updated_at=_utc(),
                ),
                Discussion(
                    id=disc1, project_id=proj1, author_id=u_lead, title="Discussion Alpha",
                    content="Thread body", category="general", created_at=_utc(), updated_at=_utc(),
                ),
                Discussion(
                    id=disc2, project_id=proj1, author_id=u_owner, title="Discussion Beta",
                    content="Second thread", category="general", created_at=_utc(), updated_at=_utc(),
                ),
            ]
        )
        await db.commit()

    def _headers(uid: str, org: str = org1) -> Dict[str, str]:
        tok = create_access_token(uid)
        return {"Authorization": f"Bearer {tok}"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield {
            "client": client,
            "db_factory": session_factory,
            "mock_s3": mock_s3,
            "ws_events": ws_events,
            "headers": _headers,
            "org1": org1,
            "org2": org2,
            "u_owner": u_owner,
            "u_lead": u_lead,
            "u_reporter": u_reporter,
            "u_org2": u_org2,
            "proj1": proj1,
            "proj2": proj2,
            "tkt1": tkt1,
            "tkt2": tkt2,
            "tkt_org2": tkt_org2,
            "disc1": disc1,
            "disc2": disc2,
        }

    storage_service.set_s3_client(None)
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.asyncio
async def test_abandoned_pending_comment_upload_isolated_and_deletable(prov_env):
    client = prov_env["client"]
    h_lead = prov_env["headers"](prov_env["u_lead"])
    h_owner = prov_env["headers"](prov_env["u_owner"])
    h_rep = prov_env["headers"](prov_env["u_reporter"])
    tkt1 = prov_env["tkt1"]
    mock_s3 = prov_env["mock_s3"]
    ws_events = prov_env["ws_events"]

    # Reject invalid/spoofed client scopes
    bad_scope = await client.post(
        f"/api/v1/tickets/{tkt1}/attachments",
        headers=h_lead,
        files={"file": ("spoof.png", PNG_BYTES, "image/png")},
        data={"scope": "ticket_comment_public"},
    )
    assert bad_scope.status_code == 400

    # Upload pending composer attachment (as TicketCommentBox does before submitting)
    up = await client.post(
        f"/api/v1/tickets/{tkt1}/attachments",
        headers=h_lead,
        files={"file": ("secret-note-draft.png", PNG_BYTES, "image/png")},
        data={"scope": "pending_comment"},
    )
    assert up.status_code == 201
    att_id = up.json()["id"]
    assert up.json()["attachment_scope"] == "pending_comment"
    assert len(mock_s3.objects) == 1

    # No WebSocket attachment broadcasts for pending composer uploads
    assert not any(e["event_type"] in ("attachment_added", "ticket_attachment_changed") for e in ws_events)

    # Hidden from ticket details, ticket attachments list, Central Files, and stats (even for uploader/owner)
    for hdrs in (h_lead, h_owner, h_rep):
        t_det = await client.get(f"/api/v1/tickets/{tkt1}", headers=hdrs)
        assert t_det.status_code == 200
        assert all(a["id"] != att_id for a in t_det.json()["attachments"])

        t_atts = await client.get(f"/api/v1/tickets/{tkt1}/attachments", headers=hdrs)
        assert t_atts.status_code == 200
        assert all(a["id"] != att_id for a in t_atts.json())

        lib = await client.get("/api/v1/files/library", headers=hdrs)
        assert lib.status_code == 200
        assert lib.json()["total"] == 0

        stats = await client.get("/api/v1/files/library/stats", headers=hdrs)
        assert stats.status_code == 200
        assert stats.json()["total_files"] == 0

    # Other users (even Org Owner & Reporter) get 404 on download, preview, and delete
    for hdrs in (h_owner, h_rep):
        assert (await client.get(f"/api/v1/tickets/{tkt1}/attachments/{att_id}/download", headers=hdrs)).status_code == 404
        assert (await client.get(f"/api/v1/tickets/{tkt1}/attachments/{att_id}/preview", headers=hdrs)).status_code == 404
        assert (await client.delete(f"/api/v1/tickets/{tkt1}/attachments/{att_id}", headers=hdrs)).status_code == 404
        assert (await client.get(f"/api/v1/files/library/ticket_attachment:{att_id}/download", headers=hdrs)).status_code == 404

    # Uploader can preview/download/delete their own pending file; deleting cleans S3 without WS spam
    assert (await client.get(f"/api/v1/tickets/{tkt1}/attachments/{att_id}/preview", headers=h_lead)).status_code == 200
    assert (await client.get(f"/api/v1/tickets/{tkt1}/attachments/{att_id}/download", headers=h_lead)).status_code == 200
    # Uploader still cannot download via Central Files UID since pending is excluded from Central Files
    assert (await client.get(f"/api/v1/files/library/ticket_attachment:{att_id}/download", headers=h_lead)).status_code == 404

    ws_events.clear()
    del_res = await client.delete(f"/api/v1/tickets/{tkt1}/attachments/{att_id}", headers=h_lead)
    assert del_res.status_code == 200
    assert len(mock_s3.objects) == 0
    assert not any(e["event_type"] in ("attachment_deleted", "ticket_attachment_changed") for e in ws_events)


@pytest.mark.asyncio
async def test_comment_submission_finalizes_public_and_internal_scope_and_confidentiality(prov_env):
    client = prov_env["client"]
    h_lead = prov_env["headers"](prov_env["u_lead"])
    h_rep = prov_env["headers"](prov_env["u_reporter"])
    tkt1 = prov_env["tkt1"]
    ws_events = prov_env["ws_events"]

    # 1. Internal note upload -> finalized atomically as ticket_comment_internal
    up_int = await client.post(
        f"/api/v1/tickets/{tkt1}/attachments",
        headers=h_lead,
        files={"file": ("internal-trace.png", PNG_BYTES, "image/png")},
        data={"scope": "pending_comment"},
    )
    assert up_int.status_code == 201
    int_att_id = up_int.json()["id"]

    ws_events.clear()
    post_int = await client.post(
        f"/api/v1/tickets/{tkt1}/comments",
        headers=h_lead,
        json={"content": "Internal root note", "is_internal": True, "attachment_ids": [int_att_id]},
    )
    assert post_int.status_code == 201
    assert post_int.json()["attachments"][0]["attachment_scope"] == "ticket_comment_internal"

    # WebSocket events for internal note attachments must target ONLY internal WS users (not reporter)
    att_ws = [e for e in ws_events if e["event_type"] == "ticket_attachment_changed"]
    assert len(att_ws) == 1
    assert att_ws[0]["target_user_ids"] is not None
    assert prov_env["u_reporter"] not in att_ws[0]["target_user_ids"]

    # Reporter cannot see internal note attachment in ticket details, ticket attachments, Central Files, or download
    rep_det = await client.get(f"/api/v1/tickets/{tkt1}", headers=h_rep)
    assert all(a["id"] != int_att_id for a in rep_det.json()["attachments"])
    rep_list = await client.get(f"/api/v1/tickets/{tkt1}/attachments", headers=h_rep)
    assert all(a["id"] != int_att_id for a in rep_list.json())
    rep_lib = await client.get("/api/v1/files/library", headers=h_rep)
    assert rep_lib.json()["total"] == 0
    assert (await client.get(f"/api/v1/tickets/{tkt1}/attachments/{int_att_id}/download", headers=h_rep)).status_code == 404
    assert (await client.get(f"/api/v1/files/library/ticket_comment:{int_att_id}/download", headers=h_rep)).status_code == 404

    # Lead CAN see and download it via both ticket and Central Files endpoints
    lead_lib = await client.get("/api/v1/files/library", headers=h_lead)
    assert lead_lib.json()["total"] == 1
    assert lead_lib.json()["items"][0]["is_internal"] is True
    assert (await client.get(f"/api/v1/files/library/ticket_comment:{int_att_id}/download", headers=h_lead)).status_code == 200

    # 2. Public comment upload -> finalized atomically as ticket_comment_public
    up_pub = await client.post(
        f"/api/v1/tickets/{tkt1}/attachments",
        headers=h_lead,
        files={"file": ("public-proof.png", PNG_BYTES, "image/png")},
        data={"scope": "pending_comment"},
    )
    assert up_pub.status_code == 201
    pub_att_id = up_pub.json()["id"]

    post_pub = await client.post(
        f"/api/v1/tickets/{tkt1}/comments",
        headers=h_lead,
        json={"content": "Public update", "is_internal": False, "attachment_ids": [pub_att_id]},
    )
    assert post_pub.status_code == 201
    assert post_pub.json()["attachments"][0]["attachment_scope"] == "ticket_comment_public"

    rep_list2 = await client.get(f"/api/v1/tickets/{tkt1}/attachments", headers=h_rep)
    assert [a["id"] for a in rep_list2.json()] == [pub_att_id]
    assert (await client.get(f"/api/v1/files/library/ticket_comment:{pub_att_id}/download", headers=h_rep)).status_code == 200


@pytest.mark.asyncio
async def test_unauthorized_linking_cross_ticket_cross_user_already_linked_and_handoff(prov_env):
    client = prov_env["client"]
    h_lead = prov_env["headers"](prov_env["u_lead"])
    h_owner = prov_env["headers"](prov_env["u_owner"])
    h_rep = prov_env["headers"](prov_env["u_reporter"])
    h_org2 = prov_env["headers"](prov_env["u_org2"], prov_env["org2"])
    tkt1 = prov_env["tkt1"]
    tkt2 = prov_env["tkt2"]
    tkt_org2 = prov_env["tkt_org2"]

    # Lead uploads pending attachment on tkt1
    up1 = await client.post(
        f"/api/v1/tickets/{tkt1}/attachments",
        headers=h_lead,
        files={"file": ("lead-pending.png", PNG_BYTES, "image/png")},
        data={"scope": "pending_comment"},
    )
    assert up1.status_code == 201
    att_t1 = up1.json()["id"]

    # Cross-user steal attempt on tkt1 comment
    steal_comment = await client.post(
        f"/api/v1/tickets/{tkt1}/comments",
        headers=h_rep,
        json={"content": "Trying to hijack pending", "attachment_ids": [att_t1]},
    )
    assert steal_comment.status_code == 400

    # Cross-ticket link attempt by same user on tkt2
    cross_ticket = await client.post(
        f"/api/v1/tickets/{tkt2}/comments",
        headers=h_lead,
        json={"content": "Wrong ticket", "attachment_ids": [att_t1]},
    )
    assert cross_ticket.status_code == 400

    # Cross-org link attempt
    cross_org = await client.post(
        f"/api/v1/tickets/{tkt_org2}/comments",
        headers=h_org2,
        json={"content": "Wrong org", "attachment_ids": [att_t1]},
    )
    assert cross_org.status_code == 400

    # Cross-user steal attempt on pass / reassign handoffs
    steal_handoff = await client.post(
        f"/api/v1/tickets/{tkt1}/reassign",
        headers=h_owner,
        json={
            "assignee_id": prov_env["u_reporter"],
            "message": "Reassigning ticket with stolen attachment ID",
            "attachment_ids": [att_t1],
        },
    )
    assert steal_handoff.status_code == 400

    # Start work as assignee before passing (required by BUG-004/ENH-001 workflow)
    start_res = await client.post(f"/api/v1/tickets/{tkt1}/start-work", headers=h_lead)
    assert start_res.status_code == 200

    # Valid pass handoff by assignee (u_lead) to project member (u_reporter) with their own pending_comment succeeds & finalizes scope
    valid_pass = await client.post(
        f"/api/v1/tickets/{tkt1}/pass",
        headers=h_lead,
        json={
            "to_user_id": prov_env["u_reporter"],
            "message": "Handing off with supporting evidence attached.",
            "attachment_ids": [att_t1],
        },
    )
    assert valid_pass.status_code == 200, valid_pass.text
    async with prov_env["db_factory"]() as db:
        att_row = (await db.execute(select(TicketAttachment).where(TicketAttachment.id == att_t1))).scalars().first()
        assert att_row.attachment_scope == "ticket_comment_public"
        assert att_row.comment_id is not None

    # Reuse already-linked attachment on another comment must fail (400)
    reuse = await client.post(
        f"/api/v1/tickets/{tkt1}/comments",
        headers=h_lead,
        json={"content": "Reusing linked attachment", "attachment_ids": [att_t1]},
    )
    assert reuse.status_code == 400


@pytest.mark.asyncio
async def test_discussion_pending_isolation_finalization_and_cleanup(prov_env):
    client = prov_env["client"]
    h_lead = prov_env["headers"](prov_env["u_lead"])
    h_owner = prov_env["headers"](prov_env["u_owner"])
    disc1 = prov_env["disc1"]
    disc2 = prov_env["disc2"]
    mock_s3 = prov_env["mock_s3"]

    # Reject invalid scope on standalone discussion upload
    bad_standalone = await client.post(
        "/api/v1/discussions/attachments",
        headers=h_lead,
        files={"file": ("bad.png", PNG_BYTES, "image/png")},
        data={"scope": "discussion_post"},
    )
    assert bad_standalone.status_code == 400

    # Pending reply attachment inside disc1
    up_reply = await client.post(
        f"/api/v1/discussions/{disc1}/attachments",
        headers=h_lead,
        files={"file": ("draft-reply.png", PNG_BYTES, "image/png")},
        data={"scope": "pending_discussion"},
    )
    assert up_reply.status_code == 201
    rep_att_id = up_reply.json()["id"]
    assert up_reply.json()["attachment_scope"] == "pending_discussion"

    # Hidden from discussion details, list attachments, Central Files, and other users' download/delete
    d_get = await client.get(f"/api/v1/discussions/{disc1}", headers=h_owner)
    assert d_get.status_code == 200
    assert all(a["id"] != rep_att_id for a in d_get.json()["attachments"])

    d_list = await client.get(f"/api/v1/discussions/{disc1}/attachments", headers=h_owner)
    assert all(a["id"] != rep_att_id for a in d_list.json())

    assert (await client.get("/api/v1/files/library", headers=h_owner)).json()["total"] == 0
    assert (await client.get(f"/api/v1/discussions/{disc1}/attachments/{rep_att_id}/download", headers=h_owner)).status_code == 404
    assert (await client.delete(f"/api/v1/discussions/{disc1}/attachments/{rep_att_id}", headers=h_owner)).status_code == 404

    # Cross-discussion linking rejected
    cross_disc = await client.post(
        f"/api/v1/discussions/{disc2}/comments",
        headers=h_lead,
        json={"content": "Wrong thread", "attachment_ids": [rep_att_id]},
    )
    assert cross_disc.status_code == 400

    # Submitting reply links atomically to discussion_reply & exposes in Central Files
    reply_ok = await client.post(
        f"/api/v1/discussions/{disc1}/comments",
        headers=h_lead,
        json={"content": "Thread reply", "attachment_ids": [rep_att_id]},
    )
    assert reply_ok.status_code == 201
    assert reply_ok.json()["attachments"][0]["attachment_scope"] == "discussion_reply"
    assert (await client.get("/api/v1/files/library", headers=h_owner)).json()["total"] == 1

    # Abandoned pending upload on disc1 is deleted cleanly when disc1 is deleted
    up_abandoned = await client.post(
        f"/api/v1/discussions/{disc1}/attachments",
        headers=h_lead,
        files={"file": ("abandoned.png", PNG_BYTES, "image/png")},
        data={"scope": "pending_discussion"},
    )
    assert up_abandoned.status_code == 201
    assert len(mock_s3.objects) == 2

    del_disc = await client.delete(f"/api/v1/discussions/{disc1}", headers=h_owner)
    assert del_disc.status_code == 200
    assert len(mock_s3.objects) == 0


@pytest.mark.asyncio
async def test_legacy_unverified_protected_while_direct_attachments_preserved(prov_env):
    client = prov_env["client"]
    h_owner = prov_env["headers"](prov_env["u_owner"])
    h_lead = prov_env["headers"](prov_env["u_lead"])
    tkt1 = prov_env["tkt1"]
    mock_s3 = prov_env["mock_s3"]

    legacy_id = "att_legacy_ambig_1"
    legacy_key = build_ticket_attachment_key(prov_env["org1"], tkt1, legacy_id, ".png")
    mock_s3.put_object(Bucket="test-bucket", Key=legacy_key, Body=PNG_BYTES, ContentType="image/png")

    async with prov_env["db_factory"]() as db:
        db.add(
            TicketAttachment(
                id=legacy_id,
                ticket_id=tkt1,
                comment_id=None,
                uploader_id=prov_env["u_lead"],
                attachment_scope="legacy_unverified",
                filename="ambiguous-legacy.png",
                original_name="ambiguous-legacy.png",
                stored_name=legacy_key,
                content_type="image/png",
                size_bytes=len(PNG_BYTES),
                file_url=f"/api/v1/tickets/{tkt1}/attachments/{legacy_id}/download",
                created_at=_utc(),
            )
        )
        await db.commit()

    # Upload normal direct attachment (no scope passed -> ticket_direct)
    up_direct = await client.post(
        f"/api/v1/tickets/{tkt1}/attachments",
        headers=h_lead,
        files={"file": ("direct-spec.png", PNG_BYTES, "image/png")},
    )
    assert up_direct.status_code == 201
    direct_id = up_direct.json()["id"]
    assert up_direct.json()["attachment_scope"] == "ticket_direct"

    # Legacy ambiguous file is invisible everywhere and cannot be downloaded/previewed/deleted even by Owner
    for hdrs in (h_owner, h_lead):
        t_det = await client.get(f"/api/v1/tickets/{tkt1}", headers=hdrs)
        assert [a["id"] for a in t_det.json()["attachments"]] == [direct_id]

        t_list = await client.get(f"/api/v1/tickets/{tkt1}/attachments", headers=hdrs)
        assert [a["id"] for a in t_list.json()] == [direct_id]

        lib = await client.get("/api/v1/files/library", headers=hdrs)
        assert [item["raw_id"] for item in lib.json()["items"]] == [direct_id]

        assert (await client.get(f"/api/v1/tickets/{tkt1}/attachments/{legacy_id}/download", headers=hdrs)).status_code == 404
        assert (await client.get(f"/api/v1/tickets/{tkt1}/attachments/{legacy_id}/preview", headers=hdrs)).status_code == 404
        assert (await client.delete(f"/api/v1/tickets/{tkt1}/attachments/{legacy_id}", headers=hdrs)).status_code == 404
        assert (await client.get(f"/api/v1/files/library/ticket_attachment:{legacy_id}/download", headers=hdrs)).status_code == 404

    # Legitimate direct upload works cleanly including delete + S3 cleanup
    assert (await client.get(f"/api/v1/tickets/{tkt1}/attachments/{direct_id}/download", headers=h_owner)).status_code == 200
    assert (await client.get(f"/api/v1/files/library/ticket_attachment:{direct_id}/preview", headers=h_owner)).status_code == 200
    del_direct = await client.delete(f"/api/v1/files/library/ticket_attachment:{direct_id}", headers=h_owner)
    assert del_direct.status_code == 200
    assert legacy_key in mock_s3.objects  # legacy object was never auto-deleted


def test_alembic_035_upgrade_backfill_fk_cascade_and_downgrade():
    spec = importlib.util.spec_from_file_location(
        "mig_035",
        "backend/migrations/versions/035_attachment_provenance_and_fk_cascade.py",
    )
    mig_035 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig_035)
    assert mig_035.revision == "035_attachment_provenance_and_fk_cascade"
    assert mig_035.down_revision == "034_legal_policies_and_acceptances"

    eng = sa.create_engine("sqlite:///:memory:")
    try:
        with eng.begin() as conn:
            conn.execute(sa.text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY)"))
            conn.execute(sa.text("CREATE TABLE tickets (id VARCHAR(36) PRIMARY KEY)"))
            conn.execute(
                sa.text(
                    "CREATE TABLE ticket_comments ("
                    "id VARCHAR(36) PRIMARY KEY, "
                    "ticket_id VARCHAR(36) NOT NULL, "
                    "is_internal BOOLEAN NOT NULL DEFAULT 0"
                    ")"
                )
            )
            conn.execute(sa.text("CREATE TABLE discussions (id VARCHAR(36) PRIMARY KEY)"))
            conn.execute(
                sa.text(
                    "CREATE TABLE discussion_comments ("
                    "id VARCHAR(36) PRIMARY KEY, "
                    "discussion_id VARCHAR(36) NOT NULL"
                    ")"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE TABLE ticket_attachments ("
                    "id VARCHAR(36) PRIMARY KEY, "
                    "ticket_id VARCHAR(36) REFERENCES tickets(id), "
                    "comment_id VARCHAR(36) REFERENCES ticket_comments(id) ON DELETE SET NULL, "
                    "discussion_id VARCHAR(36) REFERENCES discussions(id) ON DELETE CASCADE, "
                    "discussion_comment_id VARCHAR(36) REFERENCES discussion_comments(id) ON DELETE SET NULL, "
                    "uploader_id VARCHAR(36) NOT NULL REFERENCES users(id), "
                    "filename VARCHAR(255) NOT NULL, "
                    "created_at DATETIME"
                    ")"
                )
            )

            conn.execute(sa.text("INSERT INTO users (id) VALUES ('u1')"))
            conn.execute(sa.text("INSERT INTO tickets (id) VALUES ('t1')"))
            conn.execute(sa.text("INSERT INTO ticket_comments (id, ticket_id, is_internal) VALUES ('tc_pub', 't1', 0), ('tc_int', 't1', 1)"))
            conn.execute(sa.text("INSERT INTO discussions (id) VALUES ('d1')"))
            conn.execute(sa.text("INSERT INTO discussion_comments (id, discussion_id) VALUES ('dc1', 'd1')"))

            conn.execute(
                sa.text(
                    "INSERT INTO ticket_attachments (id, ticket_id, comment_id, discussion_id, discussion_comment_id, uploader_id, filename) VALUES "
                    "('a_null', NULL, NULL, NULL, NULL, 'u1', 'standalone.png'),"
                    "('a_dpost', NULL, NULL, 'd1', NULL, 'u1', 'dpost.png'),"
                    "('a_drep', NULL, NULL, 'd1', 'dc1', 'u1', 'drep.png'),"
                    "('a_tcpub', 't1', 'tc_pub', NULL, NULL, 'u1', 'tcpub.png'),"
                    "('a_tcint', 't1', 'tc_int', NULL, NULL, 'u1', 'tcint.png'),"
                    "('a_ambig', 't1', NULL, NULL, NULL, 'u1', 'ambig.png'),"
                    "('a_dangle', 't1', 'tc_missing', NULL, NULL, 'u1', 'dangle.png')"
                )
            )

            mc = MigrationContext.configure(conn)
            with Operations.context(mc):
                mig_035.upgrade()

            rows = dict(
                conn.execute(sa.text("SELECT id, attachment_scope FROM ticket_attachments")).fetchall()
            )
            assert rows == {
                "a_null": "pending_discussion",
                "a_dpost": "discussion_post",
                "a_drep": "discussion_reply",
                "a_tcpub": "ticket_comment_public",
                "a_tcint": "ticket_comment_internal",
                "a_ambig": "legacy_unverified",
                "a_dangle": "legacy_unverified",
            }
            # Dangling FK neutralized cleanly while keeping record in legacy_unverified
            dangle_cid = conn.execute(
                sa.text("SELECT comment_id FROM ticket_attachments WHERE id = 'a_dangle'")
            ).scalar()
            assert dangle_cid is None

        # Verify ON DELETE CASCADE metadata and runtime enforcement
        insp = sa.inspect(eng)
        cols = {c["name"] for c in insp.get_columns("ticket_attachments")}
        assert "attachment_scope" in cols
        fks = {tuple(fk["constrained_columns"]): fk for fk in insp.get_foreign_keys("ticket_attachments")}
        assert fks[("comment_id",)]["options"].get("ondelete") == "CASCADE"
        assert fks[("discussion_comment_id",)]["options"].get("ondelete") == "CASCADE"

        with eng.begin() as conn:
            conn.execute(sa.text("PRAGMA foreign_keys = ON"))
            conn.execute(sa.text("DELETE FROM ticket_comments WHERE id = 'tc_int'"))
            conn.execute(sa.text("DELETE FROM discussion_comments WHERE id = 'dc1'"))
            remaining = {
                r[0] for r in conn.execute(sa.text("SELECT id FROM ticket_attachments")).fetchall()
            }
            assert "a_tcint" not in remaining
            assert "a_drep" not in remaining
            assert "a_ambig" in remaining

        # Verify PostgreSQL dialect SQL emission (offline syntax check without touching Neon)
        pg_ddl = str(
            sa.schema.CreateTable(TicketAttachment.__table__).compile(dialect=postgresql.dialect())
        )
        assert "attachment_scope" in pg_ddl
        assert "ON DELETE CASCADE" in pg_ddl

        # Downgrade verification
        with eng.begin() as conn:
            mc = MigrationContext.configure(conn)
            with Operations.context(mc):
                mig_035.downgrade()

        insp_after = sa.inspect(eng)
        assert "attachment_scope" not in {c["name"] for c in insp_after.get_columns("ticket_attachments")}
        fks_after = {tuple(fk["constrained_columns"]): fk for fk in insp_after.get_foreign_keys("ticket_attachments")}
        assert fks_after[("comment_id",)]["options"].get("ondelete") == "SET NULL"
        assert fks_after[("discussion_comment_id",)]["options"].get("ondelete") == "SET NULL"
    finally:
        eng.dispose()
