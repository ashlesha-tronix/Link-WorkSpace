import os
import json
import uuid
from typing import List, Optional, Dict, Any
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form, status
from fastapi.responses import FileResponse
from sqlalchemy import select, desc, func, or_
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession
from backend.app.core.config import settings
from backend.app.database import get_db
from backend.app.dependencies import get_current_active_user
from backend.app.models import AuditLog, ProjectFile, Project, ProjectActivity, User
from backend.app.schemas import (
    CentralFileLibraryResponse,
    CentralFileStatsRead,
    ProjectFileCreate,
    ProjectFileRead,
    ProjectFileUpdate,
)
from backend.app.services.central_files_service import (
    delete_central_library_file,
    get_central_library_stats,
    list_central_library_files,
    stream_central_library_file,
)
from backend.app.services.project_auth import (
    accessible_project_filter,
    can_delete_project_file,
    ensure_project_write_access,
    get_accessible_project_or_404,
    is_project_accessible,
)
from backend.app.services.storage_service import (
    StorageError,
    build_binary_response,
    build_project_file_key,
    raise_post_commit_cleanup_failure,
    read_upload_bytes,
    sanitize_filename,
    storage_service,
    validate_storage_configuration,
)
from backend.app.utils.address_builder import build_file_download_url, build_public_url

router = APIRouter()

FILES_DIR = os.path.abspath(os.path.join(settings.UPLOAD_DIR, "files"))
os.makedirs(FILES_DIR, exist_ok=True)


def _validate_safe_external_file_url(raw_url: Optional[str], safe_name: str) -> str:
    """Validate optional external metadata file URLs without allowing unsafe schemes or internal download spoofing."""
    if not raw_url or not str(raw_url).strip():
        return build_public_url(f"/uploads/{safe_name}")

    candidate = str(raw_url).strip()
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file_url: external metadata URLs must use http(s) with a valid host.",
        )

    lower_path = (parsed.path or "").lower()
    if "/api/v1/files/" in lower_path or lower_path.startswith("/uploads/") or ".." in lower_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file_url: internal file download or upload paths cannot be spoofed via metadata registration.",
        )
    return candidate


def _is_within_files_dir(candidate_path: str) -> bool:
    try:
        Path(candidate_path).resolve().relative_to(Path(FILES_DIR).resolve())
        return True
    except ValueError:
        return False


def _format_bytes(num_bytes: int) -> str:
    if not num_bytes or num_bytes <= 0:
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB")
    size = float(num_bytes)
    idx = 0
    while size >= 1024 and idx < len(units) - 1:
        size /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(size)} B"
    return f"{size:.1f} {units[idx]}"


def _is_external_file_record(f: ProjectFile) -> bool:
    url = (f.file_url or "").strip().lower()
    is_internal = (
        not url
        or "/api/v1/files/" in url
        or url.startswith("/uploads/")
        or "/uploads/" in url
    )
    return (url.startswith("http://") or url.startswith("https://")) and not is_internal


def _resolve_stored_file_path(f: ProjectFile) -> Optional[str]:
    if not f or not f.id or "/" in f.id or "\\" in f.id or ".." in f.id:
        return None
    safe_name = os.path.basename((f.name or "").strip()).replace("..", "")
    if not safe_name:
        return None
    stored_name = f"{f.id}_{safe_name}"
    candidate = os.path.abspath(os.path.join(FILES_DIR, stored_name))
    if not _is_within_files_dir(candidate):
        return None
    return candidate


def _safe_header_filename(name: str) -> str:
    cleaned = os.path.basename((name or "file").strip()).replace('"', "").replace("\r", "").replace("\n", "")
    return cleaned or "file"


ALLOWED_FILE_CATEGORIES = {"document", "design", "schema", "media", "archive"}

ALLOWED_FILE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    ".pdf", ".doc", ".docx", ".txt", ".md", ".log",
    ".xls", ".xlsx", ".csv",
    ".json", ".yaml", ".yml", ".pcap", ".sql",
    ".zip", ".tar", ".gz", ".7z"
}

SAFE_INLINE_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

SAFE_INLINE_TEXT_EXTENSIONS = {
    ".txt", ".md", ".json", ".yaml", ".yml", ".csv", ".sql", ".log",
}

SAFE_INLINE_PDF_EXTENSIONS = {".pdf"}


def detect_file_type(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"):
        return "media"
    if ext in (".pdf", ".doc", ".docx", ".txt", ".md"):
        return "document"
    if ext in (".xls", ".xlsx", ".csv"):
        return "document"
    if ext in (".json", ".yaml", ".yml", ".pcap", ".sql"):
        return "schema"
    if ext in (".log",):
        return "media"
    if ext in (".zip", ".tar", ".gz", ".7z"):
        return "archive"
    return "document"


@router.get("/stats")
async def get_files_stats(
    project_id: Optional[str] = Query(None, description="Optional project ID or key"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Summary statistics of repository storage and file counts scoped to authorized projects."""
    query = (
        select(ProjectFile)
        .join(ProjectFile.project)
        .where(*accessible_project_filter(current_user, allow_org_admin=False))
    )
    if project_id and project_id.lower() != "all":
        query = query.where(or_(ProjectFile.project_id == project_id, Project.key == project_id))

    res = await db.execute(query)
    files = res.scalars().all()

    total_files = len(files)
    total_bytes = sum(max(0, int(f.size_bytes or 0)) for f in files)
    external_link_count = sum(1 for f in files if _is_external_file_record(f))
    uploaded_count = total_files - external_link_count
    uploaded_bytes = sum(max(0, int(f.size_bytes or 0)) for f in files if not _is_external_file_record(f))
    pdf_count = sum(1 for f in files if (f.name or "").lower().endswith(".pdf"))
    images_count = sum(1 for f in files if any((f.name or "").lower().endswith(x) for x in (".png", ".jpg", ".jpeg", ".webp", ".pcap", ".svg", ".gif")))
    spreadsheets_count = sum(1 for f in files if any((f.name or "").lower().endswith(x) for x in (".xls", ".xlsx", ".csv")))

    by_type: Dict[str, Dict[str, int]] = {}
    for f in files:
        cat = (f.file_type or "document").lower()
        entry = by_type.setdefault(cat, {"count": 0, "bytes": 0})
        entry["count"] += 1
        entry["bytes"] += max(0, int(f.size_bytes or 0))

    return {
        "total_files": total_files,
        "total_bytes": total_bytes,
        "uploaded_count": uploaded_count,
        "external_link_count": external_link_count,
        "uploaded_bytes": uploaded_bytes,
        "storage_limit_bytes": None,
        "total_storage_formatted": _format_bytes(total_bytes),
        "by_type": by_type,
        "pdf_count": pdf_count,
        "images_count": images_count,
        "spreadsheets_count": spreadsheets_count,
    }


@router.get("/library", response_model=CentralFileLibraryResponse)
async def get_central_files_library(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    project_id: Optional[str] = Query(None, description="Filter by project ID or key"),
    source: Optional[str] = Query(None, description="Filter by source (all, project_file, task, ticket, discussion)"),
    file_type: Optional[str] = Query(None, description="Filter by type (document, design, schema, media, archive)"),
    uploader_id: Optional[str] = Query(None, description="Filter by uploader user ID"),
    search: Optional[str] = Query(None, description="Search filename, uploader, project, or ticket/task ref"),
    sort_by: str = Query("recent", description="Sort order (recent, newest, oldest, alpha, name_desc, size)"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Unified paginated Central Files library across authorized project, task, ticket, and discussion files."""
    return await list_central_library_files(
        db,
        current_user,
        page=page,
        page_size=page_size,
        project_id=project_id,
        source=source,
        file_type=file_type,
        uploader_id=uploader_id,
        search=search,
        sort_by=sort_by,
    )


@router.get("/library/stats", response_model=CentralFileStatsRead)
async def get_central_files_library_stats(
    project_id: Optional[str] = Query(None, description="Optional project ID or key"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """SQL-aggregated storage & source counts for Central Files scoped to selected project or organization."""
    return await get_central_library_stats(db, current_user, project_id=project_id)


@router.get("/library/{file_uid}/preview")
async def preview_central_library_file(
    file_uid: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Authenticated inline preview for any authorized source-qualified Central File."""
    return await stream_central_library_file(file_uid, current_user, db, inline=True)


@router.get("/library/{file_uid}/download")
async def download_central_library_file(
    file_uid: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Authenticated attachment download for any authorized source-qualified Central File."""
    return await stream_central_library_file(file_uid, current_user, db, inline=False)


@router.delete("/library/{file_uid}", status_code=status.HTTP_200_OK)
async def delete_central_library_file_endpoint(
    file_uid: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete an authorized Central File using source-specific permission and lifecycle enforcement."""
    return await delete_central_library_file(file_uid, current_user, db)


@router.get("", response_model=List[ProjectFileRead])
@router.get("/", response_model=List[ProjectFileRead], include_in_schema=False)
async def list_files(
    project_id: Optional[str] = Query(None, description="Filter files by project ID or key"),
    file_type: Optional[str] = Query(None, description="Filter by type (document, design, schema, media, archive)"),
    source_type: Optional[str] = Query(None, description="Filter by source (upload, external_link)"),
    search: Optional[str] = Query(None, description="Search by file name"),
    uploader_id: Optional[str] = Query(None, description="Filter by uploader user ID"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """List central workspace or project files scoped to authenticated tenant and accessible projects."""
    query = (
        select(ProjectFile)
        .options(selectinload(ProjectFile.uploader), selectinload(ProjectFile.project))
        .join(ProjectFile.project)
        .where(*accessible_project_filter(current_user, allow_org_admin=False))
    )

    if project_id and project_id.lower() != "all":
        query = query.where(or_(ProjectFile.project_id == project_id, Project.key == project_id))
    if file_type and file_type.lower() != "all":
        query = query.where(ProjectFile.file_type == file_type.lower())
    if uploader_id and uploader_id.lower() != "all":
        query = query.where(ProjectFile.uploader_id == uploader_id)
    if search:
        query = query.where(ProjectFile.name.ilike(f"%{search.strip()}%"))

    query = query.order_by(desc(ProjectFile.is_pinned), desc(ProjectFile.created_at))
    res = await db.execute(query)
    items = res.scalars().all()

    if source_type and source_type.lower() in ("upload", "external_link"):
        want_external = source_type.lower() == "external_link"
        items = [f for f in items if _is_external_file_record(f) == want_external]

    return items


@router.post("/upload", response_model=ProjectFileRead, status_code=status.HTTP_201_CREATED)
async def upload_file_multipart(
    file: UploadFile = File(...),
    project_id: Optional[str] = Form(None),
    linked_task_number: Optional[str] = Form(None),
    file_type: Optional[str] = Form(None),
    is_pinned: bool = Form(False),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Multipart document upload with real file system storage and strict security validation."""
    if not project_id or not str(project_id).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit project_id is required when uploading project files.",
        )
    target_project = await get_accessible_project_or_404(
        db,
        str(project_id).strip(),
        current_user,
    )
    await ensure_project_write_access(db, target_project, current_user, action_label="upload project files")
    target_project_id = target_project.id

    # Sanitize filename and prevent directory traversal
    safe_name = sanitize_filename(file.filename, default="uploaded_file.bin")

    # Extension validation
    ext = Path(safe_name).suffix.lower()
    if ext not in ALLOWED_FILE_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File extension '{ext}' is not permitted."
        )

    max_project_file_bytes = 50 * 1024 * 1024
    try:
        content = await read_upload_bytes(file, max_project_file_bytes)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_413_CONTENT_TOO_LARGE:
            raise HTTPException(status_code=400, detail="File size exceeds maximum allowed 50MB") from exc
        raise
    size_bytes = len(content)

    safe_id = str(uuid.uuid4())
    object_key = build_project_file_key(
        target_project.organization_id,
        target_project_id,
        safe_id,
        safe_name,
    )
    upload_mime = (file.content_type or "").strip() or "application/octet-stream"

    try:
        await storage_service.put_bytes(
            object_key,
            content,
            content_type=upload_mime,
            metadata={"org_id": target_project.organization_id, "project_id": target_project_id},
        )
    except StorageError as exc:
        raise exc.to_http_exception() from exc

    requested_type = (file_type or "").strip().lower()
    detected_type = requested_type if requested_type in ALLOWED_FILE_CATEGORIES else detect_file_type(safe_name)
    now = datetime.now(timezone.utc)

    new_file = ProjectFile(
        id=safe_id,
        project_id=target_project_id,
        uploader_id=current_user.id,
        name=safe_name,
        file_type=detected_type,
        size_bytes=size_bytes,
        file_url=build_file_download_url(safe_id),
        is_pinned=bool(is_pinned),
        linked_task_number=linked_task_number.strip() if linked_task_number and linked_task_number.strip() else None,
        created_at=now,
    )
    db.add(new_file)
    await db.flush()

    activity = ProjectActivity(
        project_id=target_project_id,
        actor_id=current_user.id,
        action="file_uploaded",
        category="files",
        target_type="file",
        target_id=new_file.id,
        target_title=new_file.name,
        details=f"File uploaded ({new_file.file_type})",
        created_at=now,
    )
    db.add(activity)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        try:
            await storage_service.delete(object_key)
        except Exception:
            pass
        raise

    res = await db.execute(
        select(ProjectFile)
        .options(selectinload(ProjectFile.uploader), selectinload(ProjectFile.project))
        .where(ProjectFile.id == new_file.id)
    )
    return res.scalars().first()


@router.get("/{file_id}/download")
async def download_file(
    file_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Download stored project file, ensuring tenant ownership and safe headers."""
    if not file_id or "/" in file_id or "\\" in file_id or ".." in file_id:
        raise HTTPException(status_code=400, detail="Invalid file identifier")

    res = await db.execute(
        select(ProjectFile)
        .options(selectinload(ProjectFile.project))
        .where(ProjectFile.id == file_id)
    )
    f = res.scalars().first()
    if not f or not f.project or not await is_project_accessible(db, f.project, current_user):
        raise HTTPException(status_code=404, detail="File not found")

    if _is_external_file_record(f):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="External link records cannot be downloaded from server storage.",
        )

    legacy_path = _resolve_stored_file_path(f)
    try:
        object_key = build_project_file_key(f.project.organization_id, f.project_id, f.id, f.name)
        obj = await storage_service.get_bytes(object_key, legacy_local_path=legacy_path)
    except StorageError as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="File content not found on storage") from exc
        raise exc.to_http_exception() from exc

    return build_binary_response(
        obj,
        filename=f.name,
        inline=False,
        media_type_override="application/octet-stream",
    )


@router.get("/{file_id}/preview")
async def preview_file(
    file_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Safe authenticated inline preview endpoint:
    - Enforces project & restricted-project authorization (404 when inaccessible)
    - Rejects external links (no server-side proxy/SSRF)
    - Allows only raster images, PDF, and plain-text UTF-8 readable formats with nosniff
    - Explicitly rejects SVG, HTML, executables, archives, and binary formats.
    """
    if not file_id or "/" in file_id or "\\" in file_id or ".." in file_id:
        raise HTTPException(status_code=400, detail="Invalid file identifier")

    res = await db.execute(
        select(ProjectFile)
        .options(selectinload(ProjectFile.project))
        .where(ProjectFile.id == file_id)
    )
    f = res.scalars().first()
    if not f or not f.project or not await is_project_accessible(db, f.project, current_user):
        raise HTTPException(status_code=404, detail="File not found")

    if _is_external_file_record(f):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "preview_not_supported", "message": "Inline preview is not available for external links."},
        )

    ext = Path(f.name or "").suffix.lower()
    if ext in SAFE_INLINE_IMAGE_MIME:
        media_type = SAFE_INLINE_IMAGE_MIME[ext]
    elif ext in SAFE_INLINE_PDF_EXTENSIONS:
        media_type = "application/pdf"
    elif ext in SAFE_INLINE_TEXT_EXTENSIONS:
        media_type = "text/plain; charset=utf-8"
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "preview_not_supported", "message": f"Inline preview is not supported for '{ext or 'this'}' files."},
        )

    legacy_path = _resolve_stored_file_path(f)
    try:
        object_key = build_project_file_key(f.project.organization_id, f.project_id, f.id, f.name)
        obj = await storage_service.get_bytes(
            object_key,
            legacy_local_path=legacy_path,
            default_content_type=media_type,
        )
    except StorageError as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail="File content not found on storage") from exc
        raise exc.to_http_exception() from exc

    return build_binary_response(
        obj,
        filename=f.name,
        inline=True,
        media_type_override=media_type,
    )


@router.post("", response_model=ProjectFileRead, status_code=status.HTTP_201_CREATED)
@router.post("/", response_model=ProjectFileRead, status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def create_project_file(
    file_in: ProjectFileCreate,
    project_id: str = Query(..., description="Project ID"),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Register external link / file metadata linked to an authorized project within tenant."""
    target_project = await get_accessible_project_or_404(
        db,
        project_id,
        current_user,
    )
    await ensure_project_write_access(db, target_project, current_user, action_label="register project files")

    safe_name = os.path.basename(file_in.name.strip()).replace("..", "")
    if not safe_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="File or link name cannot be empty.")

    validated_url = _validate_safe_external_file_url(file_in.file_url, safe_name)
    requested_type = (file_in.file_type or "document").strip().lower()
    safe_type = requested_type if requested_type in ALLOWED_FILE_CATEGORIES else "document"
    now = datetime.now(timezone.utc)
    new_file = ProjectFile(
        project_id=target_project.id,
        uploader_id=current_user.id,
        name=safe_name,
        file_type=safe_type,
        size_bytes=max(0, int(file_in.size_bytes or 0)),
        file_url=validated_url,
        is_pinned=bool(file_in.is_pinned),
        linked_task_number=file_in.linked_task_number.strip() if file_in.linked_task_number and file_in.linked_task_number.strip() else None,
        created_at=now,
    )
    db.add(new_file)
    await db.flush()

    activity = ProjectActivity(
        project_id=target_project.id,
        actor_id=current_user.id,
        action="file_uploaded",
        category="files",
        target_type="file",
        target_id=new_file.id,
        target_title=new_file.name,
        details=f"External link added ({new_file.file_type})" if _is_external_file_record(new_file) else f"File registered ({new_file.file_type})",
        created_at=now,
    )
    db.add(activity)
    await db.commit()

    res = await db.execute(
        select(ProjectFile)
        .options(selectinload(ProjectFile.uploader), selectinload(ProjectFile.project))
        .where(ProjectFile.id == new_file.id)
    )
    return res.scalars().first()


@router.patch("/{file_id}", response_model=ProjectFileRead)
async def update_project_file(
    file_id: str,
    file_in: ProjectFileUpdate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Update project file metadata (e.g. pin/unpin or linked deliverable) for authorized writers."""
    res = await db.execute(
        select(ProjectFile)
        .options(selectinload(ProjectFile.project))
        .where(ProjectFile.id == file_id)
    )
    f = res.scalars().first()
    if not f or not f.project or not await is_project_accessible(db, f.project, current_user):
        raise HTTPException(status_code=404, detail="File not found")

    await ensure_project_write_access(db, f.project, current_user, action_label="update project files")

    if file_in.is_pinned is not None:
        f.is_pinned = bool(file_in.is_pinned)
    if file_in.linked_task_number is not None:
        cleaned = file_in.linked_task_number.strip()
        f.linked_task_number = cleaned if cleaned else None

    await db.commit()
    res_out = await db.execute(
        select(ProjectFile)
        .options(selectinload(ProjectFile.uploader), selectinload(ProjectFile.project))
        .where(ProjectFile.id == f.id)
    )
    return res_out.scalars().first()


@router.delete("/{file_id}", status_code=status.HTTP_200_OK)
async def delete_project_file(
    file_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """Delete a project file."""
    res = await db.execute(
        select(ProjectFile)
        .options(selectinload(ProjectFile.project))
        .where(ProjectFile.id == file_id)
    )
    f = res.scalars().first()
    if not f or not f.project or not await is_project_accessible(db, f.project, current_user):
        raise HTTPException(status_code=404, detail="File not found")

    if not await can_delete_project_file(db, f.project, f.uploader_id, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only organization owners, authorized administrators, designated project leads, or non-viewer original uploaders can delete project files.",
        )

    org_id = f.project.organization_id
    proj_id = f.project_id
    file_name = f.name
    uploader_id = f.uploader_id
    is_external = _is_external_file_record(f)
    legacy_path = _resolve_stored_file_path(f) if not is_external else None
    object_key = None
    if not is_external:
        try:
            validate_storage_configuration()
            object_key = build_project_file_key(org_id, proj_id, f.id, file_name)
        except StorageError as exc:
            raise exc.to_http_exception() from exc

    db.add(
        AuditLog(
            organization_id=org_id,
            actor_id=current_user.id,
            action="project_file_deleted",
            details=json.dumps(
                {
                    "file_id": file_id,
                    "project_id": proj_id,
                    "name": file_name,
                    "uploader_id": uploader_id,
                }
            ),
        )
    )
    await db.delete(f)
    await db.commit()

    if not is_external and object_key:
        try:
            await storage_service.delete(object_key, legacy_local_path=legacy_path)
        except StorageError as exc:
            raise_post_commit_cleanup_failure("Project file", file_id, exc)

    return {"success": True, "message": f"File '{file_name}' deleted", "id": file_id}
