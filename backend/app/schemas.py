import html
import re
from datetime import datetime
from typing import Optional, List, Dict, Any, Literal
from pydantic import (
    BaseModel, EmailStr, ConfigDict, Field,
    field_validator, model_validator, ValidationInfo, field_serializer
)
from backend.app.core.security import validate_password_strength
from backend.app.utils.address_builder import build_public_url, refresh_avatar_url
from backend.app.utils.email_validation import OptionalValidatedEmailStr, ValidatedEmailStr
from backend.app.utils.user_prefs import extract_user_bio, extract_user_appearance


class BaseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- User & Auth Schemas ---
class UserBase(BaseSchema):
    email: EmailStr
    full_name: str
    display_name: Optional[str] = None
    is_active: bool = True
    role: str = "member"
    title: Optional[str] = None
    avatar_url: Optional[str] = None
    department: Optional[str] = None
    phone: Optional[str] = None
    slack_handle: Optional[str] = None
    accept_terms: bool = False
    acknowledge_privacy: bool = False
    terms_version: Optional[str] = None
    privacy_version: Optional[str] = None
    terms_policy_id: Optional[str] = None
    privacy_policy_id: Optional[str] = None
    email_verified: bool = False
    onboarding_completed: bool = False
    timezone: Optional[str] = None
    last_active_at: Optional[datetime] = None
    on_call_role: Optional[str] = None
    bio: Optional[str] = None
    presence: Optional[str] = "offline"
    account_state: Optional[str] = "active"
    is_available: Optional[bool] = True
    department_key: Optional[str] = None
    user_set_status: Optional[str] = None
    active_tasks_count: Optional[int] = 0
    active_tickets_count: Optional[int] = 0
    active_items_count: Optional[int] = 0

    @field_validator("avatar_url", mode="before")
    @classmethod
    def sanitize_avatar(cls, v: Optional[str]) -> Optional[str]:
        if v and isinstance(v, str):
            if "dicebear.com" in v.lower():
                return None
            return refresh_avatar_url(v)
        return v


class UserUpdateRole(BaseSchema):
    role: str


class UserCreate(BaseSchema):
    email: ValidatedEmailStr
    password: str
    full_name: str
    display_name: Optional[str] = None
    organization_name: Optional[str] = None
    title: Optional[str] = None
    avatar_url: Optional[str] = None
    department: Optional[str] = None
    phone: Optional[str] = None
    slack_handle: Optional[str] = None
    accept_terms: bool = False
    acknowledge_privacy: bool = False
    terms_version: Optional[str] = None
    privacy_version: Optional[str] = None
    terms_policy_id: Optional[str] = None
    privacy_policy_id: Optional[str] = None

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        validate_password_strength(v)
        return v


class UserAdminCreate(UserCreate):
    role: str = "member"
    organization_id: Optional[str] = None


class OperationalVelocity(BaseSchema):
    quarter_label: str
    sla_adherence: Optional[float] = None
    sla_adherence_trend: Optional[str] = None
    mttr_minutes: Optional[int] = None
    mttr_formatted: Optional[str] = None
    mttr_trend: Optional[str] = None
    mttr_target: str = "< 2h 00m"
    incidents_resolved_count: int = 0
    incidents_label: str = "P1 / P2"


class QueueItem(BaseSchema):
    id: str
    item_number: str
    title: str
    item_type: str
    severity: str
    status: str
    url: str


class ActiveOperationalQueue(BaseSchema):
    total_assigned: int = 0
    open_tickets_count: int = 0
    high_priority_tickets_count: int = 0
    rcas_count: int = 0
    tasks_count: int = 0
    top_items: List[QueueItem] = []


class OrganizationSummary(BaseSchema):
    id: str
    name: str
    slug: Optional[str] = None
    logo_path: Optional[str] = None
    plan: Optional[str] = None
    industry: Optional[str] = None
    industry_other: Optional[str] = None

    @field_validator("logo_path", mode="before")
    @classmethod
    def sanitize_logo_path(cls, v: Optional[str]) -> Optional[str]:
        return build_public_url(v)

    @field_serializer("industry_other", when_used="json-unless-none")
    def serialize_industry_other(self, v: Optional[str]) -> Optional[str]:
        if v:
            return html.escape(v)
        return v


class UserMembershipRead(BaseSchema):
    id: str
    name: str = ""
    role: str = "member"
    plan: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def handle_orm_membership(cls, data: Any) -> Any:
        if hasattr(data, "__table__") and getattr(data, "__tablename__", None) == "memberships":
            org = getattr(data, "__dict__", {}).get("organization") or getattr(data, "organization", None)
            return {
                "id": getattr(data, "organization_id", getattr(data, "id", "")),
                "name": getattr(org, "name", "") if org else "",
                "role": getattr(data, "role", "member"),
                "plan": getattr(org, "plan", None) if org else None,
            }
        return data


class UserRead(UserBase):
    id: str
    organization_id: Optional[str] = None
    organization_required: bool = False
    membership_status: Optional[str] = None
    access_revoked_reason: Optional[str] = None
    legal_acceptance_required: bool = False
    legal_policies_published: bool = False
    legal_acceptance_reason: Optional[str] = None
    memberships: List[UserMembershipRead] = []
    created_at: datetime
    appearance_preferences: Optional[Dict[str, Any]] = None
    operational_velocity: Optional[OperationalVelocity] = None
    active_queue: Optional[ActiveOperationalQueue] = None
    organization_summary: Optional[OrganizationSummary] = Field(default=None, serialization_alias="organization")

    @model_validator(mode="before")
    @classmethod
    def handle_orm_user(cls, data: Any) -> Any:
        if hasattr(data, "__table__") and getattr(data, "__tablename__", None) == "users":
            raw_dict = {}
            for col in data.__table__.columns.keys():
                raw_dict[col] = getattr(data, col, None)
            raw_dict["bio"] = extract_user_bio(data)
            raw_dict["appearance_preferences"] = extract_user_appearance(data)
            raw_dict["organization_required"] = getattr(data, "organization_required", False)
            raw_dict["membership_status"] = getattr(data, "membership_status", None)
            raw_dict["access_revoked_reason"] = getattr(data, "access_revoked_reason", None)
            raw_dict["operational_velocity"] = getattr(data, "operational_velocity", None)
            raw_dict["active_queue"] = getattr(data, "active_queue", None)
            raw_dict["organization_summary"] = getattr(data, "organization_summary", None)
            mems = getattr(data, "__dict__", {}).get("memberships")
            if isinstance(mems, list):
                converted = []
                for m in mems:
                    if hasattr(m, "__table__") and getattr(m, "__tablename__", None) == "memberships":
                        if (getattr(m, "status", "") or "").strip().lower() != "active":
                            continue
                        org = getattr(m, "__dict__", {}).get("organization") or getattr(m, "organization", None)
                        converted.append(
                            UserMembershipRead(
                                id=getattr(m, "organization_id", getattr(m, "id", "")),
                                name=getattr(org, "name", "") if org else "",
                                role=getattr(m, "role", "member"),
                                plan=getattr(org, "plan", None) if org else None,
                            )
                        )
                    else:
                        converted.append(m)
                raw_dict["memberships"] = converted
            else:
                raw_dict["memberships"] = []
            return raw_dict
        elif isinstance(data, dict):
            if "memberships" not in data or data["memberships"] is None:
                data["memberships"] = []
        return data


class RegistrationResponse(UserRead):
    verification_email_sent: bool = False
    verification_delivery_status: Optional[str] = None
    message: Optional[str] = None


class SwitchOrganizationRequest(BaseSchema):
    organization_id: str


class UserUpdateProfile(BaseSchema):
    full_name: Optional[str] = None
    display_name: Optional[str] = None
    title: Optional[str] = None
    department: Optional[str] = None
    avatar_url: Optional[str] = None
    timezone: Optional[str] = None
    on_call_role: Optional[str] = None
    phone: Optional[str] = None
    slack_handle: Optional[str] = None
    bio: Optional[str] = None

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            v_clean = v.strip()
            if not v_clean:
                raise ValueError("Full legal name cannot be empty")
            return v_clean
        return None

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v_clean = v.strip()
        if not v_clean:
            return None
        # E.164 phone format validation
        if not re.match(r"^\+[1-9]\d{1,14}$", v_clean):
            raise ValueError("Phone number must be in valid E.164 format (e.g. +14155552671)")
        return v_clean

    @field_validator("bio")
    @classmethod
    def validate_bio(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v_clean = v.strip()
        if not v_clean:
            return None
        if len(v_clean) > 500:
            raise ValueError("Bio cannot exceed 500 characters")
        return v_clean

    @field_validator("display_name", "title", "department", "avatar_url", "timezone", "on_call_role", "slack_handle")
    @classmethod
    def empty_str_to_none(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v_clean = v.strip()
        return v_clean if v_clean else None


class UserAppearanceUpdate(BaseSchema):
    theme: Optional[Literal["light", "dark", "system"]] = None
    sidebar_mode: Optional[Literal["expanded", "collapsed"]] = None
    density: Optional[Literal["comfortable", "compact"]] = None
    high_contrast: Optional[bool] = None
    compact_tables: Optional[bool] = None


class UserChangePassword(BaseSchema):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v: str) -> str:
        validate_password_strength(v)
        return v


class UserInviteRequest(BaseSchema):
    email: ValidatedEmailStr
    role: str = "member"
    project_id: Optional[str] = None
    note: Optional[str] = None


class ReactionRequest(BaseSchema):
    emoji: str


class Token(BaseSchema):
    access_token: str
    token_type: str = "bearer"
    refresh_token: Optional[str] = None


class TokenRefreshRequest(BaseSchema):
    refresh_token: Optional[str] = None


class OnboardingCompleteResponse(BaseSchema):
    success: bool = True
    message: str = "Onboarding marked as completed"
    onboarding_completed: bool = True
    user: UserRead


# --- Organization Schemas ---
class OrganizationBase(BaseSchema):
    name: str
    slug: Optional[str] = None
    plan: Optional[str] = None
    industry: Optional[str] = None
    industry_other: Optional[str] = None
    size_range: Optional[str] = None
    logo_path: Optional[str] = None

    @field_validator("logo_path", mode="before")
    @classmethod
    def sanitize_logo_path(cls, v: Optional[str]) -> Optional[str]:
        return build_public_url(v)

    @field_serializer("industry_other", when_used="json-unless-none")
    def serialize_industry_other(self, v: Optional[str]) -> Optional[str]:
        if v:
            return html.escape(v)
        return v


class OrganizationCreateRequest(BaseSchema):
    name: str = Field(..., min_length=2, max_length=100)
    industry: Optional[str] = Field(None, max_length=100)
    industry_other: Optional[str] = Field(None, validate_default=True, max_length=60)
    size_range: Optional[str] = Field(None, max_length=50)
    logo_path: Optional[str] = Field(None, max_length=500)
    plan: Optional[str] = None

    @field_validator("industry_other", mode="after")
    @classmethod
    def validate_industry_other(cls, v: Optional[str], info: ValidationInfo) -> Optional[str]:
        industry_val = (info.data.get("industry") or "").strip().lower()
        if industry_val != "other":
            return None

        if not v or not v.strip():
            raise ValueError("Specify your industry is required when 'Other' is selected.")

        # Reject control characters
        for ch in v:
            code = ord(ch)
            if code < 32 or (127 <= code <= 159):
                raise ValueError("Control characters are not allowed.")

        # Reject leading or trailing spaces
        if v.startswith(" ") or v.endswith(" "):
            raise ValueError("Industry cannot have leading or trailing spaces.")

        # Normalize internal whitespace
        normalized = re.sub(r"[ \t]+", " ", v)

        # Allowed characters: letters, numbers, spaces and basic punctuation (&, -, /, ', .) only
        # No emoji or control characters
        if not re.match(r"^[A-Za-z0-9 &/'\.\-]+$", normalized):
            raise ValueError("Industry can only contain letters, numbers, spaces, and basic punctuation (&, -, /, ', .).")

        if len(normalized) < 2 or len(normalized) > 60:
            raise ValueError("Industry must be between 2 and 60 characters.")

        return normalized


class OrganizationRead(OrganizationBase):
    id: str
    slug: str
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class JoinCodeLookupRequest(BaseSchema):
    code: str = Field(..., min_length=1, max_length=100)


class JoinCodeLookupResponse(BaseSchema):
    name: str
    logo_path: Optional[str] = None

    @field_validator("logo_path", mode="before")
    @classmethod
    def sanitize_logo_path(cls, v: Optional[str]) -> Optional[str]:
        return build_public_url(v)


class JoinRequestCreate(BaseSchema):
    code: str = Field(..., min_length=1, max_length=100)
    message: Optional[str] = Field(None, max_length=500)


class JoinRequestUser(BaseSchema):
    id: str
    full_name: str
    email: EmailStr
    avatar_url: Optional[str] = None

    @field_validator("avatar_url", mode="before")
    @classmethod
    def sanitize_avatar(cls, v: Optional[str]) -> Optional[str]:
        if v and isinstance(v, str):
            if "dicebear.com" in v.lower():
                return None
            return refresh_avatar_url(v)
        return v


class JoinRequestRead(BaseSchema):
    id: str
    user_id: str
    organization_id: str
    status: str
    message: Optional[str] = None
    created_at: datetime
    decided_by: Optional[str] = None
    decided_at: Optional[datetime] = None
    decision_reason: Optional[str] = None
    organization_name: Optional[str] = None
    organization_logo: Optional[str] = None
    requester_name: Optional[str] = None
    requester_email: Optional[str] = None
    user: Optional[JoinRequestUser] = None

    @field_validator("organization_logo", mode="before")
    @classmethod
    def sanitize_org_logo(cls, v: Optional[str]) -> Optional[str]:
        return build_public_url(v)


class JoinRequestDecision(BaseSchema):
    decision_reason: Optional[str] = Field(None, max_length=500)


class JoinCodeCreate(BaseSchema):
    expires_in_days: Optional[int] = Field(None, ge=1, le=365)
    max_uses: Optional[int] = Field(None, ge=1, le=10000)


class JoinCodeRead(BaseSchema):
    code: str
    expires_at: Optional[datetime] = None
    max_uses: Optional[int] = None
    created_at: datetime


class JoinRequestPaginatedResponse(BaseSchema):
    items: List[JoinRequestRead]
    total: int
    page: int
    page_size: int


# --- Project Member & Invitation Schemas ---
class ProjectMemberBase(BaseSchema):
    role: str = "developer"
    access_scope: str = "Full Repository Write Access"


class ProjectMemberCreate(BaseSchema):
    user_id: Optional[str] = None
    email: OptionalValidatedEmailStr = None
    role: str = "developer"
    access_scope: Optional[str] = "Full Repository Write Access"


class ProjectMemberUpdate(BaseSchema):
    role: Optional[str] = None
    access_scope: Optional[str] = None


class ProjectMemberRead(ProjectMemberBase):
    id: str
    project_id: str
    user_id: str
    created_at: datetime
    user: Optional[UserRead] = None


class ProjectInvitationBase(BaseSchema):
    email: EmailStr
    role: str = "viewer"


class ProjectInvitationCreate(ProjectInvitationBase):
    email: ValidatedEmailStr


class ProjectInvitationRead(ProjectInvitationBase):
    id: str
    project_id: str
    status: str = "pending"
    created_at: datetime
    invited_by: Optional[UserRead] = None


# --- Project Schemas ---
class ProjectMetrics(BaseSchema):
    total_tasks: int = 0
    completed_tasks: int = 0
    open_tickets: int = 0
    blocker_tickets: int = 0
    critical_tickets: int = 0
    sprint_progress: int = 0
    total_discussions: int = 0
    total_files: int = 0
    attention_severity: Optional[str] = None
    attention_text: Optional[str] = None


class ProjectBase(BaseSchema):
    name: str
    key: str = "PROJ"
    description: Optional[str] = None
    status: str = "active"
    icon: str = "rocket_launch"
    color: str = "bg-btn-primary"
    visibility: str = "organization"
    sla_tier: Optional[str] = None
    lead_id: Optional[str] = None
    start_date: Optional[datetime] = None
    target_date: Optional[datetime] = None
    is_archived: bool = False


class ProjectCreate(BaseSchema):
    name: str
    key: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = "active"
    icon: Optional[str] = "rocket_launch"
    color: Optional[str] = "bg-btn-primary"
    visibility: Optional[str] = "organization"

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, v: Optional[str]) -> str:
        from backend.app.services.project_auth import normalize_project_visibility
        return normalize_project_visibility(v, strict=True)
    sla_tier: Optional[str] = None
    lead_id: Optional[str] = None
    start_date: Optional[datetime] = None
    target_date: Optional[datetime] = None
    contributor_ids: Optional[List[str]] = None


class ProjectUpdate(BaseSchema):
    name: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    icon: Optional[str] = None
    color: Optional[str] = None
    visibility: Optional[str] = None

    @field_validator("visibility")
    @classmethod
    def validate_visibility(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        from backend.app.services.project_auth import normalize_project_visibility
        return normalize_project_visibility(v, strict=True)
    sla_tier: Optional[str] = None
    lead_id: Optional[str] = None
    start_date: Optional[datetime] = None
    target_date: Optional[datetime] = None
    is_archived: Optional[bool] = None
    contributor_ids: Optional[List[str]] = None


class ProjectRead(ProjectBase):
    id: str
    organization_id: str
    sla_policy_mode: str = "inherit_workspace"
    created_at: datetime
    updated_at: Optional[datetime] = None
    lead: Optional[UserRead] = None
    members: List[ProjectMemberRead] = []
    invitations: List[ProjectInvitationRead] = []
    metrics: Optional[ProjectMetrics] = None

    @field_validator("sla_policy_mode", mode="before")
    @classmethod
    def coerce_sla_policy_mode(cls, v: Optional[str]) -> str:
        return v or "inherit_workspace"


class ProjectSLAPolicyUpdate(BaseSchema):
    sla_policy_mode: str = "inherit_workspace"  # inherit_workspace | project_specific
    working_schedule: Optional[str] = None
    timezone: Optional[str] = None
    holidays: Optional[List[Any]] = None
    pause_on_hold: Optional[bool] = None
    targets: Optional[Dict[str, Any]] = None
    thresholds: Optional[Dict[str, Any]] = None


class ProjectSLAPolicyRead(BaseSchema):
    project_id: str
    organization_id: str
    sla_policy_mode: str = "inherit_workspace"
    effective_policy_source: str = "workspace"  # workspace | project
    has_custom_policy: bool = False
    can_manage: bool = False
    project_policy: Optional[Dict[str, Any]] = None
    workspace_policy: Dict[str, Any] = Field(default_factory=dict)
    effective_policy: Dict[str, Any] = Field(default_factory=dict)
    updated_at: Optional[datetime] = None
    updated_by_id: Optional[str] = None


# --- Ticket & Task Schemas ---
class TaskBase(BaseSchema):
    title: str
    description: Optional[str] = None
    status: str = "to_do"  # to_do, in_progress, in_review, done
    priority: str = "medium"  # low, medium, high, blocker


class TaskCreate(BaseSchema):
    title: str
    description: Optional[str] = None
    status: Optional[str] = "to_do"
    priority: Optional[str] = "medium"
    task_type: Optional[str] = "feature"
    story_points: Optional[int] = None
    due_date: Optional[datetime] = None
    project_id: Optional[str] = None
    assigned_to_id: Optional[str] = None
    assignee_id: Optional[str] = None
    reporter_id: Optional[str] = None
    assigner_id: Optional[str] = None
    ticket_id: Optional[str] = None
    ticket_ids: Optional[List[str]] = None


class TaskUpdate(BaseSchema):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    assigned_to_id: Optional[str] = None
    assignee_id: Optional[str] = None
    reporter_id: Optional[str] = None
    assigner_id: Optional[str] = None


class TaskRead(TaskBase):
    id: str
    task_number: str
    project_id: Optional[str] = None
    assigned_to_id: Optional[str] = None
    assignee_id: Optional[str] = None
    reporter_id: Optional[str] = None
    assigner_id: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    assignee: Optional[UserRead] = None
    reporter: Optional[UserRead] = None
    assigner: Optional[UserRead] = None


class TicketProjectSummary(BaseSchema):
    id: str
    name: str
    key: str = "PROJ"
    color: Optional[str] = None
    sla_tier: Optional[str] = None
    organization_id: Optional[str] = None
    lead_id: Optional[str] = None
    visibility: Optional[str] = None


class TicketRCASummary(BaseSchema):
    id: str
    title: str
    severity: Optional[str] = None
    status: str
    incident_date: Optional[datetime] = None
    five_whys: List[str] = Field(default_factory=list)
    root_cause: str
    immediate_mitigation: str
    preventative_actions: List[str] = Field(default_factory=list)
    impact_summary: Optional[str] = None
    timeline: Optional[str] = None
    current_version: int = 0
    author_id: Optional[str] = None
    author_name: Optional[str] = None
    submitted_at: Optional[datetime] = None
    reviewed_by_id: Optional[str] = None
    reviewed_by_name: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    review_feedback: Optional[str] = None
    approved_by_id: Optional[str] = None
    approved_by_name: Optional[str] = None
    approved_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class TaskSummary(BaseSchema):
    id: str
    key: str
    title: str
    status: str
    assignee_name: Optional[str] = None
    due_date: Optional[datetime] = None
    project_id: Optional[str] = None
    project_name: Optional[str] = None
    project: Optional[TicketProjectSummary] = None

    @model_validator(mode="before")
    @classmethod
    def from_task_orm(cls, data):
        if hasattr(data, "__dict__") or not isinstance(data, dict):
            key = getattr(data, "task_number", None) or getattr(data, "key", "")
            assignee = data.__dict__.get("assignee") if hasattr(data, "__dict__") else getattr(data, "assignee", None)
            assignee_name = None
            if assignee:
                assignee_name = (getattr(assignee, "display_name", None) or getattr(assignee, "full_name", None) or "").strip() or None
            task_project = data.__dict__.get("project") if hasattr(data, "__dict__") else getattr(data, "project", None)
            project_name = (getattr(task_project, "name", None) or "").strip() or None if task_project else None
            return {
                "id": getattr(data, "id", ""),
                "key": key,
                "title": getattr(data, "title", ""),
                "status": getattr(data, "status", ""),
                "assignee_name": assignee_name,
                "due_date": getattr(data, "due_date", None),
                "project_id": getattr(data, "project_id", None),
                "project_name": project_name,
                "project": task_project,
            }
        return data


class TicketBase(BaseSchema):
    title: str
    description: Optional[str] = None
    severity: str = "major"  # blocker, critical, major, minor
    status: str = "open"     # open, wip, on_hold, resolved, closed
    deadline: Optional[datetime] = None
    first_response_at: Optional[datetime] = None
    steps_to_reproduce: Optional[str] = None
    diagnostic_trace: Optional[str] = None
    rca_trigger: Optional[str] = None
    rca_mitigation: Optional[str] = None
    rca_action_items: Optional[str] = None
    version: Optional[int] = 0
    task_id: Optional[str] = None


class TicketCreate(BaseSchema):
    title: str
    description: Optional[str] = None
    severity: Optional[str] = "major"
    status: Optional[str] = "open"
    project_id: Optional[str] = None
    task_id: Optional[str] = None
    assignee_id: Optional[str] = None
    reporter_id: Optional[str] = None
    deadline: Optional[datetime] = None
    first_response_at: Optional[datetime] = None
    steps_to_reproduce: Optional[str] = None
    diagnostic_trace: Optional[str] = None
    rca_trigger: Optional[str] = None
    rca_mitigation: Optional[str] = None
    rca_action_items: Optional[str] = None
    initial_comment: Optional[str] = None

    @field_validator("title")
    @classmethod
    def validate_ticket_title(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("Ticket title cannot be empty")
        return cleaned

    @field_validator("severity")
    @classmethod
    def validate_ticket_severity(cls, v: Optional[str]) -> str:
        val = (v or "major").strip().lower()
        if val not in ("blocker", "critical", "major", "minor"):
            raise ValueError("Severity must be one of: blocker, critical, major, minor")
        return val


class TicketUpdate(BaseSchema):
    title: Optional[str] = None
    description: Optional[str] = None
    project_id: Optional[str] = None
    task_id: Optional[str] = None
    severity: Optional[str] = None
    status: Optional[str] = None
    assignee_id: Optional[str] = None
    deadline: Optional[datetime] = None
    first_response_at: Optional[datetime] = None
    steps_to_reproduce: Optional[str] = None
    diagnostic_trace: Optional[str] = None
    rca_trigger: Optional[str] = None
    rca_mitigation: Optional[str] = None
    rca_action_items: Optional[str] = None


class TicketStatusChangeRequest(BaseSchema):
    status: str
    reason: Optional[str] = None
    follow_up_date: Optional[str] = None
    remarks: Optional[str] = None


class TicketSeverityChangeRequest(BaseSchema):
    severity: str
    reason: str
    operational_notes: Optional[str] = None


class TicketReassignRequest(BaseSchema):
    assignee_id: str
    reason: Optional[str] = None
    handover_note: Optional[str] = None


class TicketDeadlineChangeRequest(BaseSchema):
    deadline: datetime
    reason: str
    operational_remarks: Optional[str] = None


class TicketAcceptRequest(BaseSchema):
    version: Optional[int] = None
    assignment_key: Optional[str] = None


class TicketStartWorkRequest(BaseSchema):
    version: Optional[int] = None


class TicketDeclineRequest(BaseSchema):
    reason: str = Field(..., min_length=3, max_length=300)
    version: Optional[int] = None
    assignment_key: Optional[str] = None

    @field_validator("reason")
    @classmethod
    def validate_and_escape_reason(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if len(cleaned) < 3 or len(cleaned) > 300:
            raise ValueError("Decline reason must be between 3 and 300 characters.")
        return html.escape(cleaned)


class TicketPassRequest(BaseSchema):
    to_user_id: str
    message: str = Field(..., min_length=10, max_length=1000)
    attachment_ids: Optional[List[str]] = None
    version: Optional[int] = None


class TicketHoldRequest(BaseSchema):
    reason: str = Field(..., min_length=1, max_length=500)
    version: Optional[int] = None


class TicketResumeRequest(BaseSchema):
    version: Optional[int] = None


class TicketOwnerReassignRequest(BaseSchema):
    assignee_id: str
    message: Optional[str] = Field(default=None, max_length=1000)
    reason: Optional[str] = Field(default=None, max_length=1000)
    attachment_ids: Optional[List[str]] = None
    version: Optional[int] = None

    @model_validator(mode="after")
    def validate_reassign_message_or_reason(self) -> "TicketOwnerReassignRequest":
        msg = (self.message or self.reason or "").strip()
        if len(msg) < 10 or len(msg) > 1000:
            raise ValueError("Reassignment reason/message must be between 10 and 1000 characters.")
        self.message = msg
        return self


class TicketReopenRequest(BaseSchema):
    message: Optional[str] = None
    reason: Optional[str] = None
    classification: Optional[str] = None
    telemetry_notes: Optional[str] = None
    version: Optional[int] = None


class TicketCloseRequest(BaseSchema):
    message: Optional[str] = None
    resolution_summary: Optional[str] = None
    commit_sha: Optional[str] = None
    pr_reference: Optional[str] = None
    verified_in_staging: bool = False
    version: Optional[int] = None



class TicketCommentCreate(BaseSchema):
    content: Optional[str] = None
    is_internal: bool = False
    attachment_ids: Optional[List[str]] = None

    @model_validator(mode="after")
    def validate_content_or_attachments(self) -> "TicketCommentCreate":
        has_text = bool(self.content and self.content.strip())
        has_attachments = bool(self.attachment_ids and len(self.attachment_ids) > 0)
        if not has_text and not has_attachments:
            raise ValueError("Comment must include text content or at least one attachment.")
        if self.attachment_ids and len(self.attachment_ids) > 5:
            raise ValueError("A comment can have at most 5 attachments.")
        return self


class TicketCommentRead(BaseSchema):
    id: str
    ticket_id: str
    author_id: str
    content: Optional[str] = None
    is_internal: bool = False
    created_at: datetime
    author: Optional[UserRead] = None
    attachments: List["TicketAttachmentRead"] = Field(default_factory=list)


class TicketAttachmentCreate(BaseSchema):
    name: str
    size_bytes: int = 0
    file_url: str = ""


class TicketAttachmentRead(BaseSchema):
    id: str
    ticket_id: Optional[str] = None
    uploader_id: str
    name: str
    original_name: Optional[str] = None
    stored_name: Optional[str] = None
    content_type: Optional[str] = None
    comment_id: Optional[str] = None
    discussion_id: Optional[str] = None
    discussion_comment_id: Optional[str] = None
    attachment_scope: Optional[str] = None
    size_bytes: int = 0
    file_url: str = ""
    created_at: datetime
    uploader: Optional[UserRead] = None

    @field_validator("file_url", mode="before")
    @classmethod
    def sanitize_file_url(cls, v: Optional[str]) -> str:
        return build_public_url(v) or ""


class TicketActivityRead(BaseSchema):
    id: str
    ticket_id: str
    actor_id: str
    action: str
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    created_at: datetime
    actor: Optional[UserRead] = None


class TicketAssignmentHistoryRead(BaseSchema):
    id: str
    ticket_id: str
    cycle_number: int
    assignment_kind: str = "assign"
    assignee_id: Optional[str] = None
    assignee_name: Optional[str] = None
    assigned_by_id: Optional[str] = None
    assigned_by_name: Optional[str] = None
    assignment_key: str
    assigned_at: datetime
    ack_target_minutes: Optional[int] = None
    ack_deadline: Optional[datetime] = None
    outcome: str = "pending"
    responded_at: Optional[datetime] = None
    response_seconds: Optional[int] = None
    was_overdue: bool = False
    decline_reason: Optional[str] = None
    created_at: datetime


class TicketHandoffRead(BaseSchema):
    id: str
    ticket_id: str
    from_user_id: str
    to_user_id: str
    from_user: Optional[UserRead] = None
    to_user: Optional[UserRead] = None
    message: Optional[str] = None
    status_before: Optional[str] = None
    status_after: Optional[str] = None
    kind: str = "pass"
    created_at: datetime
    attachments: List[TicketAttachmentRead] = Field(default_factory=list)


class SLATicketSummary(BaseSchema):
    policy_configured: bool = False
    state: str = "sla_not_configured"
    is_active: bool = False
    is_within_sla: bool = False
    is_approaching_breach: bool = False
    is_at_risk_urgent: bool = False
    is_breached: bool = False
    is_paused: bool = False
    response_completed: bool = False
    resolution_completed: bool = False
    response_status: str = "sla_not_configured"
    response_met: Optional[bool] = None
    resolution_met: Optional[bool] = None
    response_target_minutes: Optional[int] = None
    resolution_target_minutes: Optional[int] = None
    response_deadline: Optional[datetime] = None
    resolution_deadline: Optional[datetime] = None
    first_response_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    paused_at: Optional[datetime] = None
    total_paused_seconds: int = 0
    remaining_seconds: Optional[int] = None
    wall_remaining_seconds: Optional[int] = None
    response_remaining_seconds: Optional[int] = None
    response_overrun_seconds: Optional[int] = None
    response_elapsed_seconds: Optional[int] = None
    response_elapsed_pct: Optional[float] = None
    response_is_approaching_breach: bool = False
    response_is_at_risk_urgent: bool = False
    elapsed_seconds: Optional[int] = None
    elapsed_pct: Optional[float] = None
    overrun_seconds: Optional[int] = None
    overrun_duration: Optional[str] = None
    warning_threshold_pct: int = 25
    warning_consumed_pct: int = 75
    urgent_consumed_pct: int = 90
    warning_threshold_is_default: bool = True
    policy_source: str = "workspace"
    project_sla_tier: Optional[str] = None
    sla_cycle_version: int = 1
    timezone: str = "UTC"
    working_schedule: str = "24x7 Continuous Tier-1 Operations"
    pause_on_hold: bool = True
    ack_target_minutes: Optional[int] = None
    ack_sla_configured: bool = False
    ack_sla_state: str = "unconfigured"
    ack_status: str = "accepted"
    ack_at: Optional[datetime] = None
    work_started_at: Optional[datetime] = None


class TicketRead(TicketBase):
    id: str
    ticket_number: str
    project_id: str
    project: Optional[TicketProjectSummary] = None
    task_id: Optional[str] = None
    task: Optional[TaskSummary] = None
    rca_record: Optional[TicketRCASummary] = None
    version: Optional[int] = 0
    assignee_id: Optional[str] = None
    reporter_id: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    assignee: Optional[UserRead] = None
    reporter: Optional[UserRead] = None
    comments: List[TicketCommentRead] = Field(default_factory=list)
    attachments: List[TicketAttachmentRead] = Field(default_factory=list)
    activities: List[TicketActivityRead] = Field(default_factory=list)
    handoffs: List[TicketHandoffRead] = Field(default_factory=list)
    is_breached: bool = False
    breached_at: Optional[datetime] = None
    overrun_duration: Optional[str] = None
    overrun_seconds: Optional[int] = None
    ack_status: str = "accepted"
    assigned_at: Optional[datetime] = None
    assigned_by: Optional[str] = None
    ack_at: Optional[datetime] = None
    work_started_at: Optional[datetime] = None
    declined_by_id: Optional[str] = None
    declined_by: Optional[UserRead] = None
    awaiting_reassignment: bool = False
    assignment_key: Optional[str] = None
    decline_reason: Optional[str] = None
    ack_overdue_notified_at: Optional[datetime] = None
    assigner: Optional[UserRead] = None
    assignment_histories: List[TicketAssignmentHistoryRead] = Field(default_factory=list)
    is_overdue: bool = False
    awaiting_seconds: int = 0
    ack_limit_minutes: Optional[int] = None
    can_verify_close: Optional[bool] = None
    can_manage_ticket: Optional[bool] = None
    response_deadline: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    paused_at: Optional[datetime] = None
    total_paused_seconds: int = 0
    sla_cycle_version: int = 1
    sla_summary: Optional[SLATicketSummary] = None


class TicketStats(BaseSchema):
    total: int = 0
    open: int = 0
    wip: int = 0
    passed: int = 0
    on_hold: int = 0
    resolved: int = 0
    closed: int = 0
    sla_breached: int = 0
    awaiting_reassignment: int = 0


class CriticalIssuesKPI(BaseSchema):
    blockers_active: int = 0
    critical_incidents: int = 0
    major_issues: int = 0
    sla_breached: int = 0
    sync_interval_sec: int = 5


class CriticalIssuesResponse(BaseSchema):
    kpi: CriticalIssuesKPI
    blockers: List[TicketRead] = Field(default_factory=list)
    critical: List[TicketRead] = Field(default_factory=list)
    major: List[TicketRead] = Field(default_factory=list)


class PendingTicketAckItem(BaseSchema):
    id: str
    assignment_key: str
    ticket_id: str
    ticket_number: str
    title: str
    description: Optional[str] = None
    severity: str
    status: str
    ack_status: str
    version: int = 0
    organization_id: str
    project_id: str
    project_name: str
    project_key: Optional[str] = None
    assigned_by: Optional[str] = None
    assigned_by_name: Optional[str] = None
    assigned_by_email: Optional[str] = None
    assigned_at: Optional[datetime] = None
    deadline: Optional[datetime] = None
    response_deadline: Optional[datetime] = None
    ack_limit_minutes: Optional[int] = None
    is_overdue: bool = False
    awaiting_seconds: int = 0
    assignment_kind: str = "assign"
    assignment_context: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class PendingTicketAckListResponse(BaseSchema):
    items: List[PendingTicketAckItem] = Field(default_factory=list)
    total: int = 0
    organization_id: Optional[str] = None
    server_time: datetime




# --- Discussions Schemas ---
class DiscussionCommentBase(BaseSchema):
    content: Optional[str] = None


class DiscussionCommentCreate(BaseSchema):
    content: Optional[str] = None
    attachment_ids: Optional[List[str]] = None

    @model_validator(mode="after")
    def validate_content_or_attachments(self) -> "DiscussionCommentCreate":
        has_text = bool(self.content and self.content.strip())
        has_attachments = bool(self.attachment_ids and len(self.attachment_ids) > 0)
        if not has_text and not has_attachments:
            raise ValueError("Reply must include text content or at least one attachment.")
        if self.attachment_ids and len(self.attachment_ids) > 5:
            raise ValueError("A reply can have at most 5 attachments.")
        return self


class DiscussionCommentRead(DiscussionCommentBase):
    id: str
    discussion_id: str
    author_id: str
    created_at: datetime
    author: Optional[UserRead] = None
    attachments: List[TicketAttachmentRead] = Field(default_factory=list)


class DiscussionCommentUpdate(BaseSchema):
    content: str


class ReactionUserSummary(BaseSchema):
    id: str
    full_name: str
    avatar_url: Optional[str] = None


class ReactionDetail(BaseSchema):
    count: int = 0
    user_reacted: bool = False
    users: List[ReactionUserSummary] = Field(default_factory=list)


class DiscussionBase(BaseSchema):
    title: str
    content: str
    category: str = "general"
    is_pinned: bool = False
    is_resolved: bool = False
    reactions: Optional[str] = "{}"


class DiscussionCreate(BaseSchema):
    title: str
    content: str
    category: Optional[str] = "general"
    is_pinned: Optional[bool] = False
    reactions: Optional[str] = "{}"
    attachment_ids: Optional[List[str]] = None
    send_notification: Optional[bool] = True


class DiscussionUpdate(BaseSchema):
    title: Optional[str] = None
    content: Optional[str] = None
    category: Optional[str] = None
    is_pinned: Optional[bool] = None
    is_resolved: Optional[bool] = None


class DiscussionRead(DiscussionBase):
    id: str
    project_id: str
    project_name: Optional[str] = None
    project_visibility: Optional[str] = None
    author_id: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    author: Optional[UserRead] = None
    comments: List[DiscussionCommentRead] = Field(default_factory=list)
    comments_count: int = 0
    attachments: List[TicketAttachmentRead] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    reaction_summary: Dict[str, ReactionDetail] = Field(default_factory=dict)


class PinnedNoticeRead(BaseSchema):
    id: str
    title: str
    category: str
    project_id: str
    project_name: Optional[str] = None
    project_visibility: Optional[str] = None
    author_name: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


class TopicCountRead(BaseSchema):
    tag: str
    count: int


class DiscussionSummaryRead(BaseSchema):
    total: int = 0
    counts: Dict[str, int] = Field(default_factory=dict)
    pinned_notices: List[PinnedNoticeRead] = Field(default_factory=list)
    topics: List[TopicCountRead] = Field(default_factory=list)
    trending_topics: List[TopicCountRead] = Field(default_factory=list)


# --- Project Files Schemas ---
class ProjectFileBase(BaseSchema):
    name: str
    file_type: str = "document"
    size_bytes: int = 0
    file_url: str = ""
    is_pinned: bool = False
    linked_task_number: Optional[str] = None

    @field_validator("file_url", mode="before")
    @classmethod
    def sanitize_file_url(cls, v: Optional[str]) -> str:
        return build_public_url(v) or ""


class ProjectFileCreate(BaseSchema):
    name: str
    file_type: Optional[str] = "document"
    size_bytes: Optional[int] = 0
    file_url: Optional[str] = ""
    is_pinned: Optional[bool] = False
    linked_task_number: Optional[str] = None


class ProjectFileRead(ProjectFileBase):
    id: str
    project_id: str
    uploader_id: str
    created_at: datetime
    uploader: Optional[UserRead] = None
    project: Optional[TicketProjectSummary] = None
    is_external_link: bool = False

    @model_validator(mode="after")
    def compute_source_kind(self):
        url = (self.file_url or "").strip().lower()
        is_internal = (
            not url
            or "/api/v1/files/" in url
            or url.startswith("/uploads/")
            or "/uploads/" in url
        )
        self.is_external_link = (url.startswith("http://") or url.startswith("https://")) and not is_internal
        return self


class ProjectFileUpdate(BaseSchema):
    is_pinned: Optional[bool] = None
    linked_task_number: Optional[str] = None


class CentralFileUploaderSummary(BaseSchema):
    id: str
    full_name: str
    display_name: Optional[str] = None
    email: Optional[str] = None
    avatar_url: Optional[str] = None
    role: Optional[str] = "member"


class CentralFileProjectSummary(BaseSchema):
    id: str
    name: str
    key: Optional[str] = None


class CentralFileStatsRead(BaseSchema):
    total_files: int = 0
    total_bytes: int = 0
    total_storage_formatted: str = "0 B"
    pdf_count: int = 0
    images_count: int = 0
    external_link_count: int = 0
    by_source: Dict[str, int] = Field(default_factory=dict)
    stats_scope: str = "organization"


class CentralFileItemRead(BaseSchema):
    id: str
    uid: str
    raw_id: str
    source_kind: str
    source_group: str
    source_label: str
    name: str
    file_type: str = "document"
    mime_type: Optional[str] = None
    size_bytes: int = 0
    is_pinned: bool = False
    is_external_link: bool = False
    file_url: str = ""
    preview_supported: bool = False
    can_delete: bool = False
    is_internal: bool = False
    created_at: Optional[datetime] = None
    project_id: Optional[str] = None
    project: Optional[CentralFileProjectSummary] = None
    uploader_id: Optional[str] = None
    uploader: Optional[CentralFileUploaderSummary] = None
    resource_type: str
    resource_id: Optional[str] = None
    resource_ref: Optional[str] = None
    resource_title: Optional[str] = None
    resource_path: str = "/workspace/files"
    linked_task_number: Optional[str] = None


class CentralFileLibraryResponse(BaseSchema):
    items: List[CentralFileItemRead] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 25
    total_pages: int = 1
    stats: CentralFileStatsRead
    available_uploaders: List[CentralFileUploaderSummary] = Field(default_factory=list)


# --- Project Timeline, Sprint & Milestone Schemas ---
class ProjectSprintRead(BaseSchema):
    id: str
    project_id: str
    name: str
    status: str = "active"
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    target_points: int = 0
    completed_points: int = 0
    progress_pct: int = 0
    created_at: datetime


class ProjectMilestoneCreate(BaseSchema):
    title: str
    description: Optional[str] = None
    status: Optional[str] = "planned"
    progress_pct: Optional[int] = Field(default=0, ge=0, le=100)
    due_date: Optional[datetime] = None
    owner_id: Optional[str] = None

    @field_validator("title")
    @classmethod
    def validate_milestone_title(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("Milestone title cannot be empty")
        return cleaned


class ProjectMilestoneUpdate(BaseSchema):
    title: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    progress_pct: Optional[int] = Field(default=None, ge=0, le=100)
    due_date: Optional[datetime] = None
    owner_id: Optional[str] = None


class ProjectMilestoneRead(BaseSchema):
    id: str
    project_id: str
    title: str
    description: Optional[str] = None
    status: str = "planned"
    progress_pct: int = 0
    due_date: Optional[datetime] = None
    owner_id: Optional[str] = None
    owner: Optional[UserRead] = None
    created_at: datetime


class TimelineTaskRead(BaseSchema):
    id: str
    task_number: str
    title: str
    description: Optional[str] = None
    status: str = "todo"
    priority: str = "medium"
    task_type: str = "feature"
    story_points: Optional[int] = None
    due_date: Optional[datetime] = None
    project_id: Optional[str] = None
    assignee_id: Optional[str] = None
    reporter_id: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    assignee: Optional[UserRead] = None
    reporter: Optional[UserRead] = None
    tickets_count: int = 0
    open_tickets_count: int = 0


class ProjectTimelineResponse(BaseSchema):
    project: ProjectRead
    can_write: bool = False
    sprints: List[ProjectSprintRead] = Field(default_factory=list)
    milestones: List[ProjectMilestoneRead] = Field(default_factory=list)
    tasks: List[TimelineTaskRead] = Field(default_factory=list)
    tickets: List[TicketRead] = Field(default_factory=list)


# --- Project Activity Schemas ---
class ProjectActivityBase(BaseSchema):
    action: str
    category: str = "tasks"
    target_type: str = "task"
    target_id: Optional[str] = None
    target_title: Optional[str] = None
    details: Optional[str] = None


class ProjectActivityCreate(ProjectActivityBase):
    pass


class ProjectActivityRead(ProjectActivityBase):
    id: str
    project_id: str
    actor_id: str
    created_at: datetime
    actor: Optional[UserRead] = None


# --- Project Workspace Summary (Overview Tab) ---
class ProjectOverviewSummary(BaseSchema):
    project: ProjectRead
    burndown: Optional[dict] = None
    milestones: List[dict] = []
    team_workload: List[dict] = []
    urgent_tickets: List[TicketRead] = []
    recent_activity: List[ProjectActivityRead] = []


# --- SLA Schemas ---
class SLABase(BaseSchema):
    name: str
    response_time_minutes: int
    resolution_time_minutes: int


class SLARead(SLABase):
    id: str
    is_default: bool = False
    created_at: datetime


class SLAOverviewPolicyContext(BaseSchema):
    configured: bool = False
    working_schedule: str = "24x7 Continuous Tier-1 Operations"
    timezone: str = "UTC"
    pause_on_hold: bool = True
    holidays_count: int = 0
    warning_threshold_pct: int = 25
    warning_consumed_pct: int = 75
    urgent_consumed_pct: int = 90
    warning_threshold_is_default: bool = True


class SLAOverviewKPIs(BaseSchema):
    total_tickets_in_scope: int = 0
    total_sla_tracked: int = 0
    untracked_tickets: int = 0
    active_sla_tickets: int = 0
    within_sla_count: int = 0
    approaching_breach_count: int = 0
    at_risk_urgent_count: int = 0
    breached_count: int = 0
    paused_count: int = 0
    completed_count: int = 0
    completed_within_sla_count: int = 0
    completed_breached_count: int = 0
    compliance_pct: Optional[float] = None
    compliance_denominator: int = 0
    response_sla_pct: Optional[float] = None
    response_sla_denominator: int = 0
    response_met_count: int = 0
    resolution_sla_pct: Optional[float] = None
    resolution_sla_denominator: int = 0
    resolution_met_count: int = 0
    avg_first_response_seconds: Optional[int] = None
    avg_first_response_formatted: Optional[str] = None
    avg_resolution_seconds: Optional[int] = None
    avg_resolution_formatted: Optional[str] = None
    overdue_count: int = 0


class SLAStateBreakdownItem(BaseSchema):
    key: str
    label: str
    count: int = 0
    percentage: float = 0.0


class SLASeverityBreakdownItem(BaseSchema):
    severity: str
    label: str
    total_tracked: int = 0
    within_sla: int = 0
    approaching_breach: int = 0
    breached: int = 0
    paused: int = 0
    completed_within_sla: int = 0
    completed_breached: int = 0
    response_met_pct: Optional[float] = None
    resolution_met_pct: Optional[float] = None
    compliance_pct: Optional[float] = None


class SLAProjectBreakdownItem(BaseSchema):
    project_id: str
    project_name: str
    project_key: str
    sla_tier: Optional[str] = None
    total_tracked: int = 0
    active_tracked: int = 0
    within_sla: int = 0
    approaching_breach: int = 0
    breached: int = 0
    paused: int = 0
    compliance_pct: Optional[float] = None


class SLATrendPoint(BaseSchema):
    date: str
    label: str
    total_tracked: int = 0
    breached_count: int = 0
    response_sla_pct: Optional[float] = None
    resolution_sla_pct: Optional[float] = None


class SLAOverviewTicketRow(BaseSchema):
    id: str
    ticket_number: str
    title: str
    severity: str
    status: str
    project_id: str
    project_name: Optional[str] = None
    project_key: Optional[str] = None
    project_sla_tier: Optional[str] = None
    assignee: Optional[UserRead] = None
    created_at: datetime
    deadline: Optional[datetime] = None
    first_response_at: Optional[datetime] = None
    sla_summary: SLATicketSummary


class SLAFilterOptionProject(BaseSchema):
    id: str
    name: str
    key: str
    sla_tier: Optional[str] = None


class SLAFilterOptionUser(BaseSchema):
    id: str
    full_name: str
    email: Optional[str] = None


class SLAOverviewResponse(BaseSchema):
    synced_at: datetime
    date_range: str = "30d"
    policy: SLAOverviewPolicyContext
    kpis: SLAOverviewKPIs
    state_breakdown: List[SLAStateBreakdownItem] = Field(default_factory=list)
    severity_breakdown: List[SLASeverityBreakdownItem] = Field(default_factory=list)
    project_breakdown: List[SLAProjectBreakdownItem] = Field(default_factory=list)
    trends: List[SLATrendPoint] = Field(default_factory=list)
    tickets: List[SLAOverviewTicketRow] = Field(default_factory=list)
    total_tickets: int = 0
    page: int = 1
    page_size: int = 15
    total_pages: int = 1
    filter_projects: List[SLAFilterOptionProject] = Field(default_factory=list)
    filter_assignees: List[SLAFilterOptionUser] = Field(default_factory=list)


class SLAAlertItem(BaseSchema):
    id: str
    alert_type: str  # sla_breach | sla_warning
    milestone: str = "resolution"  # response | resolution
    alert_level: str = "warning"  # warning | urgent | breach
    ticket_id: str
    ticket_number: str
    title: str
    severity: str
    status: str
    project_id: str
    project_name: Optional[str] = None
    project_key: Optional[str] = None
    assignee_id: Optional[str] = None
    assignee_name: Optional[str] = None
    assignee_avatar_url: Optional[str] = None
    deadline: Optional[datetime] = None
    remaining_seconds: Optional[int] = None
    overrun_seconds: Optional[int] = None
    overrun_duration: Optional[str] = None
    elapsed_pct: Optional[float] = None
    message: str
    target_route: str
    sla_summary: SLATicketSummary


class SLAAlertsResponse(BaseSchema):
    synced_at: datetime
    breach_count: int = 0
    warning_count: int = 0
    active_monitored_count: int = 0
    alerts: List[SLAAlertItem] = Field(default_factory=list)


# --- Batch 05: Reports & Analytics Schemas (Screen 01) ---

class AnalyticsKPIMetrics(BaseSchema):
    total_tickets: int = 0
    total_tickets_delta_pct: Optional[float] = None
    resolved_tickets: int = 0
    completion_rate: float = 0.0
    open_backlog: int = 0
    high_priority_backlog: int = 0
    sla_adherence_pct: Optional[float] = None
    sla_target_pct: Optional[float] = None
    avg_response_time: Optional[str] = None
    avg_response_delta: Optional[str] = None
    avg_mttr: Optional[str] = None
    avg_mttr_delta: Optional[str] = None


class VelocityTrendItem(BaseSchema):
    period_label: str
    created_count: int = 0
    resolved_count: Optional[int] = None
    target_sla: Optional[int] = None


class VelocityTrendResponse(BaseSchema):
    items: List[VelocityTrendItem] = Field(default_factory=list)
    baseline_threshold: Optional[int] = None
    net_velocity_ratio: Optional[float] = None
    sprint_velocity_pct: Optional[float] = None


class SeverityDistributionItem(BaseSchema):
    key: str
    label: str
    count: int = 0
    percentage: float = 0.0


class StatusDistributionItem(BaseSchema):
    key: str
    label: str
    count: int = 0
    percentage: float = 0.0


class SquadSLAComplianceItem(BaseSchema):
    squad_name: str
    adherence_rate: Optional[float] = None
    status: str = "unavailable"
    diff_pct: Optional[float] = None


class EmployeeWorkloadItem(BaseSchema):
    user_id: str
    name: str
    role: str
    avatar_url: Optional[str] = None
    squad: str
    resolved_count: int = 0
    mean_mttr: Optional[str] = None
    sla_adherence: Optional[float] = None
    active_tickets: int = 0
    active_capacity: Optional[int] = None
    capacity_status: Optional[str] = None

    @field_validator("avatar_url", mode="before")
    @classmethod
    def sanitize_avatar(cls, v: Optional[str]) -> Optional[str]:
        if v and isinstance(v, str):
            if "dicebear.com" in v.lower():
                return None
            return refresh_avatar_url(v)
        return v


class AnalyticsDashboardResponse(BaseSchema):
    window_label: str = "Last 30 Days"
    kpis: AnalyticsKPIMetrics
    velocity_trend: VelocityTrendResponse
    severity_distribution: List[SeverityDistributionItem] = Field(default_factory=list)
    status_distribution: List[StatusDistributionItem] = Field(default_factory=list)
    squad_sla: List[SquadSLAComplianceItem] = Field(default_factory=list)
    employees: List[EmployeeWorkloadItem] = Field(default_factory=list)
    total_employees: int = 0


class AnalyticsExportRequest(BaseSchema):
    format: str = "csv"  # csv, xlsx, pdf
    report_type: Optional[str] = "full"  # full, tickets, sla_rca, workload
    time_horizon: Optional[str] = "30d"  # today, 7d, 30d, month, all
    date_from: Optional[datetime] = None
    date_to: Optional[datetime] = None
    project_id: Optional[str] = "all"
    severity: Optional[str] = "all"
    include_sla_audit: bool = True
    include_rca_breakdown: bool = True
    include_workload_charts: bool = True


# --- Batch 13: Team / Squad Schemas ---

class TeamMemberUserSummary(BaseSchema):
    id: str
    full_name: str
    display_name: Optional[str] = None
    email: str
    avatar_url: Optional[str] = None
    role: str = "member"
    title: Optional[str] = None
    department: Optional[str] = None
    presence: Optional[str] = "offline"

    @field_validator("avatar_url", mode="before")
    @classmethod
    def sanitize_avatar(cls, v: Optional[str]) -> Optional[str]:
        if v and isinstance(v, str):
            if "dicebear.com" in v.lower():
                return None
            return refresh_avatar_url(v)
        return v


class TeamMemberRead(BaseSchema):
    id: str
    team_id: str
    user_id: str
    created_at: datetime
    user: Optional[TeamMemberUserSummary] = None


class TeamCreate(BaseSchema):
    name: str
    description: Optional[str] = None
    lead_id: Optional[str] = None
    member_ids: List[str] = Field(default_factory=list)


class TeamUpdate(BaseSchema):
    name: Optional[str] = None
    description: Optional[str] = None
    lead_id: Optional[str] = None


class TeamMemberAddRequest(BaseSchema):
    user_ids: List[str] = Field(default_factory=list)


class TeamRead(BaseSchema):
    id: str
    organization_id: str
    name: str
    description: Optional[str] = None
    lead_id: Optional[str] = None
    lead: Optional[TeamMemberUserSummary] = None
    member_count: int = 0
    members: List[TeamMemberRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: Optional[datetime] = None


# --- Batch 05: System Activity & Audit Log Schemas (Screens 02 & 03) ---

class AuditLogKPIMetrics(BaseSchema):
    event_volume_24h: int = 0
    event_volume_delta_pct: Optional[float] = None
    escalations_count: int = 0
    signoffs_count: int = 0
    automated_ingests_count: Optional[int] = None
    automated_ingests_pct: Optional[float] = None
    ledger_hash: Optional[str] = None


class AuditLogItemRead(BaseSchema):
    id: str
    log_ref: str
    created_at: datetime
    ticket_id: Optional[str] = None
    ticket_number: Optional[str] = None
    ticket_title: Optional[str] = None
    ticket_severity: Optional[str] = None
    ticket_status: Optional[str] = None
    actor: Optional[UserRead] = None
    event_type: str
    event_label: str
    description: str
    previous_value: Optional[str] = None
    new_value: Optional[str] = None
    immutable_hash: str  # Computed record fingerprint


class AuditLogsListResponse(BaseSchema):
    items: List[AuditLogItemRead] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 25
    total_pages: int = 1
    kpis: AuditLogKPIMetrics


class AuditLogDetailRead(AuditLogItemRead):
    originating_interface: str = "Not recorded"
    auth_host: str = "Not recorded"
    context_justification: Optional[str] = None
    target_entity_details: Optional[dict] = None


class AuditLogExportRequest(BaseSchema):
    format: str = "csv"  # csv, json
    time_horizon: Optional[str] = "7d"
    event_domains: Optional[List[str]] = Field(default_factory=list)
    severity: Optional[str] = "all"


# --- Support Request Schemas ---
TECHNICAL_SUPPORT_CATEGORIES = {
    "bug",
    "crash",
    "login",
    "performance",
    "broken_functionality",
    "feature_request",
    "incident",
    "api",
    "security",
    "general",
    "billing",
}
ORGANIZATION_SUPPORT_CATEGORIES = {
    "permissions",
    "project_access",
    "membership",
    "role_change",
    "internal_assistance",
    "billing",
    "general",
}


class SupportRequestCreate(BaseSchema):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    support_type: Literal["technical", "organization"] = Field(
        default="technical",
        description="Support desk routing type: technical or organization",
    )
    subject: str = Field(..., min_length=1, max_length=200, description="Summary of the support issue or problem")
    category: str = Field(..., min_length=1, max_length=50, description="Support category or domain")
    message: str = Field(..., min_length=1, max_length=5000, description="Detailed problem description or steps to reproduce")
    client_request_key: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Optional client idempotency key to prevent duplicate request creation on retry",
    )

    @field_validator("subject", "category", "message")
    @classmethod
    def strip_and_validate_non_empty(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("Field cannot be empty or contain only whitespace")
        return stripped

    @field_validator("client_request_key")
    @classmethod
    def normalize_client_key(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned if cleaned else None

    @model_validator(mode="after")
    def validate_category_for_support_type(self) -> "SupportRequestCreate":
        cat_clean = self.category.strip().lower()
        allowed = (
            ORGANIZATION_SUPPORT_CATEGORIES
            if self.support_type == "organization"
            else TECHNICAL_SUPPORT_CATEGORIES
        )
        if cat_clean not in allowed:
            raise ValueError(f"Unsupported category '{self.category}' for {self.support_type} support")
        self.category = cat_clean
        return self


class SupportConfigResponse(BaseSchema):
    technical_support_available: bool
    organization_support_available: bool
    brevo_configured: bool
    organization_name: Optional[str] = None


class SupportRequestResponse(BaseSchema):
    id: str
    reference_code: Optional[str] = None
    support_type: str = "technical"
    user_id: str
    organization_id: str
    subject: str
    category: str
    message: str
    status: str
    recipient_delivery_state: str = "queued"
    requester_delivery_state: str = "queued"
    recipient_last_error: Optional[str] = None
    requester_last_error: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


