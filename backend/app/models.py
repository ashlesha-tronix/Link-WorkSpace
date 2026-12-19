import uuid
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy import CheckConstraint, String, Text, Boolean, Integer, Date, DateTime, ForeignKey, Index, text, UniqueConstraint, JSON, func
from sqlalchemy.orm import Mapped, mapped_column, relationship, synonym
from backend.app.database import Base


def generate_uuid() -> str:
    return str(uuid.uuid4())


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Organization(Base):
    __tablename__ = "organizations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    logo_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    industry: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    industry_other: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    size_range: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    plan: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, default=None)
    support_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, default=None)
    created_by: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=True)

    users: Mapped[list["User"]] = relationship(back_populates="organization", foreign_keys="[User.organization_id]")
    memberships: Mapped[list["Membership"]] = relationship(back_populates="organization", cascade="all, delete-orphan")
    projects: Mapped[list["Project"]] = relationship(back_populates="organization", cascade="all, delete-orphan")
    join_codes: Mapped[list["OrganizationJoinCode"]] = relationship(back_populates="organization", cascade="all, delete-orphan")
    join_requests: Mapped[list["JoinRequest"]] = relationship(back_populates="organization", cascade="all, delete-orphan")


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    hashed_password: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    auth_provider: Mapped[str] = mapped_column(
        String(32), default="local", server_default=text("'local'"), nullable=False
    )
    google_sub: Mapped[Optional[str]] = mapped_column(String(255), unique=True, index=True, nullable=True)
    google_linked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    role: Mapped[str] = mapped_column(String(50), default="member")  # owner, admin, manager, member
    title: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)  # Lead Architect, Project Manager, etc.
    avatar_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    department: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    slack_handle: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    timezone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    last_active_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    on_call_role: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    notification_preferences: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    onboarding_completed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    verification_token_hash: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    verification_token_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reset_token_hash: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    reset_token_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    refresh_token_hash: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    organization_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    organization: Mapped[Optional["Organization"]] = relationship(back_populates="users", foreign_keys=[organization_id])
    memberships: Mapped[list["Membership"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    project_memberships: Mapped[list["ProjectMember"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    led_projects: Mapped[list["Project"]] = relationship("Project", back_populates="lead", foreign_keys="[Project.lead_id]")

    __table_args__ = (
        Index("uq_users_email_lower", func.lower(email), unique=True),
    )


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    key: Mapped[str] = mapped_column(String(20), default="PROJ", index=True, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="active")  # active, planning, on_hold, completed, archived
    icon: Mapped[str] = mapped_column(String(50), default="rocket_launch")
    color: Mapped[str] = mapped_column(String(50), default="bg-btn-primary")
    visibility: Mapped[str] = mapped_column(String(50), default="organization")  # organization, restricted
    sla_tier: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, default=None)
    sla_policy_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="inherit_workspace",
        server_default=text("'inherit_workspace'"),
    )
    lead_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    start_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    target_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    organization: Mapped["Organization"] = relationship(back_populates="projects")
    lead: Mapped[Optional["User"]] = relationship("User", back_populates="led_projects", foreign_keys=[lead_id])
    members: Mapped[list["ProjectMember"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    invitations: Mapped[list["ProjectInvitation"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    tickets: Mapped[list["Ticket"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    tasks: Mapped[list["Task"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    sprints: Mapped[list["ProjectSprint"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    milestones: Mapped[list["ProjectMilestone"]] = relationship(back_populates="project", cascade="all, delete-orphan")
    sla_policy: Mapped[Optional["ProjectSLAPolicy"]] = relationship(
        "ProjectSLAPolicy", back_populates="project", uselist=False, cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("ix_projects_org_archived_updated", "organization_id", "is_archived", "updated_at"),
        Index("ix_projects_org_visibility", "organization_id", "visibility"),
    )


class ProjectMember(Base):
    __tablename__ = "project_members"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    role: Mapped[str] = mapped_column(String(50), default="developer")  # owner, lead, maintainer, developer, qa, viewer, admin
    access_scope: Mapped[str] = mapped_column(String(100), default="Full Repository Write Access")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (
        UniqueConstraint("project_id", "user_id", name="uq_project_members_project_user"),
        Index("ix_project_members_user_id", "user_id"),
    )

    project: Mapped["Project"] = relationship(back_populates="members")
    user: Mapped["User"] = relationship(back_populates="project_memberships")


class ProjectInvitation(Base):
    __tablename__ = "project_invitations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id"), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(50), default="viewer")
    invited_by_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="pending")  # pending, accepted, revoked
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    project: Mapped["Project"] = relationship(back_populates="invitations")
    invited_by: Mapped[Optional["User"]] = relationship("User")


class ProjectSprint(Base):
    __tablename__ = "project_sprints"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="active", server_default="active")  # planned, active, completed
    start_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    end_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    target_points: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    completed_points: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, server_default=text("now()"))

    project: Mapped["Project"] = relationship(back_populates="sprints")


class ProjectMilestone(Base):
    __tablename__ = "project_milestones"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="planned", server_default="planned")  # planned, on_track, at_risk, completed, overdue
    progress_pct: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    due_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    owner_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, server_default=text("now()"))

    project: Mapped["Project"] = relationship(back_populates="milestones")
    owner: Mapped[Optional["User"]] = relationship("User")


class Ticket(Base):
    __tablename__ = "tickets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    ticket_number: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    severity: Mapped[str] = mapped_column(String(50), default="major")  # blocker, critical, major, minor
    status: Mapped[str] = mapped_column(String(50), default="open")     # open, wip, on_hold, resolved, closed
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id"), nullable=False)
    assignee_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    reporter_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    deadline: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    response_deadline: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    first_response_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    total_paused_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    sla_cycle_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    sla_policy_snapshot: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    steps_to_reproduce: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    diagnostic_trace: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    rca_trigger: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    rca_mitigation: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    rca_action_items: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    version: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, default=0, server_default=text("0"))
    task_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True)
    ack_status: Mapped[str] = mapped_column(String(20), default="accepted", server_default=text("'accepted'"), nullable=False, index=True)
    assigned_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    assigned_by: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    ack_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    work_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    declined_by_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    decline_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    ack_overdue_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    project: Mapped["Project"] = relationship(back_populates="tickets")
    assignee: Mapped[Optional["User"]] = relationship("User", foreign_keys=[assignee_id], lazy="selectin")
    reporter: Mapped[Optional["User"]] = relationship("User", foreign_keys=[reporter_id], lazy="selectin")
    assigner: Mapped[Optional["User"]] = relationship("User", foreign_keys=[assigned_by], lazy="selectin")
    declined_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[declined_by_id], lazy="noload")
    task: Mapped[Optional["Task"]] = relationship("Task", foreign_keys=[task_id], back_populates="tickets", lazy="selectin")
    comments: Mapped[list["TicketComment"]] = relationship(back_populates="ticket", cascade="all, delete-orphan", lazy="selectin")
    attachments: Mapped[list["TicketAttachment"]] = relationship(back_populates="ticket", cascade="all, delete-orphan", lazy="selectin")
    activities: Mapped[list["TicketActivity"]] = relationship(back_populates="ticket", cascade="all, delete-orphan", lazy="selectin")
    handoffs: Mapped[list["TicketHandoff"]] = relationship(back_populates="ticket", cascade="all, delete-orphan", lazy="selectin")
    assignment_histories: Mapped[list["TicketAssignmentHistory"]] = relationship(
        "TicketAssignmentHistory",
        back_populates="ticket",
        cascade="all, delete-orphan",
        lazy="noload",
        order_by="TicketAssignmentHistory.cycle_number",
    )
    sla_alert_events: Mapped[list["TicketSLAAlertEvent"]] = relationship(
        "TicketSLAAlertEvent", back_populates="ticket", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("ix_tickets_assignee_ack_status", "assignee_id", "ack_status", "status"),
        Index("ix_tickets_project_created_at", "project_id", "created_at"),
        Index("ix_tickets_deadline", "deadline"),
        Index("ix_tickets_reporter_id", "reporter_id"),
    )

    @property
    def is_breached(self) -> bool:
        from backend.app.services.sla import is_active_sla_breach
        return is_active_sla_breach(self)

    @property
    def breached_at(self) -> Optional[datetime]:
        from backend.app.services.sla import check_ticket_sla_breach
        return check_ticket_sla_breach(self).breached_at

    @property
    def overrun_duration(self) -> Optional[str]:
        from backend.app.services.sla import check_ticket_sla_breach
        return check_ticket_sla_breach(self).overrun_duration

    @property
    def overrun_seconds(self) -> Optional[int]:
        from backend.app.services.sla import check_ticket_sla_breach
        return check_ticket_sla_breach(self).overrun_seconds

    @property
    def is_overdue(self) -> bool:
        from backend.app.services.sla import compute_ticket_ack_info
        return compute_ticket_ack_info(self).is_overdue

    @property
    def awaiting_seconds(self) -> int:
        from backend.app.services.sla import compute_ticket_ack_info
        return compute_ticket_ack_info(self).awaiting_seconds

    @property
    def ack_limit_minutes(self) -> Optional[int]:
        from backend.app.services.sla import compute_ticket_ack_info
        return compute_ticket_ack_info(self).limit_minutes


class TicketComment(Base):
    __tablename__ = "ticket_comments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    ticket_id: Mapped[str] = mapped_column(String(36), ForeignKey("tickets.id"), nullable=False)
    author_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    is_internal: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    ticket: Mapped["Ticket"] = relationship(back_populates="comments")
    author: Mapped["User"] = relationship("User")
    attachments: Mapped[list["TicketAttachment"]] = relationship(
        "TicketAttachment",
        back_populates="comment",
        cascade="all, delete-orphan",
        lazy="selectin",
        overlaps="attachments,ticket",
    )

    __table_args__ = (
        Index("ix_ticket_comments_ticket_created", "ticket_id", "created_at"),
    )


ATTACHMENT_SCOPE_TICKET_DIRECT = "ticket_direct"
ATTACHMENT_SCOPE_PENDING_COMMENT = "pending_comment"
ATTACHMENT_SCOPE_TICKET_COMMENT_PUBLIC = "ticket_comment_public"
ATTACHMENT_SCOPE_TICKET_COMMENT_INTERNAL = "ticket_comment_internal"
ATTACHMENT_SCOPE_PENDING_DISCUSSION = "pending_discussion"
ATTACHMENT_SCOPE_DISCUSSION_POST = "discussion_post"
ATTACHMENT_SCOPE_DISCUSSION_REPLY = "discussion_reply"
ATTACHMENT_SCOPE_LEGACY_UNVERIFIED = "legacy_unverified"

VALID_TICKET_EXPOSED_ATTACHMENT_SCOPES = (
    ATTACHMENT_SCOPE_TICKET_DIRECT,
    ATTACHMENT_SCOPE_TICKET_COMMENT_PUBLIC,
    ATTACHMENT_SCOPE_TICKET_COMMENT_INTERNAL,
)
VALID_DISCUSSION_EXPOSED_ATTACHMENT_SCOPES = (
    ATTACHMENT_SCOPE_DISCUSSION_POST,
    ATTACHMENT_SCOPE_DISCUSSION_REPLY,
)


def _infer_orm_attachment_scope(context) -> str:
    """Fallback provenance inference for direct ORM construction in internal helpers/tests."""
    params = context.get_current_parameters() if context is not None else {}
    ticket_id = params.get("ticket_id")
    comment_id = params.get("comment_id")
    discussion_id = params.get("discussion_id")
    discussion_comment_id = params.get("discussion_comment_id")
    if discussion_id is not None and ticket_id is None:
        return (
            ATTACHMENT_SCOPE_DISCUSSION_REPLY
            if discussion_comment_id is not None
            else ATTACHMENT_SCOPE_DISCUSSION_POST
        )
    if ticket_id is not None and discussion_id is None:
        return (
            ATTACHMENT_SCOPE_TICKET_COMMENT_PUBLIC
            if comment_id is not None
            else ATTACHMENT_SCOPE_TICKET_DIRECT
        )
    if ticket_id is None and discussion_id is None:
        return ATTACHMENT_SCOPE_PENDING_DISCUSSION
    return ATTACHMENT_SCOPE_LEGACY_UNVERIFIED


class TicketAttachment(Base):
    __tablename__ = "ticket_attachments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    ticket_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("tickets.id"), nullable=True)
    comment_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("ticket_comments.id", ondelete="CASCADE"), nullable=True)
    discussion_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("discussions.id", ondelete="CASCADE"), nullable=True)
    discussion_comment_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("discussion_comments.id", ondelete="CASCADE"), nullable=True)
    uploader_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    attachment_scope: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default=_infer_orm_attachment_scope,
        server_default=text("'legacy_unverified'"),
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    original_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    stored_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    content_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    file_type: Mapped[str] = mapped_column(String(100), default="log")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    file_url: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (
        Index("ix_ticket_attachments_ticket_id_created_at", "ticket_id", "created_at"),
        Index("ix_ticket_attachments_discussion_id_created_at", "discussion_id", "created_at"),
        Index("ix_ticket_attachments_scope", "attachment_scope"),
    )

    ticket: Mapped[Optional["Ticket"]] = relationship(back_populates="attachments")
    uploader: Mapped["User"] = relationship("User")
    comment: Mapped[Optional["TicketComment"]] = relationship("TicketComment", back_populates="attachments")
    discussion: Mapped[Optional["Discussion"]] = relationship("Discussion", foreign_keys=[discussion_id])
    discussion_comment: Mapped[Optional["DiscussionComment"]] = relationship("DiscussionComment", foreign_keys=[discussion_comment_id])

    @property
    def name(self) -> str:
        return self.original_name or self.filename

    @name.setter
    def name(self, val: str) -> None:
        self.filename = val
        self.original_name = val


class TicketHandoff(Base):
    __tablename__ = "ticket_handoffs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    ticket_id: Mapped[str] = mapped_column(String(36), ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False)
    from_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    to_user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status_before: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    status_after: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), default="pass", server_default=text("'pass'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (
        Index("ix_ticket_handoffs_ticket_id_created_at", "ticket_id", "created_at"),
    )

    ticket: Mapped["Ticket"] = relationship(back_populates="handoffs")
    from_user: Mapped["User"] = relationship("User", foreign_keys=[from_user_id], lazy="selectin")
    to_user: Mapped["User"] = relationship("User", foreign_keys=[to_user_id], lazy="selectin")


class TicketActivity(Base):
    __tablename__ = "ticket_activities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    ticket_id: Mapped[str] = mapped_column(String(36), ForeignKey("tickets.id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    old_value: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    new_value: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    ticket: Mapped["Ticket"] = relationship(back_populates="activities")
    actor: Mapped["User"] = relationship("User")

    __table_args__ = (
        Index("ix_ticket_activities_ticket_created", "ticket_id", "created_at"),
    )


class TicketAssignmentHistory(Base):
    __tablename__ = "ticket_assignment_histories"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    ticket_id: Mapped[str] = mapped_column(String(36), ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    cycle_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    assignment_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="assign")
    assignee_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    assigned_by_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    assignment_key: Mapped[str] = mapped_column(String(160), nullable=False)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    ack_target_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ack_deadline: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    responded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    response_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    was_overdue: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    decline_reason: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    ticket: Mapped["Ticket"] = relationship("Ticket", back_populates="assignment_histories")
    assignee: Mapped[Optional["User"]] = relationship("User", foreign_keys=[assignee_id], lazy="noload")
    assigned_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[assigned_by_id], lazy="noload")

    __table_args__ = (
        Index("ix_ticket_assignment_histories_ticket_cycle", "ticket_id", "cycle_number"),
        Index("ix_ticket_assignment_histories_org_outcome", "organization_id", "outcome"),
    )


class Discussion(Base):
    __tablename__ = "discussions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id"), nullable=False)
    author_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(50), default="general")  # announcement, rfc, question, general
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    is_resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    reactions: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default="{}")  # JSON string of reactions: {"👍": 4, "🚀": 3}
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), onupdate=utc_now)

    __table_args__ = (
        Index("ix_discussions_project_pinned_created", "project_id", "is_pinned", "created_at"),
    )

    project: Mapped["Project"] = relationship("Project")
    author: Mapped["User"] = relationship("User")
    comments: Mapped[list["DiscussionComment"]] = relationship(back_populates="discussion", cascade="all, delete-orphan")
    attachments: Mapped[list["TicketAttachment"]] = relationship("TicketAttachment", primaryjoin="and_(Discussion.id==TicketAttachment.discussion_id, TicketAttachment.discussion_comment_id.is_(None), TicketAttachment.attachment_scope=='discussion_post')", cascade="all, delete-orphan", overlaps="discussion")


class DiscussionComment(Base):
    __tablename__ = "discussion_comments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    discussion_id: Mapped[str] = mapped_column(String(36), ForeignKey("discussions.id"), nullable=False)
    author_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (
        Index("ix_discussion_comments_disc_created", "discussion_id", "created_at"),
    )

    discussion: Mapped["Discussion"] = relationship(back_populates="comments")
    author: Mapped["User"] = relationship("User")
    attachments: Mapped[list["TicketAttachment"]] = relationship("TicketAttachment", foreign_keys="[TicketAttachment.discussion_comment_id]", cascade="all, delete-orphan", overlaps="discussion_comment")


class ProjectFile(Base):
    __tablename__ = "project_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id"), nullable=False)
    uploader_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_type: Mapped[str] = mapped_column(String(50), default="document")  # document, design, schema, media, archive
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    file_url: Mapped[str] = mapped_column(String(500), default="")
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    linked_task_number: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    project: Mapped["Project"] = relationship("Project")
    uploader: Mapped["User"] = relationship("User")


class ProjectActivity(Base):
    __tablename__ = "project_activities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    project_id: Mapped[str] = mapped_column(String(36), ForeignKey("projects.id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)  # status_change, task_created, pr_merged, milestone_updated, etc.
    category: Mapped[str] = mapped_column(String(50), default="tasks")  # tasks, tickets, members, files, discussions
    target_type: Mapped[str] = mapped_column(String(50), default="task")  # task, ticket, file, member
    target_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    target_title: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON or descriptive text
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    project: Mapped["Project"] = relationship("Project")
    actor: Mapped["User"] = relationship("User")


# ---------------------------------------------------------------------------
# Task models — Batch 3
# ---------------------------------------------------------------------------

class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    task_number: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False, default="TASK-101")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # status: todo | in_progress | in_review | done | cancelled
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="todo")
    # priority: low | medium | high | urgent
    priority: Mapped[str] = mapped_column(String(50), nullable=False, default="medium")
    # type: feature | bug | chore | spike | epic
    task_type: Mapped[str] = mapped_column(String(50), nullable=False, default="feature")
    story_points: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    due_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    project_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("projects.id"), nullable=True)
    assignee_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    reporter_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=False)

    # Synonym for backwards-compatibility with assigned_to_id
    assigned_to_id = synonym("assignee_id")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    project: Mapped[Optional["Project"]] = relationship(back_populates="tasks")
    assignee: Mapped[Optional["User"]] = relationship("User", foreign_keys=[assignee_id])
    reporter: Mapped[Optional["User"]] = relationship("User", foreign_keys=[reporter_id])
    comments: Mapped[list["TaskComment"]] = relationship(back_populates="task", cascade="all, delete-orphan")
    attachments: Mapped[list["TaskAttachment"]] = relationship(back_populates="task", cascade="all, delete-orphan")
    activities: Mapped[list["TaskActivity"]] = relationship(back_populates="task", cascade="all, delete-orphan")
    tickets: Mapped[list["Ticket"]] = relationship(back_populates="task")

    __table_args__ = (
        Index("ix_tasks_org_assignee_status", "organization_id", "assignee_id", "status"),
        Index("ix_tasks_org_created_at", "organization_id", "created_at"),
    )


class TaskActivity(Base):
    __tablename__ = "task_activities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False)
    organization_id: Mapped[str] = mapped_column(String(36), nullable=False)
    actor_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    field_name: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    old_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    new_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    meta: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, server_default=text("now()"))

    __table_args__ = (
        Index("ix_task_activities_task_id_created_at", "task_id", "created_at"),
        Index("ix_task_activities_organization_id_created_at", "organization_id", "created_at"),
    )

    task: Mapped["Task"] = relationship(back_populates="activities")
    actor: Mapped[Optional["User"]] = relationship("User", foreign_keys=[actor_id])


class TaskComment(Base):
    __tablename__ = "task_comments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("tasks.id"), nullable=False)
    author_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), onupdate=utc_now)

    task: Mapped["Task"] = relationship(back_populates="comments")
    author: Mapped["User"] = relationship("User")

    __table_args__ = (
        Index("ix_task_comments_task_created", "task_id", "created_at"),
    )


class TaskAttachment(Base):
    __tablename__ = "task_attachments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False, default="application/octet-stream")
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)   # S3 key / path
    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("tasks.id"), nullable=False)
    uploader_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (
        Index("ix_task_attachments_task_created", "task_id", "created_at"),
    )

    task: Mapped["Task"] = relationship(back_populates="attachments")
    uploader: Mapped["User"] = relationship("User")


# ---------------------------------------------------------------------------
# Persistent Notification & Workspace Settings models (P1 Architecture)
# ---------------------------------------------------------------------------

class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False, index=True)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(50), nullable=False, default="system")
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    actor_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    target_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    target_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    target_route: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    user: Mapped["User"] = relationship("User", foreign_keys=[user_id])
    actor: Mapped[Optional["User"]] = relationship("User", foreign_keys=[actor_id])

    __table_args__ = (
        Index("ix_notifications_user_org_read_created", "user_id", "organization_id", "is_read", "created_at"),
    )


class WorkspaceSetting(Base):
    __tablename__ = "workspace_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), unique=True, index=True, nullable=False)
    working_schedule: Mapped[str] = mapped_column(String(255), default="24x7 Continuous Tier-1 Operations")
    timezone: Mapped[str] = mapped_column(String(100), default="UTC")
    holidays_observed: Mapped[int] = mapped_column(Integer, default=10)
    pause_on_hold: Mapped[bool] = mapped_column(Boolean, default=True)
    sla_config: Mapped[str] = mapped_column(Text, default="{}")
    notification_config: Mapped[str] = mapped_column(Text, default="{}")
    appearance_config: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    organization: Mapped["Organization"] = relationship("Organization")


class UserInvitation(Base):
    __tablename__ = "user_invitations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(50), default="member")
    token: Mapped[Optional[str]] = mapped_column(String(128), unique=True, index=True, nullable=True)
    token_hash: Mapped[Optional[str]] = mapped_column(String(64), unique=True, index=True, nullable=True)
    invited_by_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="pending")  # pending, accepted, expired, revoked
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_by_user_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    project_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    note: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    delivery_channel: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    verifies_email_on_accept: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    organization: Mapped["Organization"] = relationship("Organization")
    invited_by: Mapped["User"] = relationship("User", foreign_keys=[invited_by_id])
    accepted_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[accepted_by_user_id])
    revoked_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[revoked_by_id])


class RCARecord(Base):
    __tablename__ = "rca_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    ticket_id: Mapped[str] = mapped_column(String(36), ForeignKey("tickets.id"), unique=True, index=True, nullable=False)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id"), nullable=False, index=True)
    author_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    incident_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    severity: Mapped[str] = mapped_column(String(50), default="critical")
    five_whys: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default="[]")
    root_cause: Mapped[str] = mapped_column(Text, nullable=False)
    immediate_mitigation: Mapped[str] = mapped_column(Text, nullable=False)
    preventative_actions: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default="[]")
    impact_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    timeline: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    current_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    submitted_by_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    review_feedback: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="draft")  # draft, under_review, approved, closed
    approved_by_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    ticket: Mapped["Ticket"] = relationship("Ticket")
    author: Mapped["User"] = relationship("User", foreign_keys=[author_id])
    submitted_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[submitted_by_id])
    reviewed_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[reviewed_by_id])
    approved_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[approved_by_id])
    versions: Mapped[list["RCAVersion"]] = relationship(
        "RCAVersion",
        back_populates="rca",
        cascade="all, delete-orphan",
        order_by="desc(RCAVersion.version_number)",
    )


class RCAVersion(Base):
    __tablename__ = "rca_versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    rca_id: Mapped[str] = mapped_column(String(36), ForeignKey("rca_records.id", ondelete="CASCADE"), nullable=False, index=True)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    severity: Mapped[str] = mapped_column(String(50), nullable=False, default="critical")
    incident_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    impact_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    five_whys: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default="[]")
    root_cause: Mapped[str] = mapped_column(Text, nullable=False)
    immediate_mitigation: Mapped[str] = mapped_column(Text, nullable=False)
    preventative_actions: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default="[]")
    timeline: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    author_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    submitted_by_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    review_status: Mapped[str] = mapped_column(String(50), nullable=False, default="under_review", server_default=text("'under_review'"))
    reviewed_by_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    review_feedback: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("rca_id", "version_number", name="uq_rca_versions_rca_version"),
        Index("ix_rca_versions_rca_version_desc", "rca_id", "version_number"),
    )

    rca: Mapped["RCARecord"] = relationship("RCARecord", back_populates="versions")
    author: Mapped["User"] = relationship("User", foreign_keys=[author_id])
    submitted_by: Mapped["User"] = relationship("User", foreign_keys=[submitted_by_id])
    reviewed_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[reviewed_by_id])


class SupportRequest(Base):
    __tablename__ = "support_requests"
    __table_args__ = (
        UniqueConstraint("user_id", "client_request_key", name="uq_support_requests_user_client_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    reference_code: Mapped[Optional[str]] = mapped_column(String(32), unique=True, index=True, nullable=True)
    support_type: Mapped[str] = mapped_column(String(32), default="technical", server_default="technical", nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="open", server_default="open")
    recipient_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    recipient_delivery_state: Mapped[str] = mapped_column(String(32), default="queued", server_default="queued", nullable=False)
    recipient_message_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    recipient_delivery_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    recipient_last_error: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    requester_delivery_state: Mapped[str] = mapped_column(String(32), default="queued", server_default="queued", nullable=False)
    requester_message_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    requester_delivery_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    requester_last_error: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    client_request_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, server_default=text("now()"))
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=True)

    user: Mapped["User"] = relationship("User")
    organization: Mapped["Organization"] = relationship("Organization")


# ---------------------------------------------------------------------------
# Organization Onboarding & Membership Models (Phase 1)
# ---------------------------------------------------------------------------

class Membership(Base):
    __tablename__ = "memberships"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="member")  # owner, admin, member
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="active", index=True)  # active, suspended
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    __table_args__ = (
        UniqueConstraint("user_id", "organization_id", name="uq_memberships_user_org"),
        Index("ix_memberships_org_status", "organization_id", "status"),
    )

    user: Mapped["User"] = relationship("User", back_populates="memberships")
    organization: Mapped["Organization"] = relationship("Organization", back_populates="memberships")


class OrganizationJoinCode(Base):
    __tablename__ = "organization_join_codes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    code_hash: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    max_uses: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    organization: Mapped["Organization"] = relationship("Organization", back_populates="join_codes")
    creator: Mapped[Optional["User"]] = relationship("User", foreign_keys=[created_by])


class JoinRequest(Base):
    __tablename__ = "join_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    organization_id: Mapped[str] = mapped_column(String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="pending", index=True)  # pending, approved, rejected, cancelled, expired
    message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    decided_by: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)

    user: Mapped["User"] = relationship("User", foreign_keys=[user_id])
    organization: Mapped["Organization"] = relationship("Organization", back_populates="join_requests")
    decider: Mapped[Optional["User"]] = relationship("User", foreign_keys=[decided_by])


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    organization_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True)
    actor_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)

    organization: Mapped[Optional["Organization"]] = relationship("Organization")
    actor: Mapped[Optional["User"]] = relationship("User", foreign_keys=[actor_id])


class ProjectSLAPolicy(Base):
    __tablename__ = "project_sla_policies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    organization_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    sla_config: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    updated_by_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    project: Mapped["Project"] = relationship("Project", back_populates="sla_policy")
    organization: Mapped["Organization"] = relationship("Organization")
    updated_by: Mapped[Optional["User"]] = relationship("User", foreign_keys=[updated_by_id])


class TicketSLAAlertEvent(Base):
    __tablename__ = "ticket_sla_alert_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    organization_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ticket_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False
    )
    sla_cycle_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    milestone: Mapped[str] = mapped_column(String(20), nullable=False)  # response | resolution
    alert_level: Mapped[str] = mapped_column(String(20), nullable=False)  # warning | urgent | breach
    triggered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    __table_args__ = (
        CheckConstraint("milestone IN ('response', 'resolution')", name="ck_sla_alert_milestone"),
        CheckConstraint("alert_level IN ('warning', 'urgent', 'breach')", name="ck_sla_alert_level"),
        UniqueConstraint(
            "ticket_id",
            "sla_cycle_version",
            "milestone",
            "alert_level",
            name="uq_ticket_sla_alert_event_cycle",
        ),
        Index("ix_ticket_sla_alert_events_ticket_cycle", "ticket_id", "sla_cycle_version"),
        Index("ix_ticket_sla_alert_events_org_triggered", "organization_id", "triggered_at"),
    )

    ticket: Mapped["Ticket"] = relationship("Ticket", back_populates="sla_alert_events")
    organization: Mapped["Organization"] = relationship("Organization")


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    device_label: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    ip_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    revoked_reason: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    user: Mapped["User"] = relationship("User")
    refresh_tokens: Mapped[list["AuthRefreshToken"]] = relationship(
        "AuthRefreshToken", back_populates="session", cascade="all, delete-orphan"
    )


class AuthRefreshToken(Base):
    __tablename__ = "auth_refresh_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("auth_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    session: Mapped["AuthSession"] = relationship("AuthSession", back_populates="refresh_tokens")
    user: Mapped["User"] = relationship("User")


class Team(Base):
    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    organization_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    lead_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_by_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=True
    )

    organization: Mapped["Organization"] = relationship("Organization")
    lead: Mapped[Optional["User"]] = relationship("User", foreign_keys=[lead_id])
    members: Mapped[list["TeamMember"]] = relationship(
        "TeamMember", back_populates="team", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("uq_teams_org_name_lower", "organization_id", func.lower(name), unique=True),
        Index("ix_teams_org_created_at", "organization_id", "created_at"),
    )


class TeamMember(Base):
    __tablename__ = "team_members"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    team_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    organization_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    added_by_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    team: Mapped["Team"] = relationship("Team", back_populates="members")
    user: Mapped["User"] = relationship("User", foreign_keys=[user_id])

    __table_args__ = (
        UniqueConstraint("team_id", "user_id", name="uq_team_members_team_user"),
        Index("ix_team_members_org_user", "organization_id", "user_id"),
    )


class OAuthLoginState(Base):
    __tablename__ = "oauth_login_states"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    nonce_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    code_verifier: Mapped[str] = mapped_column(String(255), nullable=False)
    browser_binding_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False, default="login")
    target_user_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    post_auth_redirect: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    pending_google_sub: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    pending_google_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    accepted_terms_policy_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    accepted_privacy_policy_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    consumed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class LegalPolicy(Base):
    __tablename__ = "legal_policies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    policy_type: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    effective_date: Mapped[datetime] = mapped_column(Date, nullable=False)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    governing_law: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    jurisdiction: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    contact_email: Mapped[str] = mapped_column(String(255), nullable=False)
    content_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"), nullable=False)
    requires_reacceptance: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False)
    approved_by: Mapped[str] = mapped_column(String(255), nullable=False)
    approval_reference: Mapped[str] = mapped_column(String(255), nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("policy_type", "version", name="uq_legal_policies_type_version"),
        CheckConstraint("policy_type IN ('terms', 'privacy')", name="ck_legal_policies_type"),
        Index("ix_legal_policies_type_active", "policy_type", "is_active"),
        Index(
            "uq_legal_policies_active_type",
            "policy_type",
            unique=True,
            postgresql_where=text("is_active = true"),
            sqlite_where=text("is_active = 1"),
        ),
    )


class UserPolicyAcceptance(Base):
    __tablename__ = "user_policy_acceptances"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    policy_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("legal_policies.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    policy_type: Mapped[str] = mapped_column(String(32), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(32), nullable=False)
    acceptance_source: Mapped[str] = mapped_column(String(64), nullable=False)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    user: Mapped["User"] = relationship("User")
    policy: Mapped["LegalPolicy"] = relationship("LegalPolicy")

    __table_args__ = (
        UniqueConstraint("user_id", "policy_id", name="uq_user_policy_acceptances_user_policy"),
        CheckConstraint("policy_type IN ('terms', 'privacy')", name="ck_user_policy_acceptances_type"),
        Index("ix_user_policy_acceptances_user_type", "user_id", "policy_type"),
    )


