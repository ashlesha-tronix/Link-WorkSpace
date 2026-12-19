import os
import re
import time
import uuid
import json
import logging
from pathlib import Path
from typing import List, Optional, Dict, Any, Set, Tuple
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, Form, HTTPException, Query, UploadFile, File, status
from fastapi.responses import FileResponse
from sqlalchemy import select, desc, or_, and_, exists
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession
from backend.app.core.config import settings
from backend.app.core.websockets import ws_manager
from backend.app.routes.files import _safe_header_filename
from backend.app.services.membership_auth import (
    get_authorized_org_ids_sync,
    load_user_memberships,
    normalize_org_role,
)
from backend.app.services.notification_emails import (
    dispatch_generic_notification_emails,
    resolve_authorized_email_recipients,
)
from backend.app.services.project_auth import (
    accessible_project_filter as central_accessible_project_filter,
    broadcast_project_ws,
    CONTRIBUTOR_PROJECT_ROLES,
    ensure_project_write_access,
    get_restricted_project_authorized_user_ids,
    has_project_role_or_org_role,
    is_project_accessible as central_is_project_accessible,
    is_restricted_project,
)
from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user
from backend.app.models import (
    Discussion,
    DiscussionComment,
    Project,
    ProjectMember,
    ProjectActivity,
    TicketAttachment,
    AuditLog,
    User,
    Membership,
    Notification,
)
from backend.app.schemas import (
    DiscussionCreate,
    DiscussionUpdate,
    DiscussionRead,
    DiscussionCommentCreate,
    DiscussionCommentUpdate,
    DiscussionCommentRead,
    DiscussionSummaryRead,
    PinnedNoticeRead,
    TopicCountRead,
    ReactionRequest,
    ReactionDetail,
    ReactionUserSummary,
    TicketAttachmentRead,
)
from backend.app.routes.tickets import (
    validate_file_content,
    check_upload_rate_limit,
    delete_attachment_binary,
    fetch_attachment_binary_response,
    is_org_owner,
    resolve_attachment_storage,
)
from backend.app.services.storage_service import (
    StorageError,
    build_discussion_attachment_key,
    raise_post_commit_cleanup_failure,
    read_upload_bytes,
    sanitize_filename,
    storage_service,
    validate_storage_configuration,
)
from backend.app.routes.notifications import broadcast_notification_events

logger = logging.getLogger(__name__)
router = APIRouter()

VALID_CATEGORIES = {"general", "announcement", "question", "rfc"}
TAG_REGEX = re.compile(r"(?<![A-Za-z0-9_])#([A-Za-z][A-Za-z0-9_-]{1,39})")
MENTION_REGEX = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9._-]{2,60})")


def _normalize_category(raw: Optional[str]) -> str:
    clean = (raw or "general").strip().lower()
    if clean == "discussion":
        clean = "general"
    if clean not in VALID_CATEGORIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "invalid_category", "message": f"Invalid discussion category '{raw}'."},
        )
    return clean


def _extract_tags(title: Optional[str], content: Optional[str]) -> List[str]:
    seen: Set[str] = set()
    tags: List[str] = []
    for text in (title or "", content or ""):
        for match in TAG_REGEX.finditer(text):
            tag = match.group(1).lower()
            if tag not in seen:
                seen.add(tag)
                tags.append(tag)
    return tags


def _active_org_ids(current_user: User) -> Set[str]:
    return get_authorized_org_ids_sync(current_user)


def _is_org_privileged(current_user: User) -> bool:
    return (current_user.role or "").strip().lower() in ("owner", "admin")


def _is_authorized_org(project: Optional[Project], current_user: User) -> bool:
    if not project:
        return False
    if current_user.organization_id:
        return project.organization_id == current_user.organization_id
    return project.organization_id in _active_org_ids(current_user)


async def _can_access_project(project: Optional[Project], current_user: User, db: AsyncSession) -> bool:
    return await central_is_project_accessible(db, project, current_user)


def _accessible_project_filter(current_user: User):
    return central_accessible_project_filter(current_user)


async def _get_authorized_discussion(
    discussion_id: str,
    current_user: User,
    db: AsyncSession,
    *,
    with_details: bool = False,
) -> Discussion:
    """Verifies discussion existence, organization isolation, and project visibility access."""
    options = [
        selectinload(Discussion.project),
        selectinload(Discussion.author),
    ]
    if with_details:
        options.extend([
            selectinload(Discussion.attachments).selectinload(TicketAttachment.uploader),
            selectinload(Discussion.comments).selectinload(DiscussionComment.author),
            selectinload(Discussion.comments).selectinload(DiscussionComment.attachments).selectinload(TicketAttachment.uploader),
        ])

    res = await db.execute(
        select(Discussion).options(*options).where(Discussion.id == discussion_id)
    )
    disc = res.scalars().first()
    if not disc or not disc.project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Discussion not found"},
        )

    if not await _can_access_project(disc.project, current_user, db):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "not_found", "message": "Discussion not found"},
        )

    return disc


def _parse_reactions_raw(reactions_str: Optional[str]) -> Dict[str, Any]:
    if not reactions_str:
        return {}
    try:
        parsed = json.loads(reactions_str)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _collect_reactor_ids(discussions: List[Discussion]) -> Set[str]:
    user_ids: Set[str] = set()
    for d in discussions:
        raw = _parse_reactions_raw(d.reactions)
        for val in raw.values():
            if isinstance(val, list):
                for uid in val:
                    if isinstance(uid, str) and uid:
                        user_ids.add(uid)
    return user_ids


async def _load_org_user_map(user_ids: Set[str], org_id: Optional[str], db: AsyncSession) -> Dict[str, User]:
    if not user_ids or not org_id:
        return {}
    res = await db.execute(
        select(User).where(
            User.id.in_(user_ids),
            or_(
                User.organization_id == org_id,
                exists(
                    select(Membership.id).where(
                        Membership.user_id == User.id,
                        Membership.organization_id == org_id,
                        Membership.status == "active",
                    )
                ),
            ),
        )
    )
    return {u.id: u for u in res.scalars().all()}


def _build_reaction_summary(
    reactions_str: Optional[str],
    current_user_id: str,
    user_map: Dict[str, User],
) -> Dict[str, ReactionDetail]:
    raw = _parse_reactions_raw(reactions_str)
    summary: Dict[str, ReactionDetail] = {}
    for emoji, val in raw.items():
        if isinstance(val, list):
            dedup_ids = list(dict.fromkeys(str(uid) for uid in val if isinstance(uid, str) and uid))
            if not dedup_ids:
                continue
            users_list = []
            for uid in dedup_ids:
                u = user_map.get(uid)
                if u:
                    users_list.append(
                        ReactionUserSummary(
                            id=u.id,
                            full_name=u.display_name or u.full_name,
                            avatar_url=u.avatar_url,
                        )
                    )
            summary[emoji] = ReactionDetail(
                count=len(dedup_ids),
                user_reacted=current_user_id in dedup_ids,
                users=users_list,
            )
        elif isinstance(val, (int, float)) and int(val) > 0:
            summary[emoji] = ReactionDetail(
                count=int(val),
                user_reacted=False,
                users=[],
            )
    return summary


async def _serialize_discussions(
    discussions: List[Discussion],
    current_user: User,
    db: AsyncSession,
) -> List[DiscussionRead]:
    if not discussions:
        return []
    reactor_ids = _collect_reactor_ids(discussions)
    org_id = current_user.organization_id or (discussions[0].project.organization_id if discussions[0].project else None)
    user_map = await _load_org_user_map(reactor_ids, org_id, db)

    result: List[DiscussionRead] = []
    for disc in discussions:
        item = DiscussionRead.model_validate(disc)
        item.project_name = disc.project.name if disc.project else None
        item.project_visibility = (disc.project.visibility or "organization") if disc.project else "organization"
        item.tags = _extract_tags(disc.title, disc.content)
        item.comments_count = len(disc.comments or [])
        item.reaction_summary = _build_reaction_summary(disc.reactions, current_user.id, user_map)
        result.append(item)
    return result


def _user_allows_discussion_notif(user: User, notif_type: str) -> bool:
    raw = getattr(user, "notification_preferences", None)
    if not raw:
        return True
    try:
        prefs = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return True
    if not isinstance(prefs, dict):
        return True
    if prefs.get("in_app") is False or prefs.get("discussions") is False:
        return False
    if notif_type in prefs and prefs.get(notif_type) is False:
        return False
    muted = prefs.get("muted_types")
    if isinstance(muted, list) and notif_type in muted:
        return False
    return True


async def _get_authorized_org_users(project: Project, db: AsyncSession) -> List[User]:
    org_id = project.organization_id
    res = await db.execute(
        select(User).where(
            User.is_active.is_(True),
            or_(
                exists(
                    select(Membership.id).where(
                        Membership.user_id == User.id,
                        Membership.organization_id == org_id,
                        Membership.status == "active",
                    )
                ),
                and_(
                    User.organization_id == org_id,
                    ~exists(
                        select(Membership.id).where(
                            Membership.user_id == User.id,
                            Membership.organization_id == org_id,
                        )
                    ),
                ),
            ),
        )
    )
    org_users = list(res.scalars().all())
    if not is_restricted_project(project):
        return org_users

    authorized_ids = await get_restricted_project_authorized_user_ids(db, project)
    return [u for u in org_users if u.id in authorized_ids]


def _find_mentioned_users(text: str, candidates: List[User]) -> List[User]:
    handles = {m.group(1).lower() for m in MENTION_REGEX.finditer(text or "")}
    if not handles:
        return []
    matched: List[User] = []
    for u in candidates:
        email_prefix = (u.email or "").split("@")[0].lower()
        name_tokens = [p.lower() for p in (u.full_name or "").split() if p]
        joined_name = (u.full_name or "").lower().replace(" ", "")
        display_joined = (u.display_name or "").lower().replace(" ", "")
        if (
            email_prefix in handles
            or joined_name in handles
            or (display_joined and display_joined in handles)
            or any(tok in handles for tok in name_tokens)
        ):
            matched.append(u)
    return matched


async def _create_dedup_discussion_notifications(
    db: AsyncSession,
    *,
    organization_id: str,
    recipients: List[User],
    notif_type: str,
    title: str,
    body: str,
    actor_id: str,
    discussion_id: str,
    allow_reopen_existing: bool = False,
) -> List[Tuple[str, dict]]:
    """Create or safely update discussion notifications without violating unique index."""
    eligible = [
        u for u in recipients
        if u.id != actor_id and _user_allows_discussion_notif(u, notif_type)
    ]
    if not eligible:
        return []

    recipient_ids = list(dict.fromkeys(u.id for u in eligible))
    existing_res = await db.execute(
        select(Notification).where(
            Notification.user_id.in_(recipient_ids),
            Notification.type == notif_type,
            Notification.target_id == discussion_id,
        )
    )
    existing_by_uid = {n.user_id: n for n in existing_res.scalars().all()}

    now = datetime.now(timezone.utc)
    target_route = f"/workspace/discussions/{discussion_id}"
    ws_events: List[Tuple[str, dict]] = []

    for uid in recipient_ids:
        existing = existing_by_uid.get(uid)
        if existing:
            if allow_reopen_existing:
                existing.title = title
                existing.body = body
                existing.actor_id = actor_id
                existing.is_read = False
                existing.created_at = now
                existing.target_route = target_route
                ws_events.append((
                    uid,
                    {
                        "event": "new_notification",
                        "notification": {
                            "id": existing.id,
                            "type": notif_type,
                            "title": title,
                            "body": body,
                            "is_read": False,
                            "created_at": now.isoformat(),
                            "target_id": discussion_id,
                            "target_type": "discussion",
                            "target_route": target_route,
                        },
                    },
                ))
            continue

        notif_id = str(uuid.uuid4())
        notif = Notification(
            id=notif_id,
            user_id=uid,
            organization_id=organization_id,
            type=notif_type,
            title=title,
            body=body,
            actor_id=actor_id,
            target_id=discussion_id,
            target_type="discussion",
            target_route=target_route,
            created_at=now,
        )
        db.add(notif)
        ws_events.append((
            uid,
            {
                "event": "new_notification",
                "notification": {
                    "id": notif_id,
                    "type": notif_type,
                    "title": title,
                    "body": body,
                    "is_read": False,
                    "created_at": now.isoformat(),
                    "target_id": discussion_id,
                    "target_type": "discussion",
                    "target_route": target_route,
                },
            },
        ))

    return ws_events


@router.get("/summary", response_model=DiscussionSummaryRead)
async def get_discussions_summary(
    project_id: Optional[str] = Query(None, description="Filter by project ID"),
    search: Optional[str] = Query(None, description="Search in title or content"),
    topic: Optional[str] = Query(None, description="Filter by #hashtag topic"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Return authoritative category counts, pinned notices, and dynamic hashtag topics scoped to caller's org and project access."""
    base_filters = _accessible_project_filter(current_user)
    if project_id and project_id.lower() != "all":
        base_filters.append(Discussion.project_id == project_id)

    res = await db.execute(
        select(Discussion)
        .options(selectinload(Discussion.project), selectinload(Discussion.author))
        .join(Discussion.project)
        .where(*base_filters)
        .order_by(desc(Discussion.updated_at), desc(Discussion.created_at))
    )
    all_accessible = res.scalars().all()

    # Pinned notices across accessible org/project discussions
    pinned_notices: List[PinnedNoticeRead] = []
    for d in all_accessible:
        if d.is_pinned:
            pinned_notices.append(
                PinnedNoticeRead(
                    id=d.id,
                    title=d.title,
                    category=(d.category or "general").lower(),
                    project_id=d.project_id,
                    project_name=d.project.name if d.project else None,
                    project_visibility=(d.project.visibility or "organization") if d.project else "organization",
                    author_name=(d.author.display_name or d.author.full_name) if d.author else None,
                    created_at=d.created_at,
                    updated_at=d.updated_at,
                )
            )

    # Dynamic topics and past-7-days trending topics from persisted #hashtags
    seven_days_ago = datetime.now(timezone.utc) - timedelta(days=7)
    all_tag_counts: Dict[str, int] = {}
    trending_counts: Dict[str, int] = {}
    trending_latest: Dict[str, datetime] = {}

    for d in all_accessible:
        tags = _extract_tags(d.title, d.content)
        if not tags:
            continue
        ref_dt = d.updated_at or d.created_at
        if ref_dt and ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        is_recent = bool(ref_dt and ref_dt >= seven_days_ago)

        for tag in tags:
            all_tag_counts[tag] = all_tag_counts.get(tag, 0) + 1
            if is_recent:
                trending_counts[tag] = trending_counts.get(tag, 0) + 1
                if tag not in trending_latest or (ref_dt and ref_dt > trending_latest[tag]):
                    trending_latest[tag] = ref_dt

    topics = [
        TopicCountRead(tag=t, count=c)
        for t, c in sorted(all_tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    trending_topics = [
        TopicCountRead(tag=t, count=c)
        for t, c in sorted(
            trending_counts.items(),
            key=lambda kv: (-kv[1], -(trending_latest[kv[0]].timestamp() if trending_latest.get(kv[0]) else 0), kv[0]),
        )[:5]
    ]

    # Category counts across all matching accessible discussions (respecting search & topic, independent of active category tab)
    clean_search = (search or "").strip().lower()
    clean_topic = (topic or "").strip().lstrip("#").lower()

    counts = {
        "all": 0,
        "announcement": 0,
        "question": 0,
        "rfc": 0,
        "general": 0,
    }
    for d in all_accessible:
        if clean_search:
            haystack = f"{d.title or ''}\n{d.content or ''}".lower()
            if clean_search not in haystack:
                continue
        if clean_topic and clean_topic != "all":
            if clean_topic not in _extract_tags(d.title, d.content):
                continue
        counts["all"] += 1
        cat = (d.category or "general").lower()
        if cat in counts:
            counts[cat] += 1

    return DiscussionSummaryRead(
        total=counts["all"],
        counts=counts,
        pinned_notices=pinned_notices,
        topics=topics,
        trending_topics=trending_topics,
    )


@router.get("", response_model=List[DiscussionRead])
@router.get("/", response_model=List[DiscussionRead], include_in_schema=False)
async def list_discussions(
    project_id: Optional[str] = Query(None, description="Filter by project ID"),
    category: Optional[str] = Query(None, description="Filter by category (announcement, rfc, question, general)"),
    topic: Optional[str] = Query(None, description="Filter by #hashtag topic"),
    search: Optional[str] = Query(None, description="Search in title or content"),
    pinned_only: Optional[bool] = Query(None, description="Return only pinned discussions"),
    limit: Optional[int] = Query(None, ge=1, le=200),
    offset: Optional[int] = Query(0, ge=0),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """List discussions with authors, comments, reactions, and attachments scoped to tenant & project access."""
    filters = _accessible_project_filter(current_user)
    if project_id and project_id.lower() != "all":
        filters.append(Discussion.project_id == project_id)
    if category and category.lower() != "all":
        filters.append(Discussion.category == category.lower())
    if pinned_only is True:
        filters.append(Discussion.is_pinned.is_(True))
    if search:
        s = f"%{search.strip()}%"
        filters.append(Discussion.title.ilike(s) | Discussion.content.ilike(s))

    clean_topic = (topic or "").strip().lstrip("#").lower()
    if clean_topic and clean_topic != "all":
        tag_pat = f"%#{clean_topic}%"
        filters.append(Discussion.title.ilike(tag_pat) | Discussion.content.ilike(tag_pat))

    query = (
        select(Discussion)
        .options(
            selectinload(Discussion.author),
            selectinload(Discussion.project),
            selectinload(Discussion.attachments).selectinload(TicketAttachment.uploader),
            selectinload(Discussion.comments).selectinload(DiscussionComment.author),
            selectinload(Discussion.comments).selectinload(DiscussionComment.attachments).selectinload(TicketAttachment.uploader),
        )
        .join(Discussion.project)
        .where(*filters)
        .order_by(desc(Discussion.is_pinned), desc(Discussion.created_at))
    )

    if not clean_topic or clean_topic == "all":
        if offset:
            query = query.offset(offset)
        if limit is not None:
            query = query.limit(limit)
        res = await db.execute(query)
        discussions = res.scalars().all()
    else:
        res = await db.execute(query)
        discussions = [d for d in res.scalars().all() if clean_topic in _extract_tags(d.title, d.content)]
        if offset:
            discussions = discussions[offset:]
        if limit is not None:
            discussions = discussions[:limit]

    return await _serialize_discussions(discussions, current_user, db)


@router.get("/{discussion_id}", response_model=DiscussionRead)
async def get_discussion(
    discussion_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve a single discussion thread with comments, authors, reaction details, and attachments."""
    disc = await _get_authorized_discussion(discussion_id, current_user, db, with_details=True)
    serialized = await _serialize_discussions([disc], current_user, db)
    return serialized[0]


@router.post("", response_model=DiscussionRead, status_code=status.HTTP_201_CREATED)
@router.post("/", response_model=DiscussionRead, status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def create_discussion(
    disc_in: DiscussionCreate,
    project_id: Optional[str] = Query(None, description="Project ID"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new discussion topic or announcement in an accessible project within tenant."""
    title_clean = (disc_in.title or "").strip()
    content_clean = (disc_in.content or "").strip()
    if not title_clean:
        raise HTTPException(status_code=400, detail="Discussion title is required")
    if not content_clean:
        raise HTTPException(status_code=400, detail="Discussion content is required")

    target_project: Optional[Project] = None
    if not project_id:
        p_res = await db.execute(
            select(Project)
            .where(*_accessible_project_filter(current_user))
            .order_by(Project.created_at)
        )
        target_project = p_res.scalars().first()
        if not target_project:
            raise HTTPException(status_code=400, detail="No accessible workspace project available in your organization")
    else:
        p_res = await db.execute(
            select(Project).where(
                Project.id == project_id,
                Project.organization_id == current_user.organization_id,
            )
        )
        target_project = p_res.scalars().first()
        if not target_project or not await _can_access_project(target_project, current_user, db):
            raise HTTPException(status_code=404, detail="Project not found or not accessible in your organization")

    await ensure_project_write_access(db, target_project, current_user, action_label="create discussions")

    category_clean = _normalize_category(disc_in.category)
    now = datetime.now(timezone.utc)
    new_disc = Discussion(
        project_id=target_project.id,
        author_id=current_user.id,
        title=title_clean,
        content=content_clean,
        category=category_clean,
        is_pinned=bool(disc_in.is_pinned),
        reactions=disc_in.reactions or "{}",
        created_at=now,
        updated_at=now,
    )
    db.add(new_disc)
    await db.flush()

    if disc_in.attachment_ids:
        unique_att_ids = list(dict.fromkeys(disc_in.attachment_ids))
        if len(unique_att_ids) > 5:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "too_many_attachments", "message": "A discussion can have at most 5 attachments."},
            )
        att_res = await db.execute(
            select(TicketAttachment).where(
                TicketAttachment.id.in_(unique_att_ids),
                TicketAttachment.uploader_id == current_user.id,
                TicketAttachment.discussion_id.is_(None),
                TicketAttachment.discussion_comment_id.is_(None),
                TicketAttachment.ticket_id.is_(None),
                TicketAttachment.attachment_scope == "pending_discussion",
            )
        )
        matched_atts = att_res.scalars().all()
        if len(matched_atts) != len(unique_att_ids):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "invalid_attachments", "message": "One or more attachments are invalid, unauthorized, or already linked."},
            )
        for fa in matched_atts:
            fa.discussion_id = new_disc.id
            fa.attachment_scope = "discussion_post"
            fa.file_url = f"/api/v1/discussions/{new_disc.id}/attachments/{fa.id}/download"

    activity = ProjectActivity(
        project_id=target_project.id,
        actor_id=current_user.id,
        action="discussion_created",
        category="discussions",
        target_type="discussion",
        target_id=new_disc.id,
        target_title=new_disc.title,
        details=f"Category: {new_disc.category}",
        created_at=now,
    )
    db.add(activity)

    # Notifications for authorized recipients
    ws_notif_events: List[Tuple[str, dict]] = []
    org_id = target_project.organization_id
    authorized_users = await _get_authorized_org_users(target_project, db)
    mentioned_users = _find_mentioned_users(f"{title_clean}\n{content_clean}", authorized_users)
    mentioned_ids = {u.id for u in mentioned_users if u.id != current_user.id}

    mention_email_recs = []
    if mentioned_users:
        ws_notif_events.extend(
            await _create_dedup_discussion_notifications(
                db,
                organization_id=org_id,
                recipients=mentioned_users,
                notif_type="discussion_mention",
                title=f"Mentioned in: {title_clean}",
                body=f"{current_user.display_name or current_user.full_name} mentioned you in a discussion.",
                actor_id=current_user.id,
                discussion_id=new_disc.id,
            )
        )
        mention_email_recs = await resolve_authorized_email_recipients(
            db,
            organization_id=org_id,
            recipient_ids=[u.id for u in mentioned_users],
            event_key="mention_discussion",
            notif_type="discussion_mention",
            project=target_project,
            exclude_user_id=current_user.id,
        )

    if disc_in.send_notification is not False:
        notif_type = "announcement_posted" if category_clean == "announcement" else "discussion_posted"
        notif_title = (
            f"Announcement: {title_clean}"
            if category_clean == "announcement"
            else f"New discussion: {title_clean}"
        )
        non_mentioned_recipients = [u for u in authorized_users if u.id not in mentioned_ids]
        ws_notif_events.extend(
            await _create_dedup_discussion_notifications(
                db,
                organization_id=org_id,
                recipients=non_mentioned_recipients,
                notif_type=notif_type,
                title=notif_title,
                body=content_clean[:180],
                actor_id=current_user.id,
                discussion_id=new_disc.id,
            )
        )

    await db.commit()

    await broadcast_project_ws(
        db,
        target_project,
        org_id,
        event_type="discussion_created",
        data={
            "discussion_id": new_disc.id,
            "project_id": new_disc.project_id,
            "category": new_disc.category,
            "is_pinned": new_disc.is_pinned,
            "organization_id": org_id,
        },
    )
    await broadcast_notification_events(ws_notif_events)
    if mention_email_recs:
        actor_label = current_user.display_name or current_user.full_name or current_user.email
        await dispatch_generic_notification_emails(
            mention_email_recs,
            subject=f"Mentioned in Discussion: {title_clean}",
            heading=f"You were mentioned in {title_clean}",
            summary_text=f"{actor_label} mentioned you in a discussion: {content_clean[:200]}",
            target_route=f"/workspace/discussions/{new_disc.id}",
            action_label="Open Discussion",
            details=[("Discussion", title_clean), ("Author", actor_label)],
            badge_text="Mention",
            badge_tone="primary",
            event_tag="discussion_mention",
        )

    disc = await _get_authorized_discussion(new_disc.id, current_user, db, with_details=True)
    serialized = await _serialize_discussions([disc], current_user, db)
    return serialized[0]


@router.patch("/{discussion_id}", response_model=DiscussionRead)
async def update_discussion(
    discussion_id: str,
    payload: DiscussionUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Update discussion fields or pin/unpin status with strict authorization checks."""
    disc = await _get_authorized_discussion(discussion_id, current_user, db, with_details=True)
    await ensure_project_write_access(db, disc.project, current_user, action_label="update or pin discussions")
    org_id = disc.project.organization_id
    role_lower = normalize_org_role(current_user.role)
    is_author = disc.author_id == current_user.id
    is_admin = role_lower in ("owner", "admin") or is_org_owner(current_user, org_id)
    is_pin_privileged = await has_project_role_or_org_role(
        db,
        disc.project,
        current_user,
        allowed_org_roles={"owner", "admin", "manager", "lead"},
        allowed_project_roles={"owner", "lead", "admin", "manager"},
    )

    editing_content = any(
        val is not None
        for val in (payload.title, payload.content, payload.category, payload.is_resolved)
    )
    if editing_content and not (is_author or is_admin):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "forbidden", "message": "Only the author or an organization admin can edit this discussion."},
        )

    if payload.is_pinned is not None and not (is_author or is_pin_privileged):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "forbidden", "message": "You do not have permission to pin or unpin this discussion."},
        )

    now = datetime.now(timezone.utc)
    if payload.title is not None:
        clean_title = payload.title.strip()
        if not clean_title:
            raise HTTPException(status_code=400, detail="Discussion title cannot be empty")
        disc.title = clean_title
    if payload.content is not None:
        clean_content = payload.content.strip()
        if not clean_content:
            raise HTTPException(status_code=400, detail="Discussion content cannot be empty")
        disc.content = clean_content
    if payload.category is not None:
        disc.category = _normalize_category(payload.category)
    if payload.is_resolved is not None:
        disc.is_resolved = bool(payload.is_resolved)
    if payload.is_pinned is not None:
        disc.is_pinned = bool(payload.is_pinned)

    if editing_content:
        disc.updated_at = now

    await db.commit()

    await broadcast_project_ws(
        db,
        disc.project,
        org_id,
        event_type="discussion_updated",
        data={
            "discussion_id": disc.id,
            "project_id": disc.project_id,
            "category": disc.category,
            "is_pinned": disc.is_pinned,
            "organization_id": org_id,
        },
    )

    refreshed = await _get_authorized_discussion(disc.id, current_user, db, with_details=True)
    serialized = await _serialize_discussions([refreshed], current_user, db)
    return serialized[0]


@router.delete("/{discussion_id}")
async def delete_discussion(
    discussion_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a discussion thread (author or org owner/admin only) and clean up stored files."""
    disc = await _get_authorized_discussion(discussion_id, current_user, db, with_details=True)
    await ensure_project_write_access(db, disc.project, current_user, action_label="delete discussions")
    org_id = disc.project.organization_id
    role_lower = normalize_org_role(current_user.role)
    is_admin = role_lower in ("owner", "admin") or is_org_owner(current_user, org_id)

    if disc.author_id != current_user.id and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "forbidden", "message": "Only the author or an organization admin can delete this discussion."},
        )

    try:
        validate_storage_configuration()
    except StorageError as exc:
        raise exc.to_http_exception() from exc

    # Collect ALL attachment rows belonging to this discussion (including pending_discussion / legacy_unverified)
    all_atts_res = await db.execute(
        select(TicketAttachment).where(TicketAttachment.discussion_id == discussion_id)
    )
    all_atts = list(all_atts_res.scalars().all())
    cleanup_targets = [(att.id, *resolve_attachment_storage(att)) for att in all_atts]

    disc_title = disc.title
    proj_id = disc.project_id
    precomputed_recipients = (
        await get_restricted_project_authorized_user_ids(db, disc.project)
        if is_restricted_project(disc.project)
        else None
    )
    handled_ids = {att.id for att in (disc.attachments or [])}
    for c in (disc.comments or []):
        handled_ids.update(att.id for att in (c.attachments or []))

    disc.attachments.clear()
    for c in (disc.comments or []):
        c.attachments.clear()
    for att in all_atts:
        if att.id not in handled_ids:
            await db.delete(att)
    await db.flush()
    await db.delete(disc)
    db.add(
        AuditLog(
            organization_id=org_id,
            actor_id=current_user.id,
            action="discussion_deleted",
            details=json.dumps({"discussion_id": discussion_id, "title": disc_title}),
        )
    )
    await db.commit()

    await broadcast_project_ws(
        db,
        None,
        org_id,
        event_type="discussion_deleted",
        data={
            "discussion_id": discussion_id,
            "project_id": proj_id,
            "organization_id": org_id,
        },
        precomputed_user_ids=precomputed_recipients,
    )

    last_cleanup_exc: Optional[StorageError] = None
    failed_att_ids: List[str] = []
    for att_id, obj_key, legacy_path in cleanup_targets:
        try:
            await storage_service.delete(obj_key, legacy_local_path=legacy_path)
        except StorageError as exc:
            last_cleanup_exc = exc
            failed_att_ids.append(att_id)

    if last_cleanup_exc is not None:
        raise_post_commit_cleanup_failure("Discussion attachments", ",".join(failed_att_ids), last_cleanup_exc)

    return {"success": True, "id": discussion_id}


@router.post("/{discussion_id}/reactions")
async def toggle_discussion_reaction(
    discussion_id: str,
    payload: ReactionRequest,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Toggle the authenticated user's emoji reaction on a discussion without duplicates."""
    disc = await _get_authorized_discussion(discussion_id, current_user, db)
    await ensure_project_write_access(db, disc.project, current_user, action_label="react to discussions")
    org_id = disc.project.organization_id
    emoji = (payload.emoji or "").strip()
    if not emoji:
        raise HTTPException(status_code=400, detail="Emoji is required")

    reactions_dict = _parse_reactions_raw(disc.reactions)
    current_entry = reactions_dict.get(emoji)

    if isinstance(current_entry, list):
        dedup_ids = list(dict.fromkeys(str(uid) for uid in current_entry if isinstance(uid, str) and uid))
        if current_user.id in dedup_ids:
            dedup_ids = [uid for uid in dedup_ids if uid != current_user.id]
        else:
            dedup_ids.append(current_user.id)
        if dedup_ids:
            reactions_dict[emoji] = dedup_ids
        else:
            reactions_dict.pop(emoji, None)
    elif isinstance(current_entry, (int, float)):
        # Migrate legacy numeric count cleanly to user-scoped reaction list
        reactions_dict[emoji] = [current_user.id]
    else:
        reactions_dict[emoji] = [current_user.id]

    disc.reactions = json.dumps(reactions_dict)
    await db.commit()

    reactor_ids = _collect_reactor_ids([disc])
    user_map = await _load_org_user_map(reactor_ids, org_id, db)
    summary = _build_reaction_summary(disc.reactions, current_user.id, user_map)
    summary_serialized = {k: v.model_dump() for k, v in summary.items()}

    await broadcast_project_ws(
        db,
        disc.project,
        org_id,
        event_type="discussion_reaction_updated",
        data={
            "discussion_id": disc.id,
            "project_id": disc.project_id,
            "organization_id": org_id,
        },
    )

    return {
        "reactions": reactions_dict,
        "reaction_summary": summary_serialized,
    }


@router.post("/{discussion_id}/comments", response_model=DiscussionCommentRead, status_code=status.HTTP_201_CREATED)
async def add_comment_to_discussion(
    discussion_id: str,
    comment_in: DiscussionCommentCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Reply or comment on a discussion thread with optional attachments."""
    disc = await _get_authorized_discussion(discussion_id, current_user, db, with_details=True)
    await ensure_project_write_access(db, disc.project, current_user, action_label="reply to discussions")
    org_id = disc.project.organization_id

    now = datetime.now(timezone.utc)
    content_clean = (comment_in.content or "").strip()
    new_comment = DiscussionComment(
        discussion_id=discussion_id,
        author_id=current_user.id,
        content=content_clean,
        created_at=now,
    )
    db.add(new_comment)
    disc.updated_at = now
    await db.flush()

    if comment_in.attachment_ids:
        unique_att_ids = list(dict.fromkeys(comment_in.attachment_ids))
        if len(unique_att_ids) > 5:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "too_many_attachments", "message": "A reply can have at most 5 attachments."},
            )
        att_res = await db.execute(
            select(TicketAttachment).where(
                TicketAttachment.id.in_(unique_att_ids),
                TicketAttachment.uploader_id == current_user.id,
                TicketAttachment.ticket_id.is_(None),
                TicketAttachment.discussion_comment_id.is_(None),
                or_(
                    and_(
                        TicketAttachment.discussion_id.is_(None),
                        TicketAttachment.attachment_scope == "pending_discussion",
                    ),
                    and_(
                        TicketAttachment.discussion_id == disc.id,
                        TicketAttachment.attachment_scope.in_(("pending_discussion", "discussion_post")),
                    ),
                ),
            )
        )
        matched_atts = att_res.scalars().all()
        if len(matched_atts) != len(unique_att_ids):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "invalid_attachments", "message": "One or more attachments are invalid, unauthorized, or already linked."},
            )
        for fa in matched_atts:
            fa.discussion_id = disc.id
            fa.discussion_comment_id = new_comment.id
            fa.attachment_scope = "discussion_reply"
            fa.file_url = f"/api/v1/discussions/{disc.id}/attachments/{fa.id}/download"

    activity = ProjectActivity(
        project_id=disc.project_id,
        actor_id=current_user.id,
        action="discussion_comment_added",
        category="discussions",
        target_type="discussion",
        target_id=disc.id,
        target_title=disc.title,
        details="Added reply",
        created_at=now,
    )
    db.add(activity)

    # Notify discussion author, prior thread participants, and @mentioned users
    authorized_users = await _get_authorized_org_users(disc.project, db)
    auth_by_id = {u.id: u for u in authorized_users}

    mentioned_users = _find_mentioned_users(content_clean, authorized_users)
    mentioned_ids = {u.id for u in mentioned_users if u.id != current_user.id}

    participant_ids: Set[str] = {disc.author_id}
    for existing_comment in (disc.comments or []):
        if existing_comment.author_id:
            participant_ids.add(existing_comment.author_id)
    participant_recipients = [
        auth_by_id[uid] for uid in participant_ids
        if uid in auth_by_id and uid != current_user.id and uid not in mentioned_ids
    ]

    ws_notif_events: List[Tuple[str, dict]] = []
    actor_name = current_user.display_name or current_user.full_name

    reply_mention_email_recs = []
    if mentioned_users:
        ws_notif_events.extend(
            await _create_dedup_discussion_notifications(
                db,
                organization_id=org_id,
                recipients=mentioned_users,
                notif_type="discussion_mention",
                title=f"Mentioned in reply: {disc.title}",
                body=f"{actor_name} mentioned you: {content_clean[:140]}",
                actor_id=current_user.id,
                discussion_id=disc.id,
                allow_reopen_existing=True,
            )
        )
        reply_mention_email_recs = await resolve_authorized_email_recipients(
            db,
            organization_id=org_id,
            recipient_ids=[u.id for u in mentioned_users],
            event_key="mention_discussion",
            notif_type="discussion_mention",
            project=disc.project,
            exclude_user_id=current_user.id,
        )

    if participant_recipients:
        ws_notif_events.extend(
            await _create_dedup_discussion_notifications(
                db,
                organization_id=org_id,
                recipients=participant_recipients,
                notif_type="discussion_reply",
                title=f"New reply on: {disc.title}",
                body=f"{actor_name}: {content_clean[:140]}" if content_clean else f"{actor_name} added an attachment reply.",
                actor_id=current_user.id,
                discussion_id=disc.id,
                allow_reopen_existing=True,
            )
        )

    await db.commit()

    await broadcast_project_ws(
        db,
        disc.project,
        org_id,
        event_type="discussion_comment_added",
        data={
            "discussion_id": disc.id,
            "comment_id": new_comment.id,
            "project_id": disc.project_id,
            "organization_id": org_id,
        },
    )
    await broadcast_notification_events(ws_notif_events)
    if reply_mention_email_recs:
        await dispatch_generic_notification_emails(
            reply_mention_email_recs,
            subject=f"Mentioned in Reply: {disc.title}",
            heading=f"You were mentioned on {disc.title}",
            summary_text=f"{actor_name} mentioned you in a reply: {content_clean[:200]}",
            target_route=f"/workspace/discussions/{disc.id}",
            action_label="View Reply",
            details=[("Discussion", disc.title), ("By", actor_name)],
            badge_text="Mention",
            badge_tone="primary",
            event_tag="discussion_mention",
        )

    res = await db.execute(
        select(DiscussionComment)
        .options(
            selectinload(DiscussionComment.author),
            selectinload(DiscussionComment.attachments).selectinload(TicketAttachment.uploader),
        )
        .where(DiscussionComment.id == new_comment.id)
    )
    return res.scalars().first()


@router.patch("/{discussion_id}/comments/{comment_id}", response_model=DiscussionCommentRead)
async def update_discussion_comment(
    discussion_id: str,
    comment_id: str,
    payload: DiscussionCommentUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Edit a discussion reply (author only)."""
    disc = await _get_authorized_discussion(discussion_id, current_user, db)
    await ensure_project_write_access(db, disc.project, current_user, action_label="edit discussion replies")
    res = await db.execute(
        select(DiscussionComment)
        .options(
            selectinload(DiscussionComment.author),
            selectinload(DiscussionComment.attachments).selectinload(TicketAttachment.uploader),
        )
        .where(
            DiscussionComment.id == comment_id,
            DiscussionComment.discussion_id == disc.id,
        )
    )
    comment = res.scalars().first()
    if not comment:
        raise HTTPException(status_code=404, detail="Reply not found")

    if comment.author_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "forbidden", "message": "Only the author can edit this reply."},
        )

    clean_content = (payload.content or "").strip()
    if not clean_content:
        raise HTTPException(status_code=400, detail="Reply content cannot be empty")

    comment.content = clean_content
    await db.commit()

    org_id = disc.project.organization_id
    await broadcast_project_ws(
        db,
        disc.project,
        org_id,
        event_type="discussion_comment_updated",
        data={
            "discussion_id": disc.id,
            "comment_id": comment.id,
            "organization_id": org_id,
        },
    )
    return comment


@router.delete("/{discussion_id}/comments/{comment_id}")
async def delete_discussion_comment(
    discussion_id: str,
    comment_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete a discussion reply (author or org owner/admin only)."""
    disc = await _get_authorized_discussion(discussion_id, current_user, db)
    await ensure_project_write_access(db, disc.project, current_user, action_label="delete discussion replies")
    org_id = disc.project.organization_id
    res = await db.execute(
        select(DiscussionComment)
        .options(selectinload(DiscussionComment.attachments))
        .where(
            DiscussionComment.id == comment_id,
            DiscussionComment.discussion_id == disc.id,
        )
    )
    comment = res.scalars().first()
    if not comment:
        raise HTTPException(status_code=404, detail="Reply not found")

    role_lower = (current_user.role or "").strip().lower()
    is_admin = role_lower in ("owner", "admin") or is_org_owner(current_user, org_id)
    if comment.author_id != current_user.id and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "forbidden", "message": "Only the author or an organization admin can delete this reply."},
        )

    try:
        validate_storage_configuration()
    except StorageError as exc:
        raise exc.to_http_exception() from exc

    cleanup_targets = [(att.id, *resolve_attachment_storage(att)) for att in (comment.attachments or [])]
    disc_id_val = disc.id
    disc_project = disc.project

    comment.attachments.clear()
    await db.flush()
    await db.delete(comment)
    await db.commit()

    await broadcast_project_ws(
        db,
        disc_project,
        org_id,
        event_type="discussion_comment_deleted",
        data={
            "discussion_id": disc_id_val,
            "comment_id": comment_id,
            "organization_id": org_id,
        },
    )

    last_cleanup_exc: Optional[StorageError] = None
    failed_att_ids: List[str] = []
    for att_id, obj_key, legacy_path in cleanup_targets:
        try:
            await storage_service.delete(obj_key, legacy_local_path=legacy_path)
        except StorageError as exc:
            last_cleanup_exc = exc
            failed_att_ids.append(att_id)

    if last_cleanup_exc is not None:
        raise_post_commit_cleanup_failure("Discussion comment attachments", ",".join(failed_att_ids), last_cleanup_exc)
    return {"success": True, "id": comment_id}


# ---------------------------------------------------------------------------
# Attachment Endpoints for Discussions (Reusing Ticket Attachment Security)
# ---------------------------------------------------------------------------

async def _process_upload(
    file: UploadFile,
    current_user: User,
    db: AsyncSession,
    discussion: Optional[Discussion] = None,
    scope: Optional[str] = None,
) -> TicketAttachment:
    """Reusable secure file upload logic enforcing size, allowlist, and magic bytes."""
    check_upload_rate_limit(current_user.id)

    requested_scope = (
        scope.strip().lower()
        if scope and scope.strip()
        else ("discussion_post" if discussion is not None else "pending_discussion")
    )
    if discussion is None and requested_scope != "pending_discussion":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_attachment_scope",
                "message": "Standalone discussion composer uploads must use pending_discussion scope.",
            },
        )
    if discussion is not None and requested_scope not in ("discussion_post", "pending_discussion"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "invalid_attachment_scope",
                "message": "Invalid attachment scope. Allowed scopes: discussion_post, pending_discussion.",
            },
        )

    safe_name = sanitize_filename(file.filename, default="attachment.bin")

    ext = Path(safe_name).suffix.lower()
    allowed_exts = set(getattr(settings, "ATTACHMENT_ALLOWED_EXTENSIONS", [
        ".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf", ".txt", ".log", ".csv", ".json"
    ]))
    if ext not in allowed_exts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "disallowed_file_type", "message": f"File extension '{ext}' is not permitted."}
        )

    att_id = str(uuid.uuid4())
    max_size = getattr(settings, "ATTACHMENT_MAX_FILE_SIZE_BYTES", 10 * 1024 * 1024)
    full_content = await read_upload_bytes(file, max_size)
    total_bytes = len(full_content)
    detected_mime = validate_file_content(full_content, ext)

    now = datetime.now(timezone.utc)
    disc_id = discussion.id if discussion else None
    org_id = (
        discussion.project.organization_id
        if (discussion and discussion.project)
        else current_user.organization_id
    ) or "default"
    object_key = build_discussion_attachment_key(org_id, disc_id, att_id, ext)
    try:
        await storage_service.put_bytes(
            object_key,
            full_content,
            content_type=detected_mime,
            metadata={"org_id": org_id, "discussion_id": disc_id or "pending"},
        )
    except StorageError as exc:
        raise exc.to_http_exception() from exc

    file_url = (
        f"/api/v1/discussions/{disc_id}/attachments/{att_id}/download"
        if disc_id else
        f"/api/v1/discussions/attachments/{att_id}/download"
    )

    att = TicketAttachment(
        id=att_id,
        ticket_id=None,
        discussion_id=disc_id,
        uploader_id=current_user.id,
        attachment_scope=requested_scope,
        filename=safe_name,
        original_name=safe_name,
        stored_name=object_key,
        content_type=detected_mime,
        size_bytes=total_bytes,
        file_url=file_url,
        created_at=now,
    )
    db.add(att)

    org_id = discussion.project.organization_id if (discussion and discussion.project) else current_user.organization_id
    audit_entry = AuditLog(
        organization_id=org_id,
        actor_id=current_user.id,
        action="discussion_attachment_uploaded",
        details=json.dumps({
            "name": safe_name,
            "size_bytes": total_bytes,
            "discussion_id": disc_id,
        })
    )
    db.add(audit_entry)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        try:
            await storage_service.delete(object_key)
        except Exception:
            pass
        raise

    res_att = await db.execute(
        select(TicketAttachment)
        .options(selectinload(TicketAttachment.uploader))
        .where(TicketAttachment.id == att.id)
    )
    return res_att.scalars().first()


@router.post("/attachments", response_model=TicketAttachmentRead, status_code=status.HTTP_201_CREATED)
async def upload_standalone_discussion_attachment(
    file: UploadFile = File(...),
    project_id: Optional[str] = Query(None),
    scope: Optional[str] = Form(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Upload attachment from discussion composer prior to thread creation."""
    if project_id:
        p_res = await db.execute(
            select(Project).where(Project.id == project_id, Project.organization_id == current_user.organization_id)
        )
        proj = p_res.scalars().first()
        if not proj or not await _can_access_project(proj, current_user, db):
            raise HTTPException(status_code=404, detail="Project not found or not accessible in your organization")
        await ensure_project_write_access(db, proj, current_user, action_label="upload discussion attachments")
    elif normalize_org_role(current_user.role) == "viewer":
        contrib_res = await db.execute(
            select(Project.id)
            .outerjoin(ProjectMember, and_(ProjectMember.project_id == Project.id, ProjectMember.user_id == current_user.id))
            .where(
                Project.organization_id == current_user.organization_id,
                or_(
                    Project.lead_id == current_user.id,
                    ProjectMember.role.in_(CONTRIBUTOR_PROJECT_ROLES),
                ),
            )
            .limit(1)
        )
        if not contrib_res.scalars().first():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "viewer_read_only", "message": "Read-only Viewers are not permitted to upload discussion attachments."},
            )
    return await _process_upload(file, current_user, db, discussion=None, scope=scope)


@router.post("/{discussion_id}/attachments", response_model=TicketAttachmentRead, status_code=status.HTTP_201_CREATED)
async def upload_discussion_attachment(
    discussion_id: str,
    file: UploadFile = File(...),
    project_id: Optional[str] = Query(None),
    scope: Optional[str] = Form(None),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Upload attachment attached to an existing discussion thread."""
    if discussion_id in ("new", "composer"):
        return await upload_standalone_discussion_attachment(
            file=file, project_id=project_id, scope=scope, current_user=current_user, db=db
        )
    discussion = await _get_authorized_discussion(discussion_id, current_user, db)
    await ensure_project_write_access(db, discussion.project, current_user, action_label="upload discussion attachments")
    return await _process_upload(file, current_user, db, discussion=discussion, scope=scope)


@router.get("/{discussion_id}/attachments", response_model=List[TicketAttachmentRead])
async def list_discussion_attachments(
    discussion_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """List exposed attachments belonging to a discussion thread (excludes pending composer uploads and unverified legacy records)."""
    discussion = await _get_authorized_discussion(discussion_id, current_user, db)
    res = await db.execute(
        select(TicketAttachment)
        .options(selectinload(TicketAttachment.uploader))
        .outerjoin(DiscussionComment, DiscussionComment.id == TicketAttachment.discussion_comment_id)
        .where(
            TicketAttachment.discussion_id == discussion.id,
            TicketAttachment.ticket_id.is_(None),
            TicketAttachment.attachment_scope.in_(("discussion_post", "discussion_reply")),
            or_(
                and_(TicketAttachment.attachment_scope == "discussion_post", TicketAttachment.discussion_comment_id.is_(None)),
                and_(TicketAttachment.attachment_scope == "discussion_reply", DiscussionComment.id.isnot(None)),
            ),
        )
        .order_by(TicketAttachment.created_at.desc())
    )
    return res.scalars().all()


async def _resolve_and_verify_attachment(
    attachment_id: str,
    current_user: User,
    db: AsyncSession,
    discussion_id: Optional[str] = None,
) -> TicketAttachment:
    """Verifies provenance and access to discussion attachment by organization membership and project visibility."""
    query = (
        select(TicketAttachment)
        .options(
            selectinload(TicketAttachment.discussion).selectinload(Discussion.project),
            selectinload(TicketAttachment.uploader),
        )
        .where(
            TicketAttachment.ticket_id.is_(None),
            or_(
                TicketAttachment.id == attachment_id,
                TicketAttachment.file_url.ilike(f"%{attachment_id}%")
            ),
        )
    )
    if discussion_id and discussion_id not in ("new", "composer"):
        query = query.where(TicketAttachment.discussion_id == discussion_id)

    res = await db.execute(query)
    att = res.scalars().first()
    if not att or att.attachment_scope not in ("pending_discussion", "discussion_post", "discussion_reply"):
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": "Attachment record not found"}
        )

    if att.attachment_scope == "pending_discussion":
        if att.uploader_id != current_user.id or att.discussion_comment_id is not None:
            raise HTTPException(
                status_code=404,
                detail={"code": "not_found", "message": "Attachment record not found"}
            )
        if att.discussion and att.discussion.project:
            if not await _can_access_project(att.discussion.project, current_user, db):
                raise HTTPException(
                    status_code=404,
                    detail={"code": "not_found", "message": "Attachment record not found"}
                )
        else:
            active_org_ids = _active_org_ids(current_user)
            if att.uploader and att.uploader.organization_id not in active_org_ids:
                raise HTTPException(
                    status_code=404,
                    detail={"code": "not_found", "message": "Attachment record not found"}
                )
        return att

    if att.attachment_scope == "discussion_reply":
        if not att.discussion_comment_id:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
        comm_exists = await db.scalar(
            select(DiscussionComment.id).where(DiscussionComment.id == att.discussion_comment_id)
        )
        if not comm_exists:
            raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})
    elif att.discussion_comment_id is not None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "Attachment record not found"})

    if not att.discussion or not att.discussion.project or not await _can_access_project(att.discussion.project, current_user, db):
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": "Attachment record not found"}
        )

    return att


@router.get("/{discussion_id}/attachments/{attachment_id}/download")
@router.get("/attachments/{attachment_id}/download")
async def download_discussion_attachment(
    attachment_id: str,
    discussion_id: Optional[str] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticated download endpoint:
    - Enforces Content-Disposition: attachment
    - Enforces Content-Type and X-Content-Type-Options: nosniff
    """
    att = await _resolve_and_verify_attachment(attachment_id, current_user, db, discussion_id)
    return await fetch_attachment_binary_response(att, inline=False)


@router.get("/{discussion_id}/attachments/{attachment_id}/preview")
@router.get("/attachments/{attachment_id}/preview")
async def preview_discussion_attachment(
    attachment_id: str,
    discussion_id: Optional[str] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticated inline preview endpoint for image attachments only:
    - Enforces Content-Disposition: inline
    - Enforces Content-Type and X-Content-Type-Options: nosniff
    """
    att = await _resolve_and_verify_attachment(attachment_id, current_user, db, discussion_id)
    if att.content_type not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "preview_not_supported", "message": "Inline preview is only supported for image attachments."}
        )

    return await fetch_attachment_binary_response(att, inline=True)


@router.delete("/{discussion_id}/attachments/{attachment_id}")
@router.delete("/attachments/{attachment_id}")
async def delete_discussion_attachment(
    attachment_id: str,
    discussion_id: Optional[str] = None,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete discussion attachment endpoint:
    - Only the uploader and organization owner/admin may delete.
    - Removes stored file from disk and records AuditLog.
    """
    att = await _resolve_and_verify_attachment(attachment_id, current_user, db, discussion_id)
    if att.discussion and att.discussion.project:
        await ensure_project_write_access(db, att.discussion.project, current_user, action_label="delete discussion attachments")
    elif normalize_org_role(current_user.role) == "viewer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "viewer_read_only", "message": "Read-only Viewers are not permitted to delete discussion attachments."},
        )

    org_id = (
        att.discussion.project.organization_id
        if (att.discussion and att.discussion.project)
        else current_user.organization_id
    )

    user_memberships = await load_user_memberships(current_user, db)
    is_owner_or_admin = (
        current_user.role in ("owner", "admin") or
        is_org_owner(current_user, org_id) or
        any(m.organization_id == org_id and m.role in ("owner", "admin") and m.status == "active" for m in user_memberships)
    )

    if att.uploader_id != current_user.id and not is_owner_or_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "forbidden", "message": "Only the uploader or organization administrators may delete this attachment."}
        )

    try:
        validate_storage_configuration()
    except StorageError as exc:
        raise exc.to_http_exception() from exc

    target_key, target_legacy = resolve_attachment_storage(att)
    att_name = att.original_name or att.filename
    att_record_id = att.id

    await db.delete(att)
    audit = AuditLog(
        organization_id=org_id,
        actor_id=current_user.id,
        action="discussion_attachment_deleted",
        details=json.dumps({"attachment_id": att_record_id, "filename": att_name}),
    )
    db.add(audit)
    await db.commit()

    try:
        await storage_service.delete(target_key, legacy_local_path=target_legacy)
    except StorageError as exc:
        raise_post_commit_cleanup_failure("Discussion attachment", att_record_id, exc)

    return {"success": True, "message": "Attachment deleted successfully", "id": attachment_id}
