"""
Isolated ENH-003 Central Files Unified Library regression tests.

Uses in-memory SQLite and mocked S3 object storage.
Never connects to Neon PostgreSQL, never modifies .env, and never sends real emails.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any, Dict, List
import uuid

from botocore.exceptions import ClientError
import httpx
from PIL import Image
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from backend.app.core.config import settings
from backend.app.core.security import create_access_token
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import (
    Discussion,
    DiscussionComment,
    Membership,
    Organization,
    Project,
    ProjectFile,
    ProjectMember,
    RCARecord,
    Task,
    TaskAttachment,
    Ticket,
    TicketAttachment,
    TicketComment,
    TicketHandoff,
    User,
)
from backend.app.services.storage_service import (
    build_discussion_attachment_key,
    build_project_file_key,
    build_task_attachment_key,
    build_ticket_attachment_key,
    storage_service,
)


def _utc(offset_minutes: int = 0) -> datetime:
    return datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=offset_minutes)


def _png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (8, 8), color=(40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


PNG_BYTES = _png_bytes()
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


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

    def list_objects_v2(self, Bucket: str, Prefix: str = "", MaxKeys: int = 200, **kwargs):
        keys = sorted(k for k in self.objects if k.startswith(Prefix))[:MaxKeys]
        return {"Contents": [{"Key": k, "Size": self.objects[k]["ContentLength"]} for k in keys], "IsTruncated": False}


@pytest_asyncio.fixture
async def central_env(monkeypatch, tmp_path):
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

    from backend.app.routes import files as files_route

    legacy_dir = upload_dir / "files"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(files_route, "FILES_DIR", str(legacy_dir))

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

    org1 = "org_1"
    org2 = "org_2"
    u_owner = "u_owner"
    u_admin = "u_admin"
    u_member = "u_member"
    u_reporter = "u_reporter"
    u_viewer = "u_viewer"
    u_org2 = "u_org2"

    proj_pub = "proj_pub"
    proj_rest = "proj_rest"
    proj_org2 = "proj_org2"

    async with session_factory() as db:
        db.add_all(
            [
                Organization(id=org1, name="Alpha Ops", slug="alpha-ops", logo_path="/api/v1/settings/workspace/logo/org_1", created_at=_utc()),
                Organization(id=org2, name="Beta Ops", slug="beta-ops", created_at=_utc()),
            ]
        )
        users = [
            User(id=u_owner, email="owner@alpha.io", hashed_password="pw", full_name="Owner Alpha", role="owner", is_active=True, email_verified=True, organization_id=org1, avatar_url="/api/v1/users/u_owner/avatar", created_at=_utc()),
            User(id=u_admin, email="admin@alpha.io", hashed_password="pw", full_name="Admin NonRest", role="admin", is_active=True, email_verified=True, organization_id=org1, created_at=_utc()),
            User(id=u_member, email="member@alpha.io", hashed_password="pw", full_name="Member Contributor", role="member", is_active=True, email_verified=True, organization_id=org1, created_at=_utc()),
            User(id=u_reporter, email="reporter@alpha.io", hashed_password="pw", full_name="Ticket Reporter", role="member", is_active=True, email_verified=True, organization_id=org1, created_at=_utc()),
            User(id=u_viewer, email="viewer@alpha.io", hashed_password="pw", full_name="Viewer ReadOnly", role="viewer", is_active=True, email_verified=True, organization_id=org1, created_at=_utc()),
            User(id=u_org2, email="user@beta.io", hashed_password="pw", full_name="Beta User", role="owner", is_active=True, email_verified=True, organization_id=org2, created_at=_utc()),
        ]
        db.add_all(users)
        db.add_all(
            [
                Membership(id="m_own", user_id=u_owner, organization_id=org1, role="owner", status="active", joined_at=_utc()),
                Membership(id="m_adm", user_id=u_admin, organization_id=org1, role="admin", status="active", joined_at=_utc()),
                Membership(id="m_mem", user_id=u_member, organization_id=org1, role="member", status="active", joined_at=_utc()),
                Membership(id="m_rep", user_id=u_reporter, organization_id=org1, role="member", status="active", joined_at=_utc()),
                Membership(id="m_view", user_id=u_viewer, organization_id=org1, role="viewer", status="active", joined_at=_utc()),
                Membership(id="m_o2", user_id=u_org2, organization_id=org2, role="owner", status="active", joined_at=_utc()),
            ]
        )
        db.add_all(
            [
                Project(id=proj_pub, name="Public Core", key="PUB", organization_id=org1, visibility="organization", created_at=_utc()),
                Project(id=proj_rest, name="Restricted Vault", key="RST", organization_id=org1, visibility="restricted", lead_id=u_owner, created_at=_utc()),
                Project(id=proj_org2, name="Beta Secret", key="BTA", organization_id=org2, visibility="organization", created_at=_utc()),
            ]
        )
        # Allocate u_member ONLY to proj_pub and proj_rest? Wait: keep u_admin & u_member OUT of proj_rest!
        db.add_all(
            [
                ProjectMember(id="pm_pub_mem", project_id=proj_pub, user_id=u_member, role="member"),
                ProjectMember(id="pm_pub_rep", project_id=proj_pub, user_id=u_reporter, role="member"),
                ProjectMember(id="pm_pub_view", project_id=proj_pub, user_id=u_viewer, role="viewer"),
                ProjectMember(id="pm_rest_own", project_id=proj_rest, user_id=u_owner, role="owner"),
            ]
        )
        await db.commit()

    def headers_for(uid: str) -> Dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(uid)}"}

    yield {
        "session_factory": session_factory,
        "mock_s3": mock_s3,
        "headers": headers_for,
        "org1": org1,
        "org2": org2,
        "u_owner": u_owner,
        "u_admin": u_admin,
        "u_member": u_member,
        "u_reporter": u_reporter,
        "u_viewer": u_viewer,
        "u_org2": u_org2,
        "proj_pub": proj_pub,
        "proj_rest": proj_rest,
        "proj_org2": proj_org2,
    }

    storage_service.set_s3_client(None)
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.mark.anyio
async def test_unified_sources_confidentiality_provenance_and_search(central_env):
    sf = central_env["session_factory"]
    s3 = central_env["mock_s3"]
    hdr = central_env["headers"]
    u_owner = central_env["u_owner"]
    u_admin = central_env["u_admin"]
    u_member = central_env["u_member"]
    u_reporter = central_env["u_reporter"]
    u_viewer = central_env["u_viewer"]
    u_org2 = central_env["u_org2"]
    proj_pub = central_env["proj_pub"]
    proj_rest = central_env["proj_rest"]
    proj_org2 = central_env["proj_org2"]

    async with sf() as db:
        # 1. Project file (pinned) + External link + Restricted project file + Org2 project file
        pf_key = build_project_file_key("org_1", proj_pub, "pf_1", "architecture.pdf")
        s3.put_object("test-bucket", pf_key, PDF_BYTES, "application/pdf")
        pf_rest_key = build_project_file_key("org_1", proj_rest, "pf_rest", "vault-secrets.txt")
        s3.put_object("test-bucket", pf_rest_key, b"top secret vault", "text/plain")
        pf_org2_key = build_project_file_key("org_2", proj_org2, "pf_org2", "beta-plan.txt")
        s3.put_object("test-bucket", pf_org2_key, b"beta org data", "text/plain")

        db.add_all(
            [
                ProjectFile(id="pf_1", project_id=proj_pub, uploader_id=u_member, name="architecture.pdf", file_type="document", size_bytes=len(PDF_BYTES), file_url="/api/v1/files/pf_1/download", is_pinned=True, linked_task_number="TASK-201", created_at=_utc(1)),
                ProjectFile(id="pf_ext", project_id=proj_pub, uploader_id=u_owner, name="Runbook Link", file_type="document", size_bytes=0, file_url="https://docs.example.com/runbook", is_pinned=False, created_at=_utc(2)),
                ProjectFile(id="pf_rest", project_id=proj_rest, uploader_id=u_owner, name="vault-secrets.txt", file_type="document", size_bytes=16, file_url="/api/v1/files/pf_rest/download", is_pinned=False, created_at=_utc(3)),
                ProjectFile(id="pf_org2", project_id=proj_org2, uploader_id=u_org2, name="beta-plan.txt", file_type="document", size_bytes=13, file_url="/api/v1/files/pf_org2/download", is_pinned=False, created_at=_utc(4)),
            ]
        )

        # 2. Task attachments (public project task + workspace-only task + restricted project task)
        task_pub = Task(id="tsk_pub", task_number="TASK-201", title="Deploy Edge", organization_id="org_1", project_id=proj_pub, created_at=_utc(5))
        task_ws = Task(id="tsk_ws", task_number="TASK-202", title="Workspace Audit", organization_id="org_1", project_id=None, created_at=_utc(5))
        task_rest = Task(id="tsk_rest", task_number="TASK-203", title="Vault Key", organization_id="org_1", project_id=proj_rest, created_at=_utc(5))
        db.add_all([task_pub, task_ws, task_rest])

        tk_pub_key = build_task_attachment_key("org_1", proj_pub, "tsk_pub", "ta_1", "edge-diagram.png")
        s3.put_object("test-bucket", tk_pub_key, PNG_BYTES, "image/png")
        tk_ws_key = build_task_attachment_key("org_1", "workspace", "tsk_ws", "ta_ws", "audit-checklist.txt")
        s3.put_object("test-bucket", tk_ws_key, b"checklist item 1", "text/plain")
        tk_rest_key = build_task_attachment_key("org_1", proj_rest, "tsk_rest", "ta_rest", "vault-key.txt")
        s3.put_object("test-bucket", tk_rest_key, b"secret task key", "text/plain")

        db.add_all(
            [
                TaskAttachment(id="ta_1", filename="edge-diagram.png", file_size=len(PNG_BYTES), mime_type="image/png", storage_key=tk_pub_key, task_id="tsk_pub", uploader_id=u_member, created_at=_utc(6)),
                TaskAttachment(id="ta_ws", filename="audit-checklist.txt", file_size=16, mime_type="text/plain", storage_key=tk_ws_key, task_id="tsk_ws", uploader_id=u_owner, created_at=_utc(7)),
                TaskAttachment(id="ta_rest", filename="vault-key.txt", file_size=15, mime_type="text/plain", storage_key=tk_rest_key, task_id="tsk_rest", uploader_id=u_owner, created_at=_utc(8)),
            ]
        )

        # 3. Ticket, Public Comment, Internal Comment, Handoff Comment, Non-matching same-text Comment, + Detached row
        tkt_pub = Ticket(id="tkt_pub", ticket_number="TCK-501", title="Latency Spike", project_id=proj_pub, reporter_id=u_reporter, assignee_id=u_member, ack_status="accepted", created_at=_utc(9))
        tkt_rest = Ticket(id="tkt_rest", ticket_number="TCK-502", title="Restricted Incident", project_id=proj_rest, reporter_id=u_owner, assignee_id=u_owner, ack_status="accepted", created_at=_utc(9))
        db.add_all([tkt_pub, tkt_rest])

        handoff_ts = _utc(12)
        c_pub = TicketComment(id="tc_pub", ticket_id="tkt_pub", author_id=u_reporter, content="Public note", is_internal=False, created_at=_utc(10))
        c_int = TicketComment(id="tc_int", ticket_id="tkt_pub", author_id=u_owner, content="Confidential root cause log", is_internal=True, created_at=_utc(11))
        c_handoff = TicketComment(id="tc_hoff", ticket_id="tkt_pub", author_id=u_member, content="Passing to owner for signoff", is_internal=False, created_at=handoff_ts)
        c_non_hoff = TicketComment(id="tc_same_txt", ticket_id="tkt_pub", author_id=u_member, content="Passing to owner for signoff", is_internal=False, created_at=_utc(25))
        db.add_all([c_pub, c_int, c_handoff, c_non_hoff])
        db.add(
            TicketHandoff(
                id="th_1", ticket_id="tkt_pub", from_user_id=u_member, to_user_id=u_owner,
                message="Passing to owner for signoff", status_before="in_progress", status_after="passed",
                kind="pass", created_at=handoff_ts,
            )
        )

        for aid, ext, payload, mime in [
            ("att_tkt", ".png", PNG_BYTES, "image/png"),
            ("att_pub_c", ".txt", b"public comment log", "text/plain"),
            ("att_int_c", ".txt", b"secret internal trace", "text/plain"),
            ("att_hoff", ".log", b"handoff trace", "text/plain"),
            ("att_non_hoff", ".log", b"later regular comment", "text/plain"),
            ("att_detached", ".txt", b"detached must hide", "text/plain"),
        ]:
            k = build_ticket_attachment_key("org_1", "tkt_pub", aid, ext)
            s3.put_object("test-bucket", k, payload, mime)

        s3.put_object("test-bucket", build_ticket_attachment_key("org_1", "tkt_rest", "att_tkt_rest", ".txt"), b"rest tkt", "text/plain")

        db.add_all(
            [
                TicketAttachment(id="att_tkt", ticket_id="tkt_pub", comment_id=None, uploader_id=u_reporter, filename="crash.png", original_name="crash.png", stored_name=build_ticket_attachment_key("org_1", "tkt_pub", "att_tkt", ".png"), content_type="image/png", size_bytes=len(PNG_BYTES), file_url="/api/v1/tickets/tkt_pub/attachments/att_tkt/download", created_at=_utc(13)),
                TicketAttachment(id="att_pub_c", ticket_id="tkt_pub", comment_id="tc_pub", uploader_id=u_reporter, filename="public-notes.txt", original_name="public-notes.txt", stored_name=build_ticket_attachment_key("org_1", "tkt_pub", "att_pub_c", ".txt"), content_type="text/plain", size_bytes=18, file_url="/api/v1/tickets/tkt_pub/attachments/att_pub_c/download", created_at=_utc(14)),
                TicketAttachment(id="att_int_c", ticket_id="tkt_pub", comment_id="tc_int", uploader_id=u_owner, filename="internal-secret.txt", original_name="internal-secret.txt", stored_name=build_ticket_attachment_key("org_1", "tkt_pub", "att_int_c", ".txt"), content_type="text/plain", size_bytes=21, file_url="/api/v1/tickets/tkt_pub/attachments/att_int_c/download", created_at=_utc(15)),
                TicketAttachment(id="att_hoff", ticket_id="tkt_pub", comment_id="tc_hoff", uploader_id=u_member, filename="handoff-dump.log", original_name="handoff-dump.log", stored_name=build_ticket_attachment_key("org_1", "tkt_pub", "att_hoff", ".log"), content_type="text/plain", size_bytes=13, file_url="/api/v1/tickets/tkt_pub/attachments/att_hoff/download", created_at=_utc(16)),
                TicketAttachment(id="att_non_hoff", ticket_id="tkt_pub", comment_id="tc_same_txt", uploader_id=u_member, filename="later-comment.log", original_name="later-comment.log", stored_name=build_ticket_attachment_key("org_1", "tkt_pub", "att_non_hoff", ".log"), content_type="text/plain", size_bytes=21, file_url="/api/v1/tickets/tkt_pub/attachments/att_non_hoff/download", created_at=_utc(26)),
                TicketAttachment(id="att_detached", ticket_id="tkt_pub", comment_id="tc_missing_deleted", uploader_id=u_owner, filename="detached-leak.txt", original_name="detached-leak.txt", stored_name=build_ticket_attachment_key("org_1", "tkt_pub", "att_detached", ".txt"), content_type="text/plain", size_bytes=18, file_url="/api/v1/tickets/tkt_pub/attachments/att_detached/download", created_at=_utc(17)),
                TicketAttachment(id="att_tkt_rest", ticket_id="tkt_rest", comment_id=None, uploader_id=u_owner, filename="rest-tkt.txt", original_name="rest-tkt.txt", stored_name=build_ticket_attachment_key("org_1", "tkt_rest", "att_tkt_rest", ".txt"), content_type="text/plain", size_bytes=8, file_url="/api/v1/tickets/tkt_rest/attachments/att_tkt_rest/download", created_at=_utc(18)),
            ]
        )

        # 4. Discussions (post, reply, abandoned composer unlinked, detached reply, restricted discussion)
        disc_pub = Discussion(id="disc_pub", title="Q4 Capacity Plan", content="Details", project_id=proj_pub, author_id=u_member, created_at=_utc(19))
        disc_rest = Discussion(id="disc_rest", title="Secret Vault Plan", content="Details", project_id=proj_rest, author_id=u_owner, created_at=_utc(19))
        db.add_all([disc_pub, disc_rest])
        db.add(DiscussionComment(id="dc_pub_1", discussion_id="disc_pub", author_id=u_member, content="See attached CSV", created_at=_utc(20)))

        for did, ext, payload in [
            ("att_d_post", ".pdf", PDF_BYTES),
            ("att_d_reply", ".csv", b"col1,col2\n1,2\n"),
            ("att_d_abandoned", ".txt", b"abandoned draft"),
            ("att_d_detached", ".txt", b"detached reply"),
            ("att_d_rest", ".txt", b"restricted disc"),
        ]:
            s3.put_object("test-bucket", build_discussion_attachment_key("org_1", "disc_pub", did, ext), payload, "application/octet-stream")

        db.add_all(
            [
                TicketAttachment(id="att_d_post", ticket_id=None, discussion_id="disc_pub", discussion_comment_id=None, uploader_id=u_member, filename="capacity.pdf", original_name="capacity.pdf", stored_name=build_discussion_attachment_key("org_1", "disc_pub", "att_d_post", ".pdf"), content_type="application/pdf", size_bytes=len(PDF_BYTES), file_url="/api/v1/discussions/disc_pub/attachments/att_d_post/download", created_at=_utc(21)),
                TicketAttachment(id="att_d_reply", ticket_id=None, discussion_id="disc_pub", discussion_comment_id="dc_pub_1", uploader_id=u_member, filename="metrics.csv", original_name="metrics.csv", stored_name=build_discussion_attachment_key("org_1", "disc_pub", "att_d_reply", ".csv"), content_type="text/csv", size_bytes=14, file_url="/api/v1/discussions/disc_pub/attachments/att_d_reply/download", created_at=_utc(22)),
                TicketAttachment(id="att_d_abandoned", ticket_id=None, discussion_id=None, discussion_comment_id=None, uploader_id=u_member, filename="abandoned.txt", original_name="abandoned.txt", stored_name=build_discussion_attachment_key("org_1", None, "att_d_abandoned", ".txt"), content_type="text/plain", size_bytes=15, file_url="/api/v1/discussions/attachments/att_d_abandoned/download", created_at=_utc(23)),
                TicketAttachment(id="att_d_detached", ticket_id=None, discussion_id="disc_pub", discussion_comment_id="dc_missing", uploader_id=u_owner, filename="detached-reply.txt", original_name="detached-reply.txt", stored_name=build_discussion_attachment_key("org_1", "disc_pub", "att_d_detached", ".txt"), content_type="text/plain", size_bytes=14, file_url="/api/v1/discussions/disc_pub/attachments/att_d_detached/download", created_at=_utc(24)),
                TicketAttachment(id="att_d_rest", ticket_id=None, discussion_id="disc_rest", discussion_comment_id=None, uploader_id=u_owner, filename="rest-disc.txt", original_name="rest-disc.txt", stored_name=build_discussion_attachment_key("org_1", "disc_rest", "att_d_rest", ".txt"), content_type="text/plain", size_bytes=15, file_url="/api/v1/discussions/disc_rest/attachments/att_d_rest/download", created_at=_utc(24)),
            ]
        )

        # RCA record (unsupported source — must never synthesize entries)
        db.add(RCARecord(id="rca_1", ticket_id="tkt_pub", organization_id="org_1", author_id=u_owner, title="Spike RCA", root_cause="DB lock", immediate_mitigation="Pool restart", created_at=_utc(27)))
        await db.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Owner sees all 15 authorized org_1 files (excludes org_2, abandoned, detached ticket comment, detached disc reply)
        r_own = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"page_size": 50})
        assert r_own.status_code == 200, r_own.text
        body_own = r_own.json()
        uids_own = {item["uid"] for item in body_own["items"]}
        assert len(uids_own) == len(body_own["items"]) == body_own["total"] == 15
        assert uids_own == {
            "project_file:pf_1",
            "external_link:pf_ext",
            "project_file:pf_rest",
            "task_attachment:ta_1",
            "task_attachment:ta_ws",
            "task_attachment:ta_rest",
            "ticket_attachment:att_tkt",
            "ticket_comment:att_pub_c",
            "ticket_comment:att_int_c",
            "ticket_handoff:att_hoff",
            "ticket_comment:att_non_hoff",
            "ticket_attachment:att_tkt_rest",
            "discussion_post:att_d_post",
            "discussion_reply:att_d_reply",
            "discussion_post:att_d_rest",
        }
        # Never leaks raw storage keys or permanent S3 URLs, avatars, logos, or RCA
        raw_dump = r_own.text
        assert "test-bucket" not in raw_dump
        assert "storage_key" not in raw_dump
        assert "stored_name" not in raw_dump
        assert "workspace/logo" not in raw_dump
        assert all("/avatar" not in (i.get("file_url") or "") for i in body_own["items"])
        assert "Spike RCA" not in raw_dump

        # Verify pinned sorting puts pf_1 first under default sort=recent
        assert body_own["items"][0]["uid"] == "project_file:pf_1"
        assert body_own["items"][0]["resource_path"] == f"/workspace/projects/{proj_pub}/files"

        # Verify handoff provenance vs same-text regular comment at different time
        by_uid = {i["uid"]: i for i in body_own["items"]}
        assert by_uid["ticket_handoff:att_hoff"]["source_label"] == "Ticket Handoff"
        assert by_uid["ticket_comment:att_non_hoff"]["source_label"] == "Ticket Comment"
        assert by_uid["ticket_comment:att_int_c"]["is_internal"] is True
        assert by_uid["task_attachment:ta_1"]["resource_path"] == "/workspace/tasks?task_id=tsk_pub"
        assert by_uid["ticket_attachment:att_tkt"]["resource_path"] == "/workspace/tickets/tkt_pub"
        assert by_uid["discussion_reply:att_d_reply"]["resource_path"] == "/workspace/discussions/disc_pub"

        # Non-member Admin in org_1 MUST NOT see restricted proj_rest files (4 excluded: pf_rest, ta_rest, att_tkt_rest, att_d_rest)
        r_adm = await client.get("/api/v1/files/library", headers=hdr(u_admin), params={"page_size": 50})
        assert r_adm.status_code == 200
        uids_adm = {i["uid"] for i in r_adm.json()["items"]}
        assert "project_file:pf_rest" not in uids_adm
        assert "task_attachment:ta_rest" not in uids_adm
        assert "ticket_attachment:att_tkt_rest" not in uids_adm
        assert "discussion_post:att_d_rest" not in uids_adm
        assert "ticket_comment:att_int_c" in uids_adm  # Admin (not reporter) on public project can see internal comment attachment

        # Viewer & Ticket Reporter MUST NOT see internal ticket comment attachment (att_int_c)
        r_view = await client.get("/api/v1/files/library", headers=hdr(u_viewer), params={"page_size": 50})
        uids_view = {i["uid"] for i in r_view.json()["items"]}
        assert "ticket_comment:att_int_c" not in uids_view
        assert "ticket_comment:att_pub_c" in uids_view
        assert "ticket_handoff:att_hoff" in uids_view

        r_rep = await client.get("/api/v1/files/library", headers=hdr(u_reporter), params={"page_size": 50})
        uids_rep = {i["uid"] for i in r_rep.json()["items"]}
        assert "ticket_comment:att_int_c" not in uids_rep
        assert "ticket_comment:att_pub_c" in uids_rep

        # Cross-tenant Org 2 user sees ONLY org_2 files
        r_o2 = await client.get("/api/v1/files/library", headers=hdr(u_org2), params={"page_size": 50})
        assert [i["uid"] for i in r_o2.json()["items"]] == ["project_file:pf_org2"]

        # Preview/download security checks: Viewer & Org2 get 404 on internal/cross-tenant/detached
        assert (await client.get("/api/v1/files/library/ticket_comment:att_int_c/download", headers=hdr(u_viewer))).status_code == 404
        assert (await client.get("/api/v1/files/library/ticket_comment:att_int_c/preview", headers=hdr(u_reporter))).status_code == 404
        assert (await client.get("/api/v1/files/library/project_file:pf_rest/download", headers=hdr(u_admin))).status_code == 404
        assert (await client.get("/api/v1/files/library/project_file:pf_1/download", headers=hdr(u_org2))).status_code == 404
        assert (await client.get("/api/v1/files/library/ticket_comment:att_detached/download", headers=hdr(u_owner))).status_code == 404
        assert (await client.get("/api/v1/files/library/discussion_reply:att_d_detached/download", headers=hdr(u_owner))).status_code == 404

        # Authorized preview & download work with nosniff headers
        p_tkt = await client.get("/api/v1/files/library/ticket_attachment:att_tkt/preview", headers=hdr(u_viewer))
        assert p_tkt.status_code == 200
        assert p_tkt.headers.get("x-content-type-options") == "nosniff"
        assert "inline;" in (p_tkt.headers.get("content-disposition") or "")

        p_int_own = await client.get("/api/v1/files/library/ticket_comment:att_int_c/preview", headers=hdr(u_owner))
        assert p_int_own.status_code == 200
        assert p_int_own.text == "secret internal trace"

        # Unsupported preview (CSV is allowed plain text, so check unsupported on external link)
        assert (await client.get("/api/v1/files/library/external_link:pf_ext/preview", headers=hdr(u_owner))).status_code == 400

        # Search across filename, uploader, project key, TASK-, TCK-
        s_tck = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"search": "TCK-501"})
        assert s_tck.json()["total"] == 5
        s_tsk = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"search": "TASK-202"})
        assert [i["uid"] for i in s_tsk.json()["items"]] == ["task_attachment:ta_ws"]
        s_upl = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"search": "Ticket Reporter"})
        assert {i["uid"] for i in s_upl.json()["items"]} == {"ticket_attachment:att_tkt", "ticket_comment:att_pub_c"}

        # Source filter + pagination + stats scope
        f_disc = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"source": "discussion"})
        assert f_disc.json()["total"] == 3
        assert f_disc.json()["stats"]["total_files"] == 15  # stats remain org/project-scoped

        f_proj_stats = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"project_id": proj_rest})
        assert f_proj_stats.json()["stats"]["stats_scope"] == "project"
        assert f_proj_stats.json()["stats"]["total_files"] == 4

        p1 = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"page": 1, "page_size": 5, "sort_by": "newest"})
        p2 = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"page": 2, "page_size": 5, "sort_by": "newest"})
        assert p1.json()["total_pages"] == 3
        assert len(p1.json()["items"]) == 5
        assert len(p2.json()["items"]) == 5
        assert not ({i["uid"] for i in p1.json()["items"]} & {i["uid"] for i in p2.json()["items"]})


@pytest.mark.anyio
async def test_deletion_permissions_comment_reply_cascade_and_task_key_validation(central_env):
    sf = central_env["session_factory"]
    s3 = central_env["mock_s3"]
    hdr = central_env["headers"]
    u_owner = central_env["u_owner"]
    u_member = central_env["u_member"]
    u_viewer = central_env["u_viewer"]
    proj_pub = central_env["proj_pub"]

    async with sf() as db:
        tkt_ack = Ticket(
            id="tkt_ack_pending",
            ticket_number="TCK-601",
            title="Pending Ack Ticket",
            project_id=proj_pub,
            reporter_id=u_owner,
            assignee_id=u_member,
            ack_status="pending",
            created_at=_utc(1),
        )
        tsk = Task(id="tsk_del", task_number="TASK-601", title="Del Task", organization_id="org_1", project_id=proj_pub, created_at=_utc(1))
        disc = Discussion(id="disc_del", title="Del Disc", content="Body", project_id=proj_pub, author_id=u_member, created_at=_utc(1))
        dc = DiscussionComment(id="dc_del", discussion_id="disc_del", author_id=u_member, content="Reply with file", created_at=_utc(2))
        db.add_all([tkt_ack, tsk, disc, dc])

        k_tkt = build_ticket_attachment_key("org_1", "tkt_ack_pending", "att_ack_1", ".txt")
        k_disc = build_discussion_attachment_key("org_1", "disc_del", "att_dc_del", ".txt")
        k_tsk = build_task_attachment_key("org_1", proj_pub, "tsk_del", "ta_svg", "bad.svg")
        s3.put_object("test-bucket", k_tkt, b"ack attachment", "text/plain")
        s3.put_object("test-bucket", k_disc, b"reply attachment", "text/plain")
        s3.put_object("test-bucket", k_tsk, b"<svg><script>alert(1)</script></svg>", "image/svg+xml")

        tc_int_del = TicketComment(id="tc_int_del", ticket_id="tkt_ack_pending", author_id=u_owner, content="Secret", is_internal=True, created_at=_utc(3))
        db.add(tc_int_del)
        db.add_all(
            [
                TicketAttachment(id="att_ack_1", ticket_id="tkt_ack_pending", comment_id=None, uploader_id=u_member, filename="ack.txt", original_name="ack.txt", stored_name=k_tkt, content_type="text/plain", size_bytes=14, file_url="/api/v1/tickets/tkt_ack_pending/attachments/att_ack_1/download", created_at=_utc(4)),
                TicketAttachment(id="att_int_del", ticket_id="tkt_ack_pending", comment_id="tc_int_del", uploader_id=u_owner, filename="int.txt", original_name="int.txt", stored_name=k_tkt, content_type="text/plain", size_bytes=14, file_url="/api/v1/tickets/tkt_ack_pending/attachments/att_int_del/download", created_at=_utc(5)),
                TicketAttachment(id="att_dc_del", ticket_id=None, discussion_id="disc_del", discussion_comment_id="dc_del", uploader_id=u_member, filename="reply.txt", original_name="reply.txt", stored_name=k_disc, content_type="text/plain", size_bytes=16, file_url="/api/v1/discussions/disc_del/attachments/att_dc_del/download", created_at=_utc(6)),
                TaskAttachment(id="ta_svg", filename="bad.svg", file_size=36, mime_type="image/svg+xml", storage_key=k_tsk, task_id="tsk_del", uploader_id=u_owner, created_at=_utc(7)),
            ]
        )
        await db.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1. Task attachment legacy register rejects cross-tenant / avatar / wrong-task storage keys
        for bad_key in ("users/u_owner/avatars/pic.png", "org/org_2/projects/p2/tasks/tsk_del/attachments/a/f.txt", "tasks/other_task/f.txt"):
            r_bad = await client.post(
                "/api/v1/tasks/tsk_del/attachments",
                headers=hdr(u_owner),
                json={"filename": "f.txt", "file_size": 5, "mime_type": "text/plain", "storage_key": bad_key},
            )
            assert r_bad.status_code == 400
            assert r_bad.json()["detail"]["code"] == "invalid_storage_key"

        # 2. SVG preview rejected safely on both task endpoint and Central Files preview
        assert (await client.get("/api/v1/tasks/tsk_del/attachments/ta_svg/preview", headers=hdr(u_owner))).status_code == 400
        assert (await client.get("/api/v1/files/library/task_attachment:ta_svg/preview", headers=hdr(u_owner))).status_code == 400

        # 3. Pending ticket acknowledgment blocks assignee from deleting via Central Files too
        r_ack_blk = await client.delete("/api/v1/files/library/ticket_attachment:att_ack_1", headers=hdr(u_member))
        assert r_ack_blk.status_code == 409

        # 4. Viewer cannot delete any Central File
        assert (await client.delete("/api/v1/files/library/discussion_reply:att_dc_del", headers=hdr(u_viewer))).status_code == 403

        # 5. Deleting discussion reply removes its TicketAttachment cleanly (no detached row left behind)
        r_del_dc = await client.delete("/api/v1/discussions/disc_del/comments/dc_del", headers=hdr(u_member))
        assert r_del_dc.status_code == 200
        assert k_disc not in s3.objects

        async with sf() as db:
            rem_dc = (await db.execute(select(TicketAttachment).where(TicketAttachment.id == "att_dc_del"))).scalars().first()
            assert rem_dc is None

        # 6. Deleting ticket deletes internal comment attachments explicitly without detaching them to comment_id=None
        r_del_tkt = await client.delete("/api/v1/tickets/tkt_ack_pending", headers=hdr(u_owner))
        assert r_del_tkt.status_code == 200
        async with sf() as db:
            rem_tkt_atts = (await db.execute(select(TicketAttachment).where(TicketAttachment.id.in_(["att_ack_1", "att_int_del"])))).scalars().all()
            assert rem_tkt_atts == []


@pytest.mark.anyio
async def test_postgresql_sql_compilation_and_handoff_id_stability(central_env):
    from sqlalchemy import func
    from sqlalchemy.dialects import postgresql
    from backend.app.services.central_files_service import _build_unified_subquery

    sf = central_env["session_factory"]
    s3 = central_env["mock_s3"]
    hdr = central_env["headers"]
    u_owner = central_env["u_owner"]
    u_member = central_env["u_member"]
    proj_pub = central_env["proj_pub"]

    # 1. Verify PostgreSQL dialect compilation for UNION ALL, typed NULL casts, and DISTINCT ORDER BY
    async with sf() as db:
        owner_obj = (await db.execute(select(User).where(User.id == u_owner))).scalar_one()
        subq = _build_unified_subquery(owner_obj, "org_1", "owner")
        sort_name_expr = func.lower(func.coalesce(User.display_name, User.full_name, User.email)).label("sort_name")
        distinct_stmt = (
            select(User.id, User.full_name, User.display_name, User.email, sort_name_expr)
            .select_from(subq)
            .join(User, User.id == subq.c.uploader_id)
            .distinct()
            .order_by(sort_name_expr.asc())
        )
        compiled_distinct = str(distinct_stmt.compile(dialect=postgresql.dialect()))
        assert "SELECT DISTINCT" in compiled_distinct
        assert "sort_name" in compiled_distinct.split("FROM")[0]

        union_stmt = (
            select(subq)
            .where(subq.c.name.ilike("%test%"))
            .order_by(subq.c.is_pinned.desc(), subq.c.created_at.desc())
            .limit(25)
            .offset(0)
        )
        compiled_union = str(union_stmt.compile(dialect=postgresql.dialect()))
        assert "UNION ALL" in compiled_union
        assert "CAST(NULL AS VARCHAR)" in compiled_union
        assert "ILIKE" in compiled_union

        # 2. Verify UID remains valid if an attachment's handoff classification shifts between list & action
        tkt = Ticket(
            id="tkt_shift",
            ticket_number="TCK-701",
            title="Shift Ticket",
            project_id=proj_pub,
            reporter_id=u_owner,
            assignee_id=u_member,
            ack_status="accepted",
            created_at=_utc(1),
        )
        ts = _utc(2)
        comm = TicketComment(id="tc_shift", ticket_id="tkt_shift", author_id=u_member, content="Handing over", is_internal=False, created_at=ts)
        k_shift = build_ticket_attachment_key("org_1", "tkt_shift", "att_shift", ".txt")
        s3.put_object("test-bucket", k_shift, b"shift payload", "text/plain")
        att = TicketAttachment(
            id="att_shift",
            ticket_id="tkt_shift",
            comment_id="tc_shift",
            uploader_id=u_member,
            filename="shift.txt",
            original_name="shift.txt",
            stored_name=k_shift,
            content_type="text/plain",
            size_bytes=13,
            file_url="/api/v1/tickets/tkt_shift/attachments/att_shift/download",
            created_at=_utc(3),
        )
        db.add_all([tkt, comm, att])
        await db.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Initially listed as ticket_comment:att_shift
        r_before = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"search": "TCK-701"})
        assert [i["uid"] for i in r_before.json()["items"]] == ["ticket_comment:att_shift"]

        # Handoff record arrives matching the comment -> now listed as ticket_handoff:att_shift
        async with sf() as db:
            db.add(
                TicketHandoff(
                    id="th_shift",
                    ticket_id="tkt_shift",
                    from_user_id=u_member,
                    to_user_id=u_owner,
                    message="Handing over",
                    status_before="in_progress",
                    status_after="passed",
                    kind="pass",
                    created_at=ts,
                )
            )
            await db.commit()

        r_after = await client.get("/api/v1/files/library", headers=hdr(u_owner), params={"search": "TCK-701"})
        assert [i["uid"] for i in r_after.json()["items"]] == ["ticket_handoff:att_shift"]

        # BOTH old UID (ticket_comment:att_shift) and new UID (ticket_handoff:att_shift) resolve preview, download, and delete
        assert (await client.get("/api/v1/files/library/ticket_comment:att_shift/preview", headers=hdr(u_owner))).status_code == 200
        assert (await client.get("/api/v1/files/library/ticket_handoff:att_shift/download", headers=hdr(u_owner))).status_code == 200
        # Cross-module prefix (discussion_post:att_shift) MUST fail with 404
        assert (await client.get("/api/v1/files/library/discussion_post:att_shift/download", headers=hdr(u_owner))).status_code == 404
        # Delete using previously cached ticket_comment UID works cleanly
        assert (await client.delete("/api/v1/files/library/ticket_comment:att_shift", headers=hdr(u_owner))).status_code == 200
