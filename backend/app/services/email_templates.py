"""
Reusable, Responsive HTML and Plain-Text Email Templates for Live Workspace.

All dynamic strings are HTML-escaped before rendering, action links are constructed
only from trusted configured application URLs, and every email includes a
meaningful subject and plain-text alternative.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import html
from typing import Dict, List, Optional, Tuple

from backend.app.core.config import settings


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    html_content: str
    text_content: str


_BADGE_STYLES: Dict[str, Tuple[str, str, str]] = {
    "primary": ("#EEECFF", "#6040F0", "#D7D0FF"),
    "success": ("#EAFBF2", "#18794E", "#B8EBD0"),
    "warning": ("#FFF4E5", "#B45309", "#FCD9A8"),
    "danger": ("#FEECEC", "#B91C1C", "#FBC5C5"),
    "neutral": ("#F4F4F8", "#4B4B60", "#E5E5EF"),
}


def build_frontend_url(relative_path: str) -> Optional[str]:
    """
    Build an absolute frontend URL from trusted configured settings.
    Returns None if no trusted frontend base URL is configured.
    """
    base = settings.resolve_frontend_base_url()
    if not base:
        return None
    clean_path = relative_path if relative_path.startswith("/") else f"/{relative_path}"
    return f"{base.rstrip('/')}{clean_path}"


def _esc(value: Optional[str], fallback: str = "") -> str:
    raw = fallback if value is None else str(value)
    return html.escape(raw, quote=True)


def _safe_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned.startswith(("https://", "http://")):
        raise ValueError("Action URL must use http:// or https://")
    return html.escape(cleaned, quote=True)


def _render_layout(
    *,
    preheader: str,
    heading: str,
    greeting_name: Optional[str],
    intro_paragraphs: List[str],
    action_label: Optional[str] = None,
    action_url: Optional[str] = None,
    details: Optional[List[Tuple[str, str]]] = None,
    badge_text: Optional[str] = None,
    badge_tone: str = "primary",
    footer_note: Optional[str] = None,
) -> str:
    badge_bg, badge_fg, badge_border = _BADGE_STYLES.get(badge_tone, _BADGE_STYLES["primary"])
    safe_preheader = _esc(preheader)
    safe_heading = _esc(heading)
    safe_name = _esc(greeting_name.strip()) if greeting_name and greeting_name.strip() else None
    year = datetime.now(timezone.utc).year

    badge_html = ""
    if badge_text and badge_text.strip():
        badge_html = (
            f'<div style="margin-bottom:14px;">'
            f'<span style="display:inline-block;padding:4px 10px;border-radius:999px;'
            f'background-color:{badge_bg};color:{badge_fg};border:1px solid {badge_border};'
            f'font-size:11px;font-weight:700;letter-spacing:0.04em;text-transform:uppercase;">'
            f'{_esc(badge_text.strip())}</span></div>'
        )

    greeting_html = (
        f'<p style="margin:0 0 14px 0;font-size:15px;line-height:1.6;color:#141529;">Hi {safe_name},</p>'
        if safe_name
        else ""
    )

    body_paragraphs_html = "".join(
        f'<p style="margin:0 0 14px 0;font-size:15px;line-height:1.6;color:#44465A;">{_esc(p)}</p>'
        for p in intro_paragraphs
        if p and str(p).strip()
    )

    details_html = ""
    if details:
        rows = []
        for label, val in details:
            if val is None or str(val).strip() == "":
                continue
            rows.append(
                f'<tr>'
                f'<td style="padding:8px 12px;border-bottom:1px solid #ECECF4;font-size:12px;'
                f'font-weight:700;color:#6E7085;text-transform:uppercase;letter-spacing:0.03em;width:34%;">'
                f'{_esc(label)}</td>'
                f'<td style="padding:8px 12px;border-bottom:1px solid #ECECF4;font-size:13px;'
                f'color:#141529;font-weight:600;">{_esc(val)}</td>'
                f'</tr>'
            )
        if rows:
            details_html = (
                '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
                'style="margin:18px 0;border:1px solid #E5E5EF;border-radius:10px;background-color:#FAF9FE;'
                'border-collapse:separate;border-spacing:0;overflow:hidden;">'
                + "".join(rows)
                + "</table>"
            )

    cta_html = ""
    if action_label and action_url:
        safe_url = _safe_http_url(action_url)
        cta_html = (
            '<div style="margin:24px 0 20px 0;">'
            f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" '
            'style="display:inline-block;padding:12px 24px;border-radius:10px;'
            'background-color:#6040F0;color:#FFFFFF;font-size:14px;font-weight:700;'
            'text-decoration:none;letter-spacing:0.01em;">'
            f'{_esc(action_label)}</a></div>'
            '<p style="margin:0 0 8px 0;font-size:12px;line-height:1.5;color:#6E7085;">'
            'If the button does not work, copy and paste this link into your browser:</p>'
            f'<p style="margin:0 0 16px 0;font-size:12px;line-height:1.5;word-break:break-all;color:#6040F0;">'
            f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer" style="color:#6040F0;text-decoration:underline;">'
            f'{safe_url}</a></p>'
        )

    footer_note_html = (
        f'<p style="margin:16px 0 0 0;padding-top:14px;border-top:1px solid #ECECF4;'
        f'font-size:12px;line-height:1.55;color:#7A7C91;">{_esc(footer_note)}</p>'
        if footer_note
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_heading}</title>
</head>
<body style="margin:0;padding:0;background-color:#F6F5FD;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#141529;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;">{safe_preheader}</div>
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#F6F5FD;padding:28px 14px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;background-color:#FFFFFF;border:1px solid #E5E5EF;border-radius:16px;overflow:hidden;box-shadow:0 8px 24px rgba(20,21,41,0.06);">
          <tr>
            <td style="padding:22px 28px;background:linear-gradient(135deg,#6040F0 0%,#4F32D6 100%);color:#FFFFFF;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                <tr>
                  <td style="font-size:18px;font-weight:800;letter-spacing:-0.01em;color:#FFFFFF;">
                    Live Workspace
                  </td>
                  <td align="right" style="font-size:11px;font-weight:600;color:#E5E0FF;text-transform:uppercase;letter-spacing:0.06em;">
                    Operations Platform
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:28px;">
              {badge_html}
              <h1 style="margin:0 0 16px 0;font-size:22px;line-height:1.25;font-weight:700;color:#141529;">{safe_heading}</h1>
              {greeting_html}
              {body_paragraphs_html}
              {details_html}
              {cta_html}
              {footer_note_html}
            </td>
          </tr>
          <tr>
            <td style="padding:16px 28px;background-color:#FAF9FE;border-top:1px solid #ECECF4;font-size:11px;line-height:1.5;color:#8A8CA0;text-align:center;">
              &copy; {year} Live Workspace. Transactional workspace notification.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def _render_text(
    *,
    heading: str,
    greeting_name: Optional[str],
    paragraphs: List[str],
    action_label: Optional[str] = None,
    action_url: Optional[str] = None,
    details: Optional[List[Tuple[str, str]]] = None,
    footer_note: Optional[str] = None,
) -> str:
    lines: List[str] = [f"Live Workspace — {heading}", ""]
    if greeting_name and greeting_name.strip():
        lines.append(f"Hi {greeting_name.strip()},")
        lines.append("")
    for p in paragraphs:
        if p and str(p).strip():
            lines.append(str(p).strip())
            lines.append("")
    if details:
        for label, val in details:
            if val is not None and str(val).strip() != "":
                lines.append(f"{label}: {val}")
        lines.append("")
    if action_label and action_url:
        lines.append(f"{action_label}: {action_url}")
        lines.append("")
    if footer_note:
        lines.append(footer_note)
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def render_verification_email(
    *,
    recipient_name: Optional[str],
    verify_url: str,
    expires_hours: int = 24,
) -> RenderedEmail:
    subject = "Verify your email address — Live Workspace"
    heading = "Verify your email address"
    intro = [
        "Confirm your email address to activate protected workspace capabilities, including organization onboarding.",
        f"This single-use verification link expires in {expires_hours} hours.",
    ]
    footer = "If you did not create a Live Workspace account, you can safely ignore this email."
    return RenderedEmail(
        subject=subject,
        html_content=_render_layout(
            preheader="Verify your email address to complete Live Workspace onboarding.",
            heading=heading,
            greeting_name=recipient_name,
            intro_paragraphs=intro,
            action_label="Verify Email Address",
            action_url=verify_url,
            badge_text="Email Verification",
            badge_tone="primary",
            footer_note=footer,
        ),
        text_content=_render_text(
            heading=heading,
            greeting_name=recipient_name,
            paragraphs=intro,
            action_label="Verify Email Address",
            action_url=verify_url,
            footer_note=footer,
        ),
    )


def render_password_reset_email(
    *,
    recipient_name: Optional[str],
    reset_url: str,
    expires_minutes: int = 60,
) -> RenderedEmail:
    subject = "Reset your Live Workspace password"
    heading = "Reset your password"
    intro = [
        "We received a request to reset the password for your Live Workspace account.",
        f"Use the button below to choose a new password. This single-use link expires in {expires_minutes} minutes and revokes active sessions after completion.",
    ]
    footer = "If you did not request a password reset, you can safely ignore this message—your password will remain unchanged."
    return RenderedEmail(
        subject=subject,
        html_content=_render_layout(
            preheader="Reset your Live Workspace password (single-use link).",
            heading=heading,
            greeting_name=recipient_name,
            intro_paragraphs=intro,
            action_label="Reset Password",
            action_url=reset_url,
            badge_text="Security Notice",
            badge_tone="warning",
            footer_note=footer,
        ),
        text_content=_render_text(
            heading=heading,
            greeting_name=recipient_name,
            paragraphs=intro,
            action_label="Reset Password",
            action_url=reset_url,
            footer_note=footer,
        ),
    )


def render_invitation_email(
    *,
    organization_name: str,
    inviter_name: str,
    role_label: str,
    invite_url: str,
    expires_days: int = 7,
    project_name: Optional[str] = None,
    note: Optional[str] = None,
) -> RenderedEmail:
    subject = f"You're invited to join {organization_name} on Live Workspace"
    heading = f"Join {organization_name}"
    intro = [
        f"{inviter_name} invited you to join {organization_name} on Live Workspace.",
        f"This single-use invitation expires in {expires_days} days and can only be accepted by the invited email address.",
    ]
    details: List[Tuple[str, str]] = [
        ("Organization", organization_name),
        ("Assigned Role", role_label),
    ]
    if project_name:
        details.append(("Initial Project", project_name))
    if note:
        details.append(("Message", note))
    footer = "Sign in or create an account with this invited email address to accept your membership."
    return RenderedEmail(
        subject=subject,
        html_content=_render_layout(
            preheader=f"{inviter_name} invited you to {organization_name} on Live Workspace.",
            heading=heading,
            greeting_name=None,
            intro_paragraphs=intro,
            action_label="Accept Invitation",
            action_url=invite_url,
            details=details,
            badge_text="Workspace Invitation",
            badge_tone="primary",
            footer_note=footer,
        ),
        text_content=_render_text(
            heading=heading,
            greeting_name=None,
            paragraphs=intro,
            action_label="Accept Invitation",
            action_url=invite_url,
            details=details,
            footer_note=footer,
        ),
    )


def render_assignment_email(
    *,
    recipient_name: Optional[str],
    entity_type: str,  # "ticket" or "task"
    item_number: str,
    title: str,
    project_name: str,
    actor_name: str,
    action_label: str,
    action_url: str,
    event_heading: str,
    summary_text: str,
    priority_or_severity: Optional[str] = None,
    ack_required: bool = False,
    due_label: Optional[str] = None,
) -> RenderedEmail:
    entity_label = "Ticket" if entity_type == "ticket" else "Task"
    subject = f"[{item_number}] {event_heading}: {title}"
    intro = [summary_text]
    if ack_required:
        intro.append("Mandatory acknowledgment is required before mutating this ticket.")
    details: List[Tuple[str, str]] = [
        (entity_label, f"{item_number} — {title}"),
        ("Project", project_name),
        ("Assigned By", actor_name),
    ]
    if priority_or_severity:
        details.append(("Severity" if entity_type == "ticket" else "Priority", priority_or_severity.upper()))
    if due_label:
        details.append(("Target / Due", due_label))

    return RenderedEmail(
        subject=subject[:200],
        html_content=_render_layout(
            preheader=summary_text,
            heading=event_heading,
            greeting_name=recipient_name,
            intro_paragraphs=intro,
            action_label=action_label,
            action_url=action_url,
            details=details,
            badge_text="Action Required" if ack_required else f"{entity_label} Assignment",
            badge_tone="warning" if ack_required else "primary",
            footer_note="You received this email because assignment notifications are enabled for your workspace.",
        ),
        text_content=_render_text(
            heading=event_heading,
            greeting_name=recipient_name,
            paragraphs=intro,
            action_label=action_label,
            action_url=action_url,
            details=details,
            footer_note="You received this email because assignment notifications are enabled for your workspace.",
        ),
    )


def render_sla_alert_email(
    *,
    recipient_name: Optional[str],
    ticket_number: str,
    ticket_title: str,
    project_name: str,
    milestone_label: str,
    alert_level: str,  # "warning", "urgent", "breach"
    summary_text: str,
    action_url: str,
    severity: Optional[str] = None,
) -> RenderedEmail:
    lvl = (alert_level or "warning").lower()
    if lvl == "breach":
        level_label = "SLA Breached"
        badge_tone = "danger"
    elif lvl == "urgent":
        level_label = "Urgent SLA Escalation"
        badge_tone = "warning"
    else:
        level_label = "SLA Warning"
        badge_tone = "warning"

    subject = f"[{level_label}] {ticket_number}: {ticket_title}"
    heading = f"{milestone_label} {level_label}: {ticket_number}"
    details: List[Tuple[str, str]] = [
        ("Ticket", f"{ticket_number} — {ticket_title}"),
        ("Project", project_name),
        ("Milestone", milestone_label),
    ]
    if severity:
        details.append(("Severity", severity.upper()))

    return RenderedEmail(
        subject=subject[:200],
        html_content=_render_layout(
            preheader=summary_text,
            heading=heading,
            greeting_name=recipient_name,
            intro_paragraphs=[summary_text],
            action_label="Inspect Ticket",
            action_url=action_url,
            details=details,
            badge_text=level_label,
            badge_tone=badge_tone,
            footer_note="Automated SLA governance alert from Live Workspace.",
        ),
        text_content=_render_text(
            heading=heading,
            greeting_name=recipient_name,
            paragraphs=[summary_text],
            action_label="Inspect Ticket",
            action_url=action_url,
            details=details,
            footer_note="Automated SLA governance alert from Live Workspace.",
        ),
    )


def render_notification_email(
    *,
    recipient_name: Optional[str],
    subject: str,
    heading: str,
    summary_text: str,
    action_url: str,
    action_label: str = "Open in Live Workspace",
    details: Optional[List[Tuple[str, str]]] = None,
    badge_text: Optional[str] = None,
    badge_tone: str = "primary",
) -> RenderedEmail:
    return RenderedEmail(
        subject=subject[:200],
        html_content=_render_layout(
            preheader=summary_text,
            heading=heading,
            greeting_name=recipient_name,
            intro_paragraphs=[summary_text],
            action_label=action_label,
            action_url=action_url,
            details=details,
            badge_text=badge_text,
            badge_tone=badge_tone,
            footer_note="Manage notification preferences in Workspace Settings.",
        ),
        text_content=_render_text(
            heading=heading,
            greeting_name=recipient_name,
            paragraphs=[summary_text],
            action_label=action_label,
            action_url=action_url,
            details=details,
            footer_note="Manage notification preferences in Workspace Settings.",
        ),
    )


def _sanitize_subject_part(value: Optional[str], max_len: int = 140) -> str:
    cleaned = " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())
    return cleaned[:max_len]


def render_support_request_recipient_email(
    *,
    reference_code: str,
    support_type: str,
    requester_name: Optional[str],
    requester_email: str,
    organization_name: str,
    category: str,
    subject: str,
    message: str,
    submitted_at: datetime,
) -> RenderedEmail:
    type_label = "Organization Support" if support_type == "organization" else "Technical Support"
    cat_label = category.replace("_", " ").title()
    ts_str = submitted_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    clean_subject = _sanitize_subject_part(subject, 120)
    requester_display = f"{requester_name.strip()} ({requester_email})" if requester_name and requester_name.strip() else requester_email
    support_url = build_frontend_url("/workspace/dashboard")

    details: List[Tuple[str, str]] = [
        ("Reference", reference_code),
        ("Support Type", type_label),
        ("Organization", organization_name),
        ("Requester", requester_display),
        ("Category", cat_label),
        ("Subject", subject),
        ("Submitted At", ts_str),
        ("Message", message),
    ]
    intro = f"A new {type_label} request ({reference_code}) was submitted by {requester_display} from {organization_name}."

    return RenderedEmail(
        subject=f"[{type_label}] [{reference_code}] {clean_subject}"[:200],
        html_content=_render_layout(
            preheader=intro,
            heading=f"{type_label} Request",
            greeting_name="Support Team",
            intro_paragraphs=[intro],
            action_label="Open Live Workspace" if support_url else None,
            action_url=support_url,
            details=details,
            badge_text=type_label,
            badge_tone="primary" if support_type == "technical" else "neutral",
            footer_note="Routed via Live Workspace Help & Support.",
        ),
        text_content=_render_text(
            heading=f"{type_label} Request",
            greeting_name="Support Team",
            paragraphs=[intro],
            action_label="Open Live Workspace" if support_url else None,
            action_url=support_url,
            details=details,
            footer_note="Routed via Live Workspace Help & Support.",
        ),
    )


def render_support_request_confirmation_email(
    *,
    reference_code: str,
    support_type: str,
    requester_name: Optional[str],
    organization_name: str,
    category: str,
    subject: str,
    submitted_at: datetime,
) -> RenderedEmail:
    type_label = "Organization Support" if support_type == "organization" else "Technical Support"
    cat_label = category.replace("_", " ").title()
    ts_str = submitted_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    clean_subject = _sanitize_subject_part(subject, 120)
    support_url = build_frontend_url("/workspace/dashboard")

    intro_lines = [
        f"Your {type_label} request for {organization_name} has been recorded with reference {reference_code}.",
        "This email confirms your submission was logged in Live Workspace.",
    ]
    details: List[Tuple[str, str]] = [
        ("Reference", reference_code),
        ("Support Type", type_label),
        ("Organization", organization_name),
        ("Category", cat_label),
        ("Subject", subject),
        ("Submitted At", ts_str),
    ]

    return RenderedEmail(
        subject=f"[Live Workspace] Support Request Recorded ({reference_code}): {clean_subject}"[:200],
        html_content=_render_layout(
            preheader=intro_lines[0],
            heading="Support Request Recorded",
            greeting_name=requester_name,
            intro_paragraphs=intro_lines,
            action_label="Return to Live Workspace" if support_url else None,
            action_url=support_url,
            details=details,
            badge_text=reference_code,
            badge_tone="primary",
            footer_note="Please keep this reference number for follow-up.",
        ),
        text_content=_render_text(
            heading="Support Request Recorded",
            greeting_name=requester_name,
            paragraphs=intro_lines,
            action_label="Return to Live Workspace" if support_url else None,
            action_url=support_url,
            details=details,
            footer_note="Please keep this reference number for follow-up.",
        ),
    )
