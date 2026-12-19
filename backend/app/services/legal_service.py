"""
ENH-002 — Legal Policies, Versioning, Publication Control, and User Acceptance Service.

Stores the development Terms & Conditions (Part A) and Privacy Policy (Part B) drafts,
validates required LEGAL_* configuration without assuming company/jurisdiction defaults,
enforces controlled administrator-only publication of immutable snapshots, and records
idempotent server-timestamped UserPolicyAcceptance rows.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import hashlib
import html
import json
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import select, update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import Settings, settings
from backend.app.models import LegalPolicy, UserPolicyAcceptance
from backend.app.utils.db_errors import is_unique_constraint_violation


POLICY_TYPES = ("terms", "privacy")

_PLACEHOLDER_MARKERS = (
    "tbd",
    "todo",
    "placeholder",
    "changeme",
    "change-me",
    "change_me",
    "your-company",
    "your company",
    "company name",
    "legal_company_name",
    "legal_effective_date",
    "legal_governing_law",
    "legal_jurisdiction",
    "legal_support_email",
    "legal_privacy_email",
    "example.com",
    "example.org",
    "example.net",
)

_UNRESOLVED_DRAFT_PHRASES = (
    "require legal approval before publication",
    "must accurately identify the production providers",
    "must be confirmed before final publication",
    "must be confirmed before publication",
    "must be confirmed according to the intended customer base",
    "not approved for public",
    "not yet approved",
    "pending legal review",
    "development draft",
    "draft only",
)

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
_UNSAFE_HTML_TAG_RE = re.compile(r"<[^>]+>")
_BRACKET_PLACEHOLDER_RE = re.compile(r"\[LEGAL_[A-Z0-9_]+\]|\[(?:TBD|TODO|PLACEHOLDER)[^\]]*\]", re.IGNORECASE)


def _sanitize_plain_text(value: str) -> str:
    cleaned = "".join(ch for ch in str(value) if ch >= " " or ch in ("\n", "\t"))
    cleaned = _UNSAFE_HTML_TAG_RE.sub("", cleaned)
    return html.unescape(cleaned).strip()


def _is_placeholder_value(value: Optional[str]) -> bool:
    if value is None:
        return True
    cleaned = str(value).strip()
    if not cleaned:
        return True
    if (cleaned.startswith("[") and cleaned.endswith("]")) or (
        cleaned.startswith("<") and cleaned.endswith(">")
    ):
        return True
    lowered = cleaned.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return True
    return False


@dataclass
class LegalConfigStatus:
    valid: bool
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    missing_fields: List[str] = field(default_factory=list)
    invalid_fields: List[str] = field(default_factory=list)
    company_name: Optional[str] = None
    effective_date: Optional[date] = None
    effective_date_iso: Optional[str] = None
    governing_law: Optional[str] = None
    jurisdiction: Optional[str] = None
    support_email: Optional[str] = None
    privacy_email: Optional[str] = None


def validate_legal_config(cfg: Settings = settings) -> LegalConfigStatus:
    """
    Validate required production legal config (LEGAL_COMPANY_NAME, LEGAL_EFFECTIVE_DATE,
    LEGAL_SUPPORT_EMAIL, LEGAL_PRIVACY_EMAIL) and optional LEGAL_GOVERNING_LAW /
    LEGAL_JURISDICTION without fabricating defaults.
    """
    raw_company = getattr(cfg, "LEGAL_COMPANY_NAME", None)
    raw_date = getattr(cfg, "LEGAL_EFFECTIVE_DATE", None)
    raw_governing_law = getattr(cfg, "LEGAL_GOVERNING_LAW", None)
    raw_jurisdiction = getattr(cfg, "LEGAL_JURISDICTION", None)
    raw_support = getattr(cfg, "LEGAL_SUPPORT_EMAIL", None)
    raw_privacy = getattr(cfg, "LEGAL_PRIVACY_EMAIL", None)

    required_map = {
        "LEGAL_COMPANY_NAME": raw_company,
        "LEGAL_EFFECTIVE_DATE": raw_date,
        "LEGAL_SUPPORT_EMAIL": raw_support,
        "LEGAL_PRIVACY_EMAIL": raw_privacy,
    }
    optional_map = {
        "LEGAL_GOVERNING_LAW": raw_governing_law,
        "LEGAL_JURISDICTION": raw_jurisdiction,
    }

    missing_fields = [k for k, v in required_map.items() if not v or not str(v).strip()]
    if missing_fields:
        return LegalConfigStatus(
            valid=False,
            error_code="legal_config_incomplete",
            error_message=f"Missing required legal configuration: {', '.join(missing_fields)}.",
            missing_fields=missing_fields,
        )

    invalid_fields: List[str] = []
    for key, val in required_map.items():
        if _is_placeholder_value(val):
            invalid_fields.append(key)

    for key, val in optional_map.items():
        if val is not None and str(val).strip() and _is_placeholder_value(val):
            invalid_fields.append(key)

    parsed_date: Optional[date] = None
    try:
        parsed_date = date.fromisoformat(str(raw_date).strip())
    except ValueError:
        if "LEGAL_EFFECTIVE_DATE" not in invalid_fields:
            invalid_fields.append("LEGAL_EFFECTIVE_DATE")

    norm_support: Optional[str] = None
    try:
        info_s = validate_email(str(raw_support).strip(), check_deliverability=False)
        norm_support = info_s.normalized.lower()
        if _is_placeholder_value(norm_support) and "LEGAL_SUPPORT_EMAIL" not in invalid_fields:
            invalid_fields.append("LEGAL_SUPPORT_EMAIL")
    except EmailNotValidError:
        if "LEGAL_SUPPORT_EMAIL" not in invalid_fields:
            invalid_fields.append("LEGAL_SUPPORT_EMAIL")

    norm_privacy: Optional[str] = None
    try:
        info_p = validate_email(str(raw_privacy).strip(), check_deliverability=False)
        norm_privacy = info_p.normalized.lower()
        if _is_placeholder_value(norm_privacy) and "LEGAL_PRIVACY_EMAIL" not in invalid_fields:
            invalid_fields.append("LEGAL_PRIVACY_EMAIL")
    except EmailNotValidError:
        if "LEGAL_PRIVACY_EMAIL" not in invalid_fields:
            invalid_fields.append("LEGAL_PRIVACY_EMAIL")

    if invalid_fields:
        return LegalConfigStatus(
            valid=False,
            error_code="legal_config_invalid_or_placeholder",
            error_message=f"Invalid or placeholder legal configuration for: {', '.join(invalid_fields)}.",
            invalid_fields=invalid_fields,
        )

    clean_governing_law = (
        _sanitize_plain_text(str(raw_governing_law))
        if raw_governing_law and str(raw_governing_law).strip()
        else None
    )
    clean_jurisdiction = (
        _sanitize_plain_text(str(raw_jurisdiction))
        if raw_jurisdiction and str(raw_jurisdiction).strip()
        else None
    )

    return LegalConfigStatus(
        valid=True,
        company_name=_sanitize_plain_text(str(raw_company)),
        effective_date=parsed_date,
        effective_date_iso=parsed_date.isoformat() if parsed_date else None,
        governing_law=clean_governing_law,
        jurisdiction=clean_jurisdiction,
        support_email=norm_support,
        privacy_email=norm_privacy,
    )


# ---------------------------------------------------------------------------
# Supplied Development Policy Drafts (Parts A & B)
# Explicitly unapproved for production publication until legal sign-off and
# resolution of all listed publication blockers.
# ---------------------------------------------------------------------------

DRAFT_POLICY_DEFINITIONS: Dict[str, Dict[str, Any]] = {
    "terms": {
        "policy_type": "terms",
        "version": "1.0.0",
        "title": "Terms & Conditions",
        "product": "Live Workspace",
        "approved_for_production": False,
        "requires_reacceptance": True,
        "publication_blockers": [
            "Draft is not yet approved for public production publication.",
            "Section 13: Additional contractual liability provisions require legal approval before publication.",
            "Configuration placeholders [LEGAL_COMPANY_NAME], [LEGAL_EFFECTIVE_DATE], [LEGAL_JURISDICTION], and [LEGAL_SUPPORT_EMAIL] must be finalized.",
        ],
        "sections": [
            {
                "number": 1,
                "heading": "Introduction and acceptance",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "These Terms & Conditions govern access to and use of Live Workspace, a collaborative project management, issue tracking and organizational productivity platform operated by [LEGAL_COMPANY_NAME].",
                    },
                    {
                        "type": "paragraph",
                        "text": "By accepting these Terms and accessing the platform, you agree to comply with the applicable Terms. If you do not agree, you must not continue using the platform.",
                    },
                ],
            },
            {
                "number": 2,
                "heading": "Description of services",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Live Workspace provides tools for organizational collaboration and work management, including:",
                    },
                    {
                        "type": "list",
                        "items": [
                            "Organization and team management.",
                            "Project and task management.",
                            "Ticket creation, assignment and resolution.",
                            "Service Level Agreement (SLA) monitoring.",
                            "Root Cause Analysis (RCA).",
                            "Discussions and collaboration.",
                            "File sharing and attachments.",
                            "Notifications and email communications.",
                            "Dashboards, analytics and reporting.",
                            "Role-based access and workspace administration.",
                        ],
                    },
                    {
                        "type": "paragraph",
                        "text": "Features may be introduced, modified or discontinued as the platform evolves.",
                    },
                ],
            },
            {
                "number": 3,
                "heading": "User accounts and eligibility",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Users must have the legal capacity and appropriate organizational authorization to use the service.",
                    },
                    {"type": "paragraph", "text": "Users are responsible for:"},
                    {
                        "type": "list",
                        "items": [
                            "Providing accurate account information.",
                            "Maintaining the confidentiality of their credentials.",
                            "Completing required identity and email verification.",
                            "Protecting their account from unauthorized access.",
                            "Reporting suspected unauthorized activity promptly.",
                        ],
                    },
                    {
                        "type": "paragraph",
                        "text": "Users must not impersonate another person or create accounts for fraudulent purposes.",
                    },
                ],
            },
            {
                "number": 4,
                "heading": "Organizations and workspace administration",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Live Workspace allows authorized users to create, manage and participate in organizations.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Organization owners and authorized administrators may manage memberships, permissions, projects, assignments, workspace settings and organizational information according to their assigned privileges.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Users joining an organization must comply with its applicable internal policies and authorization requirements.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Organizations are responsible for determining appropriate access permissions and ensuring that their use of the platform complies with applicable laws.",
                    },
                ],
            },
            {
                "number": 5,
                "heading": "Roles and access permissions",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Access to platform features and organizational content depends on assigned roles, memberships, project visibility and applicable permissions.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Users must not attempt to bypass access restrictions, obtain unauthorized information or interfere with another user's permissions.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Organization membership does not automatically authorize access to every restricted project or resource.",
                    },
                ],
            },
            {
                "number": 6,
                "heading": "Acceptable use",
                "blocks": [
                    {"type": "paragraph", "text": "Users must not use Live Workspace to:"},
                    {
                        "type": "list",
                        "items": [
                            "Engage in unlawful, fraudulent or malicious activities.",
                            "Upload malware or harmful content.",
                            "Harass, threaten or impersonate others.",
                            "Distribute spam or unauthorized communications.",
                            "Access another organization or account without authorization.",
                            "Attempt to bypass authentication or security controls.",
                            "Interfere with platform availability or infrastructure.",
                            "Upload content that infringes intellectual property or privacy rights.",
                            "Extract confidential information without authorization.",
                        ],
                    },
                ],
            },
            {
                "number": 7,
                "heading": "User-generated content and organizational data",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Users and organizations retain applicable ownership rights in the content they submit to Live Workspace.",
                    },
                    {
                        "type": "paragraph",
                        "text": "By submitting content, users authorize [LEGAL_COMPANY_NAME] to process, store, transmit and display that content as reasonably necessary to provide, maintain, secure and support the service.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Users must have appropriate authorization to upload documents, attachments, personal information and other organizational content.",
                    },
                    {
                        "type": "paragraph",
                        "text": "The platform does not claim ownership of customer-created projects, tasks, tickets, discussions or uploaded documents merely because they are stored within the service.",
                    },
                ],
            },
            {
                "number": 8,
                "heading": "Intellectual property",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "The Live Workspace application, software, branding, interface and proprietary platform components are protected by applicable intellectual property laws.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Except where expressly permitted by applicable licenses or law, users must not reproduce, distribute, modify or commercially exploit proprietary platform components without authorization.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Third-party components remain subject to their respective licenses and ownership rights.",
                    },
                ],
            },
            {
                "number": 9,
                "heading": "Service availability and operational limitations",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "[LEGAL_COMPANY_NAME] aims to maintain a reliable and secure service. However, uninterrupted availability cannot be guaranteed.",
                    },
                    {
                        "type": "paragraph",
                        "text": "The platform may experience interruptions due to maintenance, updates, infrastructure issues, network failures or circumstances outside reasonable control.",
                    },
                    {
                        "type": "paragraph",
                        "text": "SLA monitoring features within Live Workspace are organizational work-management tools and do not independently establish a contractual service availability guarantee from the platform provider.",
                    },
                ],
            },
            {
                "number": 10,
                "heading": "Third-party services",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Live Workspace may rely on third-party infrastructure and service providers for hosting, databases, authentication, email delivery, file storage and related operational functionality.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Third-party services may be subject to their own applicable terms and privacy policies.",
                    },
                ],
            },
            {
                "number": 11,
                "heading": "Privacy and data protection",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Personal information is handled in accordance with the Live Workspace Privacy Policy and applicable legal obligations.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Users should review the Privacy Policy to understand the categories of information processed, processing purposes and applicable rights.",
                    },
                ],
            },
            {
                "number": 12,
                "heading": "Account suspension and termination",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Access may be restricted, suspended or terminated where reasonably necessary due to security concerns, unauthorized activity, material violations of these Terms, legal requirements or organizational membership changes.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Organization administrators may remove or modify membership and access within their authorized scope.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Account termination does not automatically require deletion of all organizational records, particularly where retention is necessary for legitimate organizational, contractual or legal purposes.",
                    },
                ],
            },
            {
                "number": 13,
                "heading": "Limitation of liability",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "To the extent permitted by applicable law, [LEGAL_COMPANY_NAME] shall not be responsible for losses resulting from unauthorized use of accounts, misuse of the platform, inaccurate user-submitted information or circumstances outside its reasonable control.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Nothing in these Terms excludes or limits liability or statutory rights where such exclusion or limitation is prohibited by applicable law.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Any additional contractual liability provisions require legal approval before publication.",
                    },
                ],
            },
            {
                "number": 14,
                "heading": "Changes to these Terms",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "These Terms may be updated to reflect changes in platform functionality, operational practices or legal requirements.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Updated versions will identify their applicable effective date. Users will be notified of material changes and required to accept updated Terms where appropriate.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Previously accepted versions will remain preserved for applicable recordkeeping purposes.",
                    },
                ],
            },
            {
                "number": 15,
                "heading": "Governing law and contact",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "These Terms are subject to applicable law. The governing law and dispute resolution jurisdiction shall be determined through the approved legal configuration represented by [LEGAL_JURISDICTION], subject to mandatory legal rights and protections.",
                    },
                    {
                        "type": "paragraph",
                        "text": "For questions concerning these Terms or the platform, contact:",
                    },
                    {
                        "type": "paragraph",
                        "text": "[LEGAL_COMPANY_NAME]\nEmail: [LEGAL_SUPPORT_EMAIL]",
                    },
                ],
            },
        ],
    },
    "privacy": {
        "policy_type": "privacy",
        "version": "1.0.0",
        "title": "Privacy Policy",
        "product": "Live Workspace",
        "approved_for_production": False,
        "requires_reacceptance": True,
        "publication_blockers": [
            "Draft is not yet approved for public production publication.",
            "Section 8: Final published policy must accurately identify production providers and relevant processing arrangements.",
            "Section 11: Specific retention periods, deletion procedures, and backup retention practices must be confirmed before final publication.",
            "Section 12: Actual hosting locations and international transfer arrangements must be confirmed before publication.",
            "Section 14: Final eligibility requirements must be confirmed according to intended customer base and applicable law.",
            "Configuration placeholders [LEGAL_COMPANY_NAME], [LEGAL_EFFECTIVE_DATE], and [LEGAL_PRIVACY_EMAIL] must be finalized.",
        ],
        "sections": [
            {
                "number": 1,
                "heading": "Introduction",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "This Privacy Policy describes how [LEGAL_COMPANY_NAME] processes personal information in connection with Live Workspace.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Depending on the circumstances, [LEGAL_COMPANY_NAME] may process information for its own platform administration purposes or on behalf of customer organizations.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Customer organizations may independently determine how information within their workspaces is collected, used and managed.",
                    },
                ],
            },
            {
                "number": 2,
                "heading": "Information we collect",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Depending on the features used, Live Workspace may process the following categories of information.",
                    },
                    {"type": "subheading", "text": "Account information"},
                    {
                        "type": "list",
                        "items": [
                            "Name and email address.",
                            "Account identifiers and profile information.",
                            "Profile images, where provided.",
                            "Authentication and email verification information.",
                            "Account preferences.",
                        ],
                    },
                    {"type": "subheading", "text": "Organization information"},
                    {
                        "type": "list",
                        "items": [
                            "Organization name and branding.",
                            "Membership details and assigned roles.",
                            "Invitations and membership requests.",
                            "Team and project assignments.",
                            "Workspace configuration.",
                        ],
                    },
                    {"type": "subheading", "text": "Workspace content"},
                    {
                        "type": "list",
                        "items": [
                            "Projects, tasks and tickets.",
                            "Discussions, comments and replies.",
                            "Uploaded documents and attachments.",
                            "RCA records and ticket assignment history.",
                            "SLA-related information.",
                            "Activity records and notifications.",
                        ],
                    },
                    {"type": "subheading", "text": "Technical and operational information"},
                    {
                        "type": "list",
                        "items": [
                            "Authentication and session records.",
                            "Device, browser or network information where collected.",
                            "Application activity and diagnostic logs.",
                            "Security-related events.",
                            "User availability or presence information.",
                        ],
                    },
                    {"type": "subheading", "text": "Support information"},
                    {
                        "type": "list",
                        "items": [
                            "Support request categories, subjects and descriptions.",
                            "Requester identity and contact information.",
                            "Support reference identifiers.",
                            "Email delivery status and related operational records.",
                        ],
                    },
                ],
            },
            {
                "number": 3,
                "heading": "How information is collected",
                "blocks": [
                    {"type": "paragraph", "text": "Information may be collected when users:"},
                    {
                        "type": "list",
                        "items": [
                            "Register or authenticate.",
                            "Join or create an organization.",
                            "Accept invitations.",
                            "Update account or workspace settings.",
                            "Create or interact with projects, tasks, tickets and discussions.",
                            "Upload attachments.",
                            "Submit support requests.",
                            "Use platform features that generate operational or security records.",
                        ],
                    },
                    {
                        "type": "paragraph",
                        "text": "Information may also be received from authorized organization administrators and supported authentication providers.",
                    },
                ],
            },
            {
                "number": 4,
                "heading": "How information is used",
                "blocks": [
                    {"type": "paragraph", "text": "Information may be processed to:"},
                    {
                        "type": "list",
                        "items": [
                            "Provide and maintain Live Workspace.",
                            "Authenticate users and manage sessions.",
                            "Verify email ownership.",
                            "Manage organizations, memberships and permissions.",
                            "Enable project management and collaboration.",
                            "Process assignments, notifications and SLA-related functionality.",
                            "Deliver account, invitation and support communications.",
                            "Generate authorized dashboards, analytics and reports.",
                            "Investigate technical issues and security incidents.",
                            "Maintain appropriate operational and audit records.",
                            "Comply with applicable legal obligations.",
                        ],
                    },
                    {
                        "type": "paragraph",
                        "text": "Processing must rely on an applicable lawful basis where required by law. Acknowledgment of this Privacy Policy does not constitute blanket consent to unrelated processing.",
                    },
                ],
            },
            {
                "number": 5,
                "heading": "Organizational access and visibility",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Information submitted within an organization may be accessible to authorized organization owners, administrators, project members and other users according to applicable permissions.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Examples include assignments, ticket history, discussion messages, project records and organizational reports.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Restricted project content and internal communications are subject to applicable access controls.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Users should avoid uploading unnecessary sensitive or confidential personal information.",
                    },
                ],
            },
            {
                "number": 6,
                "heading": "Authentication and Google sign-in",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Live Workspace may support email-based authentication and Google sign-in.",
                    },
                    {
                        "type": "paragraph",
                        "text": "When users choose Google sign-in, the platform may receive authorized identity information such as name, email address and account identifiers necessary for authentication.",
                    },
                    {
                        "type": "paragraph",
                        "text": "The platform does not require access to unrelated Google account content merely to provide sign-in functionality.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Authentication information is processed to establish identity, manage sessions, prevent unauthorized access and maintain account security.",
                    },
                ],
            },
            {
                "number": 7,
                "heading": "Cookies and session technologies",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Live Workspace uses cookies and related session technologies where necessary for authentication, session management, security and application functionality.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Additional analytics, advertising or tracking technologies must be disclosed if introduced and managed according to applicable legal requirements.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Users may manage browser cookie settings, although disabling essential cookies may prevent authentication or other required functionality.",
                    },
                ],
            },
            {
                "number": 8,
                "heading": "Third-party service providers",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Live Workspace may use authorized service providers to support its operations, including:",
                    },
                    {
                        "type": "list",
                        "items": [
                            "Neon PostgreSQL for database infrastructure.",
                            "Brevo for transactional email communications.",
                            "Configured object storage providers for uploaded files.",
                            "Google for supported authentication functionality.",
                            "Configured application hosting and infrastructure providers.",
                        ],
                    },
                    {
                        "type": "paragraph",
                        "text": "These providers may process information necessary to deliver their respective services.",
                    },
                    {
                        "type": "paragraph",
                        "text": "The final published policy must accurately identify the production providers and relevant processing arrangements.",
                    },
                ],
            },
            {
                "number": 9,
                "heading": "Information sharing",
                "blocks": [
                    {"type": "paragraph", "text": "Information may be shared with:"},
                    {
                        "type": "list",
                        "items": [
                            "Authorized members of the relevant organization.",
                            "Service providers supporting platform operations.",
                            "Authorized support personnel where necessary.",
                            "Legal or regulatory authorities where disclosure is required by law.",
                            "Other recipients where legally permitted and appropriately authorized.",
                        ],
                    },
                    {
                        "type": "paragraph",
                        "text": "Support requests may be routed to the configured platform support recipient or the relevant organization's designated support recipient, depending on the selected support type.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Information must not be disclosed to unauthorized organizations or users.",
                    },
                ],
            },
            {
                "number": 10,
                "heading": "Data security",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Live Workspace employs technical and organizational safeguards intended to protect information against unauthorized access, alteration, disclosure and loss.",
                    },
                    {"type": "paragraph", "text": "These may include:"},
                    {
                        "type": "list",
                        "items": [
                            "Authentication and email verification.",
                            "Role-based access controls.",
                            "Organization and project access restrictions.",
                            "Secure session management.",
                            "Controlled attachment access.",
                            "Operational and security monitoring.",
                        ],
                    },
                    {
                        "type": "paragraph",
                        "text": "No electronic system can guarantee absolute security.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Users and organizations are also responsible for protecting credentials and appropriately managing their access permissions.",
                    },
                ],
            },
            {
                "number": 11,
                "heading": "Data retention and deletion",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Information is retained for periods reasonably necessary to provide the service, support organizational operations, maintain security and audit records, resolve disputes and comply with applicable legal obligations.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Retention periods may vary depending on the category of information and applicable organizational or legal requirements.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Removing a user from an organization does not necessarily delete organizational work records created by that user.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Specific retention periods, deletion procedures and backup retention practices must be confirmed before final publication.",
                    },
                ],
            },
            {
                "number": 12,
                "heading": "International data processing",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Depending on the configured infrastructure and service providers, information may be processed or stored in locations outside a user's country of residence.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Where applicable, appropriate legal safeguards must be established for international transfers of personal information.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Actual hosting locations and applicable transfer arrangements must be confirmed before publication.",
                    },
                ],
            },
            {
                "number": 13,
                "heading": "User rights and choices",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Depending on applicable law, users may have rights to:",
                    },
                    {
                        "type": "list",
                        "items": [
                            "Request access to their personal information.",
                            "Request correction of inaccurate information.",
                            "Request deletion where applicable.",
                            "Request restriction of or object to certain processing.",
                            "Request data portability where applicable.",
                            "Withdraw consent where processing relies on consent.",
                            "Raise privacy-related complaints.",
                        ],
                    },
                    {
                        "type": "paragraph",
                        "text": "Requests may require identity verification and coordination with the relevant organization.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Certain requests may be subject to legitimate retention requirements and applicable legal exceptions.",
                    },
                ],
            },
            {
                "number": 14,
                "heading": "Children's privacy",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "Live Workspace is intended for authorized organizational and professional collaboration.",
                    },
                    {
                        "type": "paragraph",
                        "text": "The service is not specifically designed for children. Applicable age requirements and parental authorization obligations must be respected.",
                    },
                    {
                        "type": "paragraph",
                        "text": "The final eligibility requirements must be confirmed according to the intended customer base and applicable law.",
                    },
                ],
            },
            {
                "number": 15,
                "heading": "Policy updates and contact",
                "blocks": [
                    {
                        "type": "paragraph",
                        "text": "This Privacy Policy may be updated to reflect changes in platform functionality, data processing practices or legal requirements.",
                    },
                    {
                        "type": "paragraph",
                        "text": "Updated policies will identify their version and effective date. Material changes will be communicated where appropriate.",
                    },
                    {
                        "type": "paragraph",
                        "text": "For privacy-related questions or requests, contact:",
                    },
                    {
                        "type": "paragraph",
                        "text": "[LEGAL_COMPANY_NAME]\nEmail: [LEGAL_PRIVACY_EMAIL]",
                    },
                ],
            },
        ],
    },
}


class LegalPublicationError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _resolve_governing_law_clause(
    governing_law: Optional[str],
    jurisdiction: Optional[str],
) -> Optional[str]:
    if governing_law and jurisdiction:
        return (
            f"These Terms are governed by the laws of {governing_law}, and any disputes "
            f"shall be subject to the jurisdiction of {jurisdiction}, subject to mandatory legal rights and protections."
        )
    if governing_law:
        return (
            f"These Terms are governed by the laws of {governing_law}, "
            "subject to mandatory legal rights and protections."
        )
    if jurisdiction:
        return (
            f"These Terms are subject to applicable law and the dispute resolution jurisdiction of {jurisdiction}, "
            "subject to mandatory legal rights and protections."
        )
    return None


def _substitute_placeholders(text_val: str, cfg: LegalConfigStatus) -> str:
    rendered = str(text_val)
    if "[LEGAL_GOVERNING_LAW]" in rendered and not cfg.governing_law:
        raise LegalPublicationError(
            "unresolved_legal_placeholder",
            "Policy text references [LEGAL_GOVERNING_LAW], but LEGAL_GOVERNING_LAW is not configured.",
        )
    if "[LEGAL_JURISDICTION]" in rendered and not cfg.jurisdiction:
        raise LegalPublicationError(
            "unresolved_legal_placeholder",
            "Policy text references [LEGAL_JURISDICTION], but LEGAL_JURISDICTION is not configured.",
        )
    rendered = rendered.replace("[LEGAL_COMPANY_NAME]", cfg.company_name or "")
    rendered = rendered.replace("[LEGAL_EFFECTIVE_DATE]", cfg.effective_date_iso or "")
    if cfg.governing_law:
        rendered = rendered.replace("[LEGAL_GOVERNING_LAW]", cfg.governing_law)
    if cfg.jurisdiction:
        rendered = rendered.replace("[LEGAL_JURISDICTION]", cfg.jurisdiction)
    rendered = rendered.replace("[LEGAL_SUPPORT_EMAIL]", cfg.support_email or "")
    rendered = rendered.replace("[LEGAL_PRIVACY_EMAIL]", cfg.privacy_email or "")
    return _sanitize_plain_text(rendered)


def _assert_finalized_text(text_val: str) -> None:
    if _UNSAFE_HTML_TAG_RE.search(text_val):
        raise LegalPublicationError(
            "unsafe_policy_markup",
            "Policy content must not contain raw HTML tags or unsafe markup.",
        )
    if _BRACKET_PLACEHOLDER_RE.search(text_val):
        raise LegalPublicationError(
            "unresolved_legal_placeholder",
            "Policy content still contains unresolved placeholder tokens.",
        )
    lowered = text_val.lower()
    for phrase in _UNRESOLVED_DRAFT_PHRASES:
        if phrase in lowered:
            raise LegalPublicationError(
                "unresolved_drafting_note",
                f"Policy content contains unresolved drafting note ('{phrase}') and cannot be published.",
            )


def _validate_and_render_sections(
    policy_type: str,
    sections: Optional[List[Dict[str, Any]]],
    cfg: LegalConfigStatus,
) -> List[Dict[str, Any]]:
    if not isinstance(sections, list) or len(sections) == 0:
        raise LegalPublicationError(
            "explicitly_finalized_content_required",
            "Explicitly finalized policy sections are required for publication; development drafts cannot be published automatically.",
        )
    if sections == DRAFT_POLICY_DEFINITIONS[policy_type]["sections"]:
        raise LegalPublicationError(
            "unapproved_development_draft",
            "Unmodified development draft content cannot be published; supply explicitly finalized policy sections.",
        )

    rendered_sections: List[Dict[str, Any]] = []
    for sec in sections:
        if not isinstance(sec, dict) or "number" not in sec or not sec.get("heading"):
            raise LegalPublicationError(
                "invalid_policy_structure",
                "Each policy section must include 'number', 'heading', and 'blocks'.",
            )
        raw_heading = str(sec["heading"])
        _assert_finalized_text(raw_heading)
        clean_heading = _substitute_placeholders(raw_heading, cfg)
        if not clean_heading:
            raise LegalPublicationError("invalid_policy_structure", "Section heading cannot be empty.")

        clean_blocks: List[Dict[str, Any]] = []
        raw_blocks = sec.get("blocks")
        if not isinstance(raw_blocks, list) or len(raw_blocks) == 0:
            raise LegalPublicationError(
                "invalid_policy_structure",
                f"Section {sec['number']} must contain at least one content block.",
            )
        for blk in raw_blocks:
            if not isinstance(blk, dict):
                raise LegalPublicationError("invalid_policy_structure", "Invalid policy content block.")
            btype = blk.get("type")
            if btype == "optional_clause" and blk.get("clause") == "governing_law_jurisdiction":
                clause = _resolve_governing_law_clause(cfg.governing_law, cfg.jurisdiction)
                if clause:
                    clean_blocks.append({"type": "paragraph", "text": clause})
                continue
            if btype in ("paragraph", "subheading"):
                raw_txt = str(blk.get("text") or "")
                _assert_finalized_text(raw_txt)
                clean_txt = _substitute_placeholders(raw_txt, cfg)
                _assert_finalized_text(clean_txt)
                if not clean_txt:
                    raise LegalPublicationError("invalid_policy_structure", "Paragraph text cannot be empty.")
                clean_blocks.append({"type": btype, "text": clean_txt})
            elif btype == "list":
                raw_items = blk.get("items")
                if not isinstance(raw_items, list) or len(raw_items) == 0:
                    raise LegalPublicationError("invalid_policy_structure", "List block must contain items.")
                clean_items: List[str] = []
                for it in raw_items:
                    raw_it = str(it or "")
                    _assert_finalized_text(raw_it)
                    clean_it = _substitute_placeholders(raw_it, cfg)
                    _assert_finalized_text(clean_it)
                    if not clean_it:
                        raise LegalPublicationError("invalid_policy_structure", "List item cannot be empty.")
                    clean_items.append(clean_it)
                clean_blocks.append({"type": "list", "items": clean_items})
            else:
                raise LegalPublicationError(
                    "invalid_policy_structure",
                    f"Unsupported policy block type '{btype}'.",
                )

        if not clean_blocks:
            raise LegalPublicationError(
                "invalid_policy_structure",
                f"Section {sec['number']} produced no renderable blocks.",
            )
        rendered_sections.append(
            {
                "number": int(sec["number"]),
                "heading": clean_heading,
                "blocks": clean_blocks,
            }
        )
    return rendered_sections


def build_policy_snapshot(
    *,
    policy_type: str,
    version: str,
    cfg: LegalConfigStatus,
    approved_sections: Optional[List[Dict[str, Any]]],
    title: Optional[str] = None,
) -> Tuple[str, str, Dict[str, Any]]:
    """
    Build an immutable, sanitized JSON policy snapshot and its SHA-256 content hash
    from explicitly finalized policy sections (never falling back to unapproved drafts).
    """
    if policy_type not in POLICY_TYPES:
        raise LegalPublicationError("invalid_policy_type", f"Unsupported policy_type '{policy_type}'.")
    if not _SEMVER_RE.match((version or "").strip()):
        raise LegalPublicationError(
            "invalid_policy_version",
            "Policy version must follow semantic versioning (e.g., 1.0.0).",
        )
    if not cfg.valid or not cfg.effective_date_iso or not cfg.company_name:
        raise LegalPublicationError(
            cfg.error_code or "legal_config_invalid",
            cfg.error_message or "Legal configuration is incomplete.",
        )

    base_def = DRAFT_POLICY_DEFINITIONS[policy_type]
    resolved_title = _sanitize_plain_text(title or base_def["title"])
    _assert_finalized_text(resolved_title)
    rendered_sections = _validate_and_render_sections(policy_type, approved_sections, cfg)
    contact_email = cfg.support_email if policy_type == "terms" else cfg.privacy_email

    snapshot_obj: Dict[str, Any] = {
        "product": base_def["product"],
        "policy_type": policy_type,
        "title": resolved_title,
        "version": version.strip(),
        "effective_date": cfg.effective_date_iso,
        "company_name": cfg.company_name,
        "governing_law": cfg.governing_law if policy_type == "terms" else None,
        "jurisdiction": cfg.jurisdiction if policy_type == "terms" else None,
        "contact_email": contact_email,
        "sections": rendered_sections,
    }
    canonical_json = json.dumps(snapshot_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if _BRACKET_PLACEHOLDER_RE.search(canonical_json):
        raise LegalPublicationError(
            "unresolved_legal_placeholder",
            "Policy snapshot still contains unresolved placeholder tokens.",
        )
    content_hash = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    return canonical_json, content_hash, snapshot_obj


def serialize_published_policy(policy: LegalPolicy) -> Dict[str, Any]:
    """
    Serialize an immutable LegalPolicy database record for public API responses.
    Reads strictly from the persisted snapshot, never re-interpolating current env vars.
    """
    snapshot = json.loads(policy.content_snapshot)
    pub_dt = policy.published_at
    if pub_dt and pub_dt.tzinfo is None:
        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
    eff_iso = (
        policy.effective_date.isoformat()
        if hasattr(policy.effective_date, "isoformat")
        else str(policy.effective_date)
    )
    return {
        "id": policy.id,
        "policy_type": policy.policy_type,
        "version": policy.version,
        "title": policy.title,
        "product": snapshot.get("product", "Live Workspace"),
        "effective_date": snapshot.get("effective_date", eff_iso),
        "company_name": snapshot.get("company_name", policy.company_name),
        "governing_law": snapshot.get("governing_law", getattr(policy, "governing_law", None)),
        "jurisdiction": snapshot.get("jurisdiction", policy.jurisdiction),
        "contact_email": snapshot.get("contact_email", policy.contact_email),
        "sections": snapshot.get("sections", []),
        "content_hash": policy.content_hash,
        "requires_reacceptance": bool(policy.requires_reacceptance),
        "published_at": pub_dt.isoformat() if pub_dt else None,
        "is_active": bool(policy.is_active),
    }


async def _prepare_and_stage_policy(
    db: AsyncSession,
    *,
    policy_type: str,
    version: str,
    approved_by: str,
    approval_reference: str,
    legal_approved: bool,
    blockers_resolved: bool,
    requires_reacceptance: bool,
    title: Optional[str],
    approved_sections: Optional[List[Dict[str, Any]]],
    cfg_status: LegalConfigStatus,
    now: datetime,
) -> LegalPolicy:
    if not legal_approved:
        raise LegalPublicationError(
            "legal_approval_required",
            "Explicit legal approval (legal_approved=True) is required before publishing policies.",
        )
    if not blockers_resolved:
        raise LegalPublicationError(
            "publication_blockers_unresolved",
            "Draft publication blockers must be explicitly resolved before publishing policies.",
        )

    approver_clean = _sanitize_plain_text(approved_by or "")
    ref_clean = _sanitize_plain_text(approval_reference or "")
    if len(approver_clean) < 2 or len(ref_clean) < 2:
        raise LegalPublicationError(
            "approval_metadata_required",
            "approved_by and approval_reference are required to publish a policy.",
        )

    if not cfg_status.valid:
        raise LegalPublicationError(
            cfg_status.error_code or "legal_config_invalid",
            cfg_status.error_message or "Legal configuration is invalid or incomplete.",
        )

    clean_version = (version or "").strip()
    canonical_json, content_hash, _ = build_policy_snapshot(
        policy_type=policy_type,
        version=clean_version,
        cfg=cfg_status,
        approved_sections=approved_sections,
        title=title,
    )

    existing_res = await db.execute(
        select(LegalPolicy.id).where(
            LegalPolicy.policy_type == policy_type,
            LegalPolicy.version == clean_version,
        )
    )
    if existing_res.scalars().first():
        raise LegalPublicationError(
            "policy_version_exists",
            f"Policy '{policy_type}' version '{clean_version}' already exists and is immutable.",
        )

    # Lock active row (PostgreSQL FOR UPDATE) before deactivating to prevent concurrent activation races
    active_rows_res = await db.execute(
        select(LegalPolicy)
        .where(LegalPolicy.policy_type == policy_type, LegalPolicy.is_active.is_(True))
        .with_for_update()
    )
    for prior in active_rows_res.scalars().all():
        prior.is_active = False

    await db.flush()

    contact_email = cfg_status.support_email if policy_type == "terms" else cfg_status.privacy_email
    new_policy = LegalPolicy(
        id=str(uuid.uuid4()),
        policy_type=policy_type,
        version=clean_version,
        title=_sanitize_plain_text(title or DRAFT_POLICY_DEFINITIONS[policy_type]["title"]),
        effective_date=cfg_status.effective_date,
        company_name=cfg_status.company_name,
        governing_law=cfg_status.governing_law if policy_type == "terms" else None,
        jurisdiction=cfg_status.jurisdiction if policy_type == "terms" else None,
        contact_email=contact_email,
        content_snapshot=canonical_json,
        content_hash=content_hash,
        is_active=True,
        requires_reacceptance=bool(requires_reacceptance),
        approved_by=approver_clean,
        approval_reference=ref_clean,
        published_at=now,
        created_at=now,
    )
    db.add(new_policy)
    return new_policy


async def publish_legal_policy(
    db: AsyncSession,
    *,
    policy_type: str,
    version: str,
    approved_by: str,
    approval_reference: str,
    approved_sections: Optional[List[Dict[str, Any]]] = None,
    legal_approved: bool = False,
    blockers_resolved: bool = False,
    requires_reacceptance: bool = True,
    title: Optional[str] = None,
    cfg: Optional[LegalConfigStatus] = None,
) -> LegalPolicy:
    """
    Controlled deployment-administrator publication of a single immutable finalized legal policy.
    Requires explicitly finalized content (never auto-publishes drafts or unresolved notes).
    """
    cfg_status = cfg or validate_legal_config(settings)
    now = datetime.now(timezone.utc)
    new_policy = await _prepare_and_stage_policy(
        db,
        policy_type=policy_type,
        version=version,
        approved_by=approved_by,
        approval_reference=approval_reference,
        legal_approved=legal_approved,
        blockers_resolved=blockers_resolved,
        requires_reacceptance=requires_reacceptance,
        title=title,
        approved_sections=approved_sections,
        cfg_status=cfg_status,
        now=now,
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_constraint_violation(
            exc,
            constraint_names=("uq_legal_policies_type_version", "uq_legal_policies_active_type"),
            column_tokens=("legal_policies.policy_type", "legal_policies.version"),
        ):
            raise LegalPublicationError(
                "policy_publication_conflict",
                f"Concurrent or duplicate publication conflict for '{policy_type}' version '{(version or '').strip()}'.",
            ) from exc
        raise

    await db.refresh(new_policy)
    return new_policy


async def publish_legal_policies_bundle(
    db: AsyncSession,
    *,
    policies: List[Dict[str, Any]],
    approved_by: str,
    approval_reference: str,
    legal_approved: bool = False,
    blockers_resolved: bool = False,
    requires_reacceptance: bool = True,
    cfg: Optional[LegalConfigStatus] = None,
) -> List[LegalPolicy]:
    """
    Atomically publish multiple finalized legal policies (e.g. Terms & Privacy together)
    within a single database transaction so partial publication cannot occur.
    """
    if not policies:
        raise LegalPublicationError("empty_publication_bundle", "At least one policy payload is required.")
    seen_types = set()
    for p in policies:
        pt = p.get("policy_type")
        if pt in seen_types:
            raise LegalPublicationError(
                "duplicate_policy_type_in_bundle",
                f"Duplicate policy_type '{pt}' in publication bundle.",
            )
        seen_types.add(pt)

    cfg_status = cfg or validate_legal_config(settings)
    now = datetime.now(timezone.utc)
    staged: List[LegalPolicy] = []
    try:
        for item in policies:
            staged_pol = await _prepare_and_stage_policy(
                db,
                policy_type=str(item.get("policy_type") or ""),
                version=str(item.get("version") or ""),
                approved_by=approved_by,
                approval_reference=approval_reference,
                legal_approved=legal_approved,
                blockers_resolved=blockers_resolved,
                requires_reacceptance=item.get("requires_reacceptance", requires_reacceptance),
                title=item.get("title"),
                approved_sections=item.get("approved_sections"),
                cfg_status=cfg_status,
                now=now,
            )
            staged.append(staged_pol)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise LegalPublicationError(
            "policy_publication_conflict",
            "Concurrent or duplicate publication conflict during atomic bundle activation.",
        ) from exc
    except Exception:
        await db.rollback()
        raise

    for pol in staged:
        await db.refresh(pol)
    return staged


async def get_active_legal_policies(db: AsyncSession) -> Dict[str, Optional[LegalPolicy]]:
    res = await db.execute(select(LegalPolicy).where(LegalPolicy.is_active.is_(True)))
    active: Dict[str, Optional[LegalPolicy]] = {"terms": None, "privacy": None}
    for row in res.scalars().all():
        if row.policy_type in active:
            active[row.policy_type] = row
    return active


def _policy_brief(policy: Optional[LegalPolicy]) -> Optional[Dict[str, Any]]:
    if not policy:
        return None
    eff_iso = (
        policy.effective_date.isoformat()
        if hasattr(policy.effective_date, "isoformat")
        else str(policy.effective_date)
    )
    pub_dt = policy.published_at
    if pub_dt and pub_dt.tzinfo is None:
        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
    return {
        "id": policy.id,
        "policy_type": policy.policy_type,
        "version": policy.version,
        "title": policy.title,
        "effective_date": eff_iso,
        "requires_reacceptance": bool(policy.requires_reacceptance),
        "published_at": pub_dt.isoformat() if pub_dt else None,
        "content_hash": policy.content_hash,
    }


async def get_user_legal_status(
    user_id: Optional[str],
    db: AsyncSession,
    cfg_settings: Settings = settings,
) -> Dict[str, Any]:
    """
    Evaluate whether an authenticated user has accepted the active Terms & Privacy policies.
    - In development/testing with no published policies, requires_acceptance=False so local workflows
      are not blocked solely by unpublished drafts.
    - In production with missing published policies or invalid legal config, signals unavailable/blocking state.
    - Once published, any user missing acceptance for the active policy (or prior version when
      requires_reacceptance=False) is required to accept before normal workspace access.
    """
    active = await get_active_legal_policies(db)
    active_terms = active["terms"]
    active_privacy = active["privacy"]
    policies_published = bool(active_terms and active_privacy)

    cfg_status = validate_legal_config(cfg_settings)

    if not policies_published:
        if cfg_settings.is_production:
            return {
                "policies_published": False,
                "legal_config_valid": cfg_status.valid,
                "requires_acceptance": False,
                "production_blocked": True,
                "reason": "policies_unpublished",
                "missing_policies": [p for p in POLICY_TYPES if active[p] is None],
                "terms": None,
                "privacy": None,
            }
        return {
            "policies_published": False,
            "legal_config_valid": cfg_status.valid,
            "requires_acceptance": False,
            "production_blocked": False,
            "reason": None,
            "missing_policies": [],
            "terms": None,
            "privacy": None,
        }

    acceptances: List[UserPolicyAcceptance] = []
    if user_id:
        acc_res = await db.execute(
            select(UserPolicyAcceptance).where(UserPolicyAcceptance.user_id == user_id)
        )
        acceptances = list(acc_res.scalars().all())

    by_policy_id = {a.policy_id: a for a in acceptances}
    by_type: Dict[str, List[UserPolicyAcceptance]] = {"terms": [], "privacy": []}
    for a in acceptances:
        if a.policy_type in by_type:
            by_type[a.policy_type].append(a)

    missing_policies: List[str] = []
    any_reacceptance = False
    per_policy_info: Dict[str, Dict[str, Any]] = {}

    for ptype in POLICY_TYPES:
        pol = active[ptype]
        assert pol is not None
        exact_acc = by_policy_id.get(pol.id)
        prior_accs = sorted(
            by_type[ptype],
            key=lambda x: x.accepted_at or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        accepted = False
        accepted_version: Optional[str] = None
        accepted_at_iso: Optional[str] = None

        if exact_acc is not None:
            accepted = True
            accepted_version = exact_acc.policy_version
            acc_dt = exact_acc.accepted_at
            if acc_dt and acc_dt.tzinfo is None:
                acc_dt = acc_dt.replace(tzinfo=timezone.utc)
            accepted_at_iso = acc_dt.isoformat() if acc_dt else None
        elif not pol.requires_reacceptance and prior_accs:
            accepted = True
            latest_prior = prior_accs[0]
            accepted_version = latest_prior.policy_version
            acc_dt = latest_prior.accepted_at
            if acc_dt and acc_dt.tzinfo is None:
                acc_dt = acc_dt.replace(tzinfo=timezone.utc)
            accepted_at_iso = acc_dt.isoformat() if acc_dt else None
        else:
            missing_policies.append(ptype)
            if prior_accs:
                any_reacceptance = True
                accepted_version = prior_accs[0].policy_version

        brief = _policy_brief(pol) or {}
        per_policy_info[ptype] = {
            **brief,
            "accepted": accepted,
            "accepted_version": accepted_version,
            "accepted_at": accepted_at_iso,
            "prior_acceptance_exists": bool(prior_accs),
        }

    requires_acceptance = len(missing_policies) > 0
    reason: Optional[str] = None
    if requires_acceptance:
        reason = "reacceptance_required" if any_reacceptance else "acceptance_required"

    return {
        "policies_published": True,
        "legal_config_valid": cfg_status.valid,
        "requires_acceptance": requires_acceptance,
        "production_blocked": False,
        "reason": reason,
        "missing_policies": missing_policies,
        "terms": per_policy_info["terms"],
        "privacy": per_policy_info["privacy"],
    }


class LegalAcceptanceValidationError(Exception):
    def __init__(self, status_code: int, code: str, message: str, extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


async def validate_policy_acceptance_submission(
    db: AsyncSession,
    *,
    accept_terms: bool,
    acknowledge_privacy: bool,
    terms_version: Optional[str] = None,
    privacy_version: Optional[str] = None,
    terms_policy_id: Optional[str] = None,
    privacy_policy_id: Optional[str] = None,
    cfg_settings: Settings = settings,
) -> Optional[Tuple[LegalPolicy, LegalPolicy]]:
    """
    Validate submitted Terms & Conditions acceptance and Privacy Policy acknowledgment
    against currently active published policies.
    Returns (active_terms, active_privacy) when published policies exist, or None in
    dev/test when no published policies exist yet.
    """
    active = await get_active_legal_policies(db)
    active_terms = active["terms"]
    active_privacy = active["privacy"]

    if not active_terms or not active_privacy:
        if cfg_settings.is_production:
            raise LegalAcceptanceValidationError(
                503,
                "legal_policies_unavailable",
                "Published Terms & Conditions and Privacy Policy are required before registration or onboarding in production.",
            )
        return None

    if cfg_settings.is_production and not validate_legal_config(cfg_settings).valid:
        raise LegalAcceptanceValidationError(
            503,
            "legal_config_incomplete",
            "Platform legal configuration is incomplete for production activation.",
        )

    if not accept_terms or not acknowledge_privacy:
        raise LegalAcceptanceValidationError(
            400,
            "legal_acceptance_required",
            "You must accept the Terms & Conditions and acknowledge the Privacy Policy to continue.",
            extra={
                "active_terms_version": active_terms.version,
                "active_privacy_version": active_privacy.version,
            },
        )

    sub_terms_ver = (terms_version or "").strip()
    sub_privacy_ver = (privacy_version or "").strip()
    if not sub_terms_ver or not sub_privacy_ver:
        raise LegalAcceptanceValidationError(
            400,
            "legal_policy_version_required",
            "Active policy versions for both Terms & Conditions and Privacy Policy must be confirmed.",
            extra={
                "active_terms_version": active_terms.version,
                "active_privacy_version": active_privacy.version,
                "active_terms_id": active_terms.id,
                "active_privacy_id": active_privacy.id,
            },
        )

    if (
        sub_terms_ver != active_terms.version
        or sub_privacy_ver != active_privacy.version
        or (terms_policy_id and terms_policy_id.strip() != active_terms.id)
        or (privacy_policy_id and privacy_policy_id.strip() != active_privacy.id)
    ):
        raise LegalAcceptanceValidationError(
            409,
            "stale_legal_policy_version",
            "The active Terms & Conditions or Privacy Policy version has changed. Please review and accept the latest versions.",
            extra={
                "active_terms_version": active_terms.version,
                "active_privacy_version": active_privacy.version,
                "active_terms_id": active_terms.id,
                "active_privacy_id": active_privacy.id,
            },
        )

    return active_terms, active_privacy


async def persist_policy_acceptances(
    db: AsyncSession,
    *,
    user_id: str,
    terms_policy: LegalPolicy,
    privacy_policy: LegalPolicy,
    acceptance_source: str,
    commit: bool = False,
) -> List[UserPolicyAcceptance]:
    """
    Idempotently record separate UserPolicyAcceptance rows for Terms and Privacy
    with server-generated acceptance timestamps.
    """
    now = datetime.now(timezone.utc)
    records: List[UserPolicyAcceptance] = []
    for pol in (terms_policy, privacy_policy):
        existing_res = await db.execute(
            select(UserPolicyAcceptance).where(
                UserPolicyAcceptance.user_id == user_id,
                UserPolicyAcceptance.policy_id == pol.id,
            )
        )
        existing = existing_res.scalars().first()
        if existing is not None:
            records.append(existing)
            continue
        acc = UserPolicyAcceptance(
            id=str(uuid.uuid4()),
            user_id=user_id,
            policy_id=pol.id,
            policy_type=pol.policy_type,
            policy_version=pol.version,
            acceptance_source=acceptance_source,
            accepted_at=now,
        )
        if commit:
            try:
                async with db.begin_nested():
                    db.add(acc)
                    await db.flush()
                records.append(acc)
            except IntegrityError:
                res_existing = await db.execute(
                    select(UserPolicyAcceptance).where(
                        UserPolicyAcceptance.user_id == user_id,
                        UserPolicyAcceptance.policy_id == pol.id,
                    )
                )
                row_existing = res_existing.scalars().first()
                if row_existing is not None:
                    records.append(row_existing)
                else:
                    raise
        else:
            db.add(acc)
            records.append(acc)

    if commit:
        await db.commit()
    return records
