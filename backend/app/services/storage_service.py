"""
Centralized Persistent Object Storage Abstraction (S3-Compatible + Local Dev).

Security & Reliability Guarantees:
- S3-compatible provider powered by boto3 (`s3v4`, path-style addressing) with bounded timeouts
  and retries, wrapped in `asyncio.to_thread` so async FastAPI request handlers never block.
- Explicit `local` provider for local development under `UPLOAD_DIR`.
- NEVER silently falls back to local disk when an S3 operation fails (upload, delete, 5xx/timeout/403).
- Legacy local fallback on READ ONLY: when `STORAGE_PROVIDER=s3` and S3 explicitly returns NoSuchKey/404,
  an optional validated legacy local disk path may still be served for pre-migration files.
- Strict tenant-scoped key generation and path-traversal rejection; private objects only; never logs credentials.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

import boto3
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException, Response, status

from backend.app.core.config import settings

logger = logging.getLogger("api.storage")

_UNSAFE_KEY_RE = re.compile(r"[\x00-\x1f\x7f]")


class StorageError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 503):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code

    def to_http_exception(self) -> HTTPException:
        return HTTPException(
            status_code=self.status_code,
            detail={"code": self.code, "message": self.message},
        )


class StorageConfigurationError(StorageError):
    pass


class StorageUnavailableError(StorageError):
    pass


class StorageObjectNotFoundError(StorageError):
    def __init__(self, message: str = "Stored object not found."):
        super().__init__("storage_object_not_found", message, status_code=status.HTTP_404_NOT_FOUND)


@dataclass(frozen=True)
class StorageObjectInfo:
    key: str
    size_bytes: int
    content_type: str
    provider: str


@dataclass(frozen=True)
class StorageObjectData:
    key: str
    content: bytes
    size_bytes: int
    content_type: str
    provider: str
    is_legacy_local: bool = False


def sanitize_filename(raw_name: Optional[str], default: str = "file.bin") -> str:
    """Sanitize untrusted filenames strictly to a safe leaf basename."""
    base = os.path.basename((raw_name or "").replace("\\", "/").strip())
    cleaned = base.replace("..", "").replace("\x00", "").strip().strip(".")
    if not cleaned:
        return default
    return cleaned[:200]


def safe_header_filename(name: Optional[str]) -> str:
    """Produce a safe RFC-compliant ASCII/leaf filename for Content-Disposition headers."""
    cleaned = sanitize_filename(name, default="file").replace('"', "").replace("\r", "").replace("\n", "")
    return cleaned or "file"


def validate_object_key(key: str) -> str:
    """
    Validate and normalize an object key against path traversal, absolute paths,
    backslashes, query strings, and control characters.
    """
    if not key or not isinstance(key, str):
        raise StorageError("invalid_storage_key", "Storage key cannot be empty.", status_code=400)
    if "\\" in key or _UNSAFE_KEY_RE.search(key) or "?" in key or "#" in key:
        raise StorageError("invalid_storage_key", "Storage key contains forbidden characters.", status_code=400)
    normalized = key.strip("/")
    if not normalized or key.startswith("/"):
        raise StorageError("invalid_storage_key", "Storage key cannot start with '/' or be blank.", status_code=400)
    parts = normalized.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise StorageError("invalid_storage_key", "Storage key contains invalid path segments.", status_code=400)
    if len(normalized) > 512:
        raise StorageError("invalid_storage_key", "Storage key exceeds maximum allowed length.", status_code=400)
    return normalized


def _safe_id_part(val: str, label: str = "id") -> str:
    cleaned = (val or "").strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned or _UNSAFE_KEY_RE.search(cleaned):
        raise StorageError("invalid_storage_key", f"Invalid {label} component for storage key.", status_code=400)
    return cleaned


def build_project_file_key(org_id: str, project_id: str, file_id: str, safe_name: str) -> str:
    return validate_object_key(
        f"org/{_safe_id_part(org_id, 'org')}/projects/{_safe_id_part(project_id, 'project')}"
        f"/files/{_safe_id_part(file_id, 'file')}/{sanitize_filename(safe_name)}"
    )


def build_ticket_attachment_key(org_id: str, ticket_id: str, att_id: str, ext: str) -> str:
    clean_ext = ext if (ext and ext.startswith(".") and "/" not in ext and "\\" not in ext and ".." not in ext) else ""
    return validate_object_key(
        f"org/{_safe_id_part(org_id, 'org')}/tickets/{_safe_id_part(ticket_id, 'ticket')}"
        f"/attachments/{_safe_id_part(att_id, 'attachment')}{clean_ext}"
    )


def build_discussion_attachment_key(org_id: str, discussion_id: Optional[str], att_id: str, ext: str) -> str:
    clean_ext = ext if (ext and ext.startswith(".") and "/" not in ext and "\\" not in ext and ".." not in ext) else ""
    disc_seg = _safe_id_part(discussion_id, "discussion") if discussion_id else "pending"
    return validate_object_key(
        f"org/{_safe_id_part(org_id, 'org')}/discussions/{disc_seg}"
        f"/attachments/{_safe_id_part(att_id, 'attachment')}{clean_ext}"
    )


def build_task_attachment_key(org_id: str, project_id: str, task_id: str, att_id: str, safe_name: str) -> str:
    return validate_object_key(
        f"org/{_safe_id_part(org_id, 'org')}/projects/{_safe_id_part(project_id, 'project')}"
        f"/tasks/{_safe_id_part(task_id, 'task')}/attachments/{_safe_id_part(att_id, 'attachment')}"
        f"/{sanitize_filename(safe_name)}"
    )


def build_avatar_prefix(user_id: str) -> str:
    return validate_object_key(f"users/{_safe_id_part(user_id, 'user')}/avatars") + "/"


def build_avatar_key(user_id: str, filename: str) -> str:
    return validate_object_key(f"{build_avatar_prefix(user_id)}{sanitize_filename(filename)}")


def build_org_logo_prefix(org_id: str) -> str:
    return validate_object_key(f"org/{_safe_id_part(org_id, 'org')}/logo") + "/"


def build_org_logo_key(org_id: str, filename: str) -> str:
    return validate_object_key(f"{build_org_logo_prefix(org_id)}{sanitize_filename(filename)}")


SAFE_INLINE_IMAGE_MIME: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
SAFE_INLINE_PDF_EXTENSIONS = {".pdf"}
SAFE_INLINE_TEXT_EXTENSIONS = {".txt", ".md", ".json", ".yaml", ".yml", ".csv", ".sql", ".log"}


def resolve_safe_inline_preview_media_type(filename: Optional[str]) -> Optional[str]:
    """
    Return safe Content-Type for inline preview (raster images, PDF, plain UTF-8 text),
    or None for SVG, HTML, executables, archives, and binary documents.
    """
    ext = Path(filename or "").suffix.lower()
    if ext in SAFE_INLINE_IMAGE_MIME:
        return SAFE_INLINE_IMAGE_MIME[ext]
    if ext in SAFE_INLINE_PDF_EXTENSIONS:
        return "application/pdf"
    if ext in SAFE_INLINE_TEXT_EXTENSIONS:
        return "text/plain; charset=utf-8"
    return None


def is_valid_task_storage_key(clean_key: str, org_id: Optional[str], task_id: str) -> bool:
    """Validate that a task attachment storage key belongs strictly to the target org and task."""
    if not clean_key or not task_id:
        return False
    if org_id and clean_key.startswith(f"org/{org_id}/") and f"/tasks/{task_id}/attachments/" in clean_key:
        return True
    if clean_key.startswith(f"tasks/{task_id}/"):
        return True
    return False


def validate_storage_configuration() -> None:
    """Verify configured storage provider settings without exposing credentials."""
    provider = (settings.STORAGE_PROVIDER or "local").strip().lower()
    if provider == "local":
        return
    if provider != "s3":
        raise StorageConfigurationError(
            "storage_configuration_invalid",
            "Configured STORAGE_PROVIDER is unsupported.",
            status_code=503,
        )
    if not (
        settings.AWS_ENDPOINT_URL_S3
        and settings.AWS_ACCESS_KEY_ID
        and settings.AWS_SECRET_ACCESS_KEY
        and settings.S3_BUCKET
    ):
        raise StorageConfigurationError(
            "storage_not_configured",
            "Object storage is enabled but S3 connection settings are incomplete.",
            status_code=503,
        )


def _is_not_found_client_error(exc: ClientError) -> bool:
    code = str(exc.response.get("Error", {}).get("Code", "") or "").strip()
    http_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in ("404", "NoSuchKey", "NotFound", "NoSuchBucket") or http_code == 404


def _translate_s3_client_error(exc: Exception, op_name: str) -> StorageError:
    if isinstance(exc, ClientError):
        if _is_not_found_client_error(exc):
            return StorageObjectNotFoundError()
        err_code = str(exc.response.get("Error", {}).get("Code", "") or "ClientError")
        http_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        logger.warning("S3 %s failed safely: error_code=%s http=%s", op_name, err_code, http_code)
        return StorageUnavailableError(
            "storage_provider_error",
            "Object storage service returned an error. Please retry.",
            status_code=503,
        )
    if isinstance(exc, BotoCoreError):
        logger.warning("S3 %s connectivity/SDK error: type=%s", op_name, type(exc).__name__)
        return StorageUnavailableError(
            "storage_provider_unavailable",
            "Object storage service is temporarily unreachable. Please retry.",
            status_code=503,
        )
    logger.warning("S3 %s unexpected error: type=%s", op_name, type(exc).__name__)
    return StorageUnavailableError(
        "storage_provider_unavailable",
        "Object storage operation could not be completed.",
        status_code=503,
    )


def _media_type_from_key(key: str, default: str = "application/octet-stream") -> str:
    ext = os.path.splitext(key)[1].lower()
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".pdf": "application/pdf",
        ".txt": "text/plain; charset=utf-8",
        ".log": "text/plain; charset=utf-8",
        ".csv": "text/csv; charset=utf-8",
        ".json": "application/json",
    }.get(ext, default)


def build_binary_response(
    obj: StorageObjectData,
    *,
    filename: Optional[str] = None,
    inline: bool = False,
    media_type_override: Optional[str] = None,
    cache_control: Optional[str] = None,
) -> Response:
    """Build standardized authenticated binary response with nosniff and safe disposition."""
    safe_name = safe_header_filename(filename or os.path.basename(obj.key))
    disposition = f'inline; filename="{safe_name}"' if inline else f'attachment; filename="{safe_name}"'
    headers = {
        "Content-Disposition": disposition,
        "X-Content-Type-Options": "nosniff",
    }
    if cache_control:
        headers["Cache-Control"] = cache_control
    media_type = media_type_override or obj.content_type or "application/octet-stream"
    return Response(content=obj.content, media_type=media_type, headers=headers)


class StorageService:
    """
    Unified async storage facade supporting:
    - S3-compatible provider via boto3 (`STORAGE_PROVIDER=s3`)
    - Local disk provider (`STORAGE_PROVIDER=local`)
    - Strict failure semantics (never falls back to local disk on S3 failures)
    - Controlled read-only legacy local lookup strictly when S3 reports object not found (404)
    """

    def __init__(self) -> None:
        self._custom_s3_client: Optional[Any] = None
        self._cached_s3_client: Optional[Any] = None
        self._cached_client_sig: Optional[tuple] = None

    def set_s3_client(self, client: Optional[Any]) -> None:
        """Inject mock S3 client in tests or reset cached boto3 client."""
        self._custom_s3_client = client
        self._cached_s3_client = None
        self._cached_client_sig = None

    @property
    def active_provider(self) -> str:
        return (settings.STORAGE_PROVIDER or "local").strip().lower()

    def _get_s3_client(self) -> Any:
        if self._custom_s3_client is not None:
            return self._custom_s3_client

        validate_storage_configuration()
        sig = (
            settings.AWS_ENDPOINT_URL_S3,
            settings.AWS_REGION,
            settings.S3_BUCKET,
            settings.S3_CONNECT_TIMEOUT_SECONDS,
            settings.S3_READ_TIMEOUT_SECONDS,
            settings.S3_MAX_RETRIES,
            settings.AWS_ACCESS_KEY_ID,
            settings.AWS_SECRET_ACCESS_KEY,
        )
        if self._cached_s3_client is not None and self._cached_client_sig == sig:
            return self._cached_s3_client

        cfg = BotocoreConfig(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=float(settings.S3_CONNECT_TIMEOUT_SECONDS),
            read_timeout=float(settings.S3_READ_TIMEOUT_SECONDS),
            retries={"max_attempts": max(1, int(settings.S3_MAX_RETRIES) + 1), "mode": "standard"},
        )
        client = boto3.client(
            "s3",
            endpoint_url=settings.AWS_ENDPOINT_URL_S3,
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
            region_name=settings.AWS_REGION,
            config=cfg,
        )
        self._cached_s3_client = client
        self._cached_client_sig = sig
        return client

    def _local_root(self) -> Path:
        root = Path(os.path.abspath(settings.UPLOAD_DIR or "./uploads")).resolve()
        return root

    def _resolve_local_key_path(self, clean_key: str) -> Path:
        root = self._local_root()
        target = (root / clean_key).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise StorageError("invalid_storage_key", "Local storage path escaped root.", status_code=400) from exc
        return target

    @staticmethod
    def _is_safe_legacy_path(legacy_local_path: Optional[str]) -> Optional[Path]:
        if not legacy_local_path or not isinstance(legacy_local_path, str):
            return None
        allowed_roots = [
            Path(os.path.abspath(settings.UPLOAD_DIR or "./uploads")).resolve(),
            Path(os.path.abspath(getattr(settings, "ATTACHMENT_UPLOAD_DIR", "") or "./uploads/ticket_attachments")).resolve(),
        ]
        candidate = Path(os.path.abspath(legacy_local_path)).resolve()
        for root in allowed_roots:
            try:
                candidate.relative_to(root)
                return candidate
            except ValueError:
                continue
        return None

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Optional[Dict[str, str]] = None,
    ) -> StorageObjectInfo:
        clean_key = validate_object_key(key)
        provider = self.active_provider

        if provider == "s3":
            client = self._get_s3_client()
            bucket = settings.S3_BUCKET
            put_kwargs: Dict[str, Any] = {
                "Bucket": bucket,
                "Key": clean_key,
                "Body": data,
                "ContentType": content_type or "application/octet-stream",
            }
            if metadata:
                put_kwargs["Metadata"] = {str(k): str(v) for k, v in metadata.items() if v is not None}

            def _do_put():
                client.put_object(**put_kwargs)

            try:
                await asyncio.to_thread(_do_put)
            except Exception as exc:
                raise _translate_s3_client_error(exc, "put_object") from exc

            return StorageObjectInfo(
                key=clean_key,
                size_bytes=len(data),
                content_type=content_type or "application/octet-stream",
                provider="s3",
            )

        target = self._resolve_local_key_path(clean_key)

        def _write_local():
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as f_out:
                f_out.write(data)

        await asyncio.to_thread(_write_local)
        return StorageObjectInfo(
            key=clean_key,
            size_bytes=len(data),
            content_type=content_type or "application/octet-stream",
            provider="local",
        )

    async def _read_legacy_if_present(
        self,
        key: str,
        legacy_local_path: Optional[str],
        default_content_type: Optional[str] = None,
    ) -> Optional[StorageObjectData]:
        safe_legacy = self._is_safe_legacy_path(legacy_local_path)
        if not safe_legacy:
            return None

        def _read():
            if not safe_legacy.exists() or not safe_legacy.is_file():
                return None
            with open(safe_legacy, "rb") as f_in:
                return f_in.read()

        content = await asyncio.to_thread(_read)
        if content is None:
            return None
        return StorageObjectData(
            key=key,
            content=content,
            size_bytes=len(content),
            content_type=default_content_type or _media_type_from_key(str(safe_legacy)),
            provider="local",
            is_legacy_local=True,
        )

    async def get_bytes(
        self,
        key: str,
        *,
        legacy_local_path: Optional[str] = None,
        default_content_type: Optional[str] = None,
    ) -> StorageObjectData:
        clean_key = validate_object_key(key)
        provider = self.active_provider

        if provider == "s3":
            client = self._get_s3_client()
            bucket = settings.S3_BUCKET

            def _do_get():
                resp = client.get_object(Bucket=bucket, Key=clean_key)
                body = resp["Body"]
                try:
                    raw = body.read()
                finally:
                    if hasattr(body, "close"):
                        body.close()
                return raw, resp.get("ContentType")

            try:
                raw, ctype = await asyncio.to_thread(_do_get)
                return StorageObjectData(
                    key=clean_key,
                    content=raw,
                    size_bytes=len(raw),
                    content_type=ctype or default_content_type or _media_type_from_key(clean_key),
                    provider="s3",
                )
            except Exception as exc:
                translated = _translate_s3_client_error(exc, "get_object")
                if isinstance(translated, StorageObjectNotFoundError):
                    legacy_obj = await self._read_legacy_if_present(
                        clean_key, legacy_local_path, default_content_type
                    )
                    if legacy_obj is not None:
                        return legacy_obj
                raise translated from exc

        local_path = self._resolve_local_key_path(clean_key)

        def _read_local():
            if not local_path.exists() or not local_path.is_file():
                return None
            with open(local_path, "rb") as f_in:
                return f_in.read()

        raw = await asyncio.to_thread(_read_local)
        if raw is not None:
            return StorageObjectData(
                key=clean_key,
                content=raw,
                size_bytes=len(raw),
                content_type=default_content_type or _media_type_from_key(clean_key),
                provider="local",
            )

        legacy_obj = await self._read_legacy_if_present(clean_key, legacy_local_path, default_content_type)
        if legacy_obj is not None:
            return legacy_obj
        raise StorageObjectNotFoundError()

    async def head(
        self,
        key: str,
        *,
        legacy_local_path: Optional[str] = None,
    ) -> Optional[StorageObjectInfo]:
        clean_key = validate_object_key(key)
        provider = self.active_provider

        if provider == "s3":
            client = self._get_s3_client()
            bucket = settings.S3_BUCKET

            def _do_head():
                return client.head_object(Bucket=bucket, Key=clean_key)

            try:
                resp = await asyncio.to_thread(_do_head)
                return StorageObjectInfo(
                    key=clean_key,
                    size_bytes=int(resp.get("ContentLength", 0) or 0),
                    content_type=resp.get("ContentType") or _media_type_from_key(clean_key),
                    provider="s3",
                )
            except Exception as exc:
                translated = _translate_s3_client_error(exc, "head_object")
                if isinstance(translated, StorageObjectNotFoundError):
                    safe_legacy = self._is_safe_legacy_path(legacy_local_path)
                    if safe_legacy and safe_legacy.exists() and safe_legacy.is_file():
                        return StorageObjectInfo(
                            key=clean_key,
                            size_bytes=safe_legacy.stat().st_size,
                            content_type=_media_type_from_key(str(safe_legacy)),
                            provider="local",
                        )
                    return None
                raise translated from exc

        local_path = self._resolve_local_key_path(clean_key)
        if local_path.exists() and local_path.is_file():
            return StorageObjectInfo(
                key=clean_key,
                size_bytes=local_path.stat().st_size,
                content_type=_media_type_from_key(clean_key),
                provider="local",
            )
        safe_legacy = self._is_safe_legacy_path(legacy_local_path)
        if safe_legacy and safe_legacy.exists() and safe_legacy.is_file():
            return StorageObjectInfo(
                key=clean_key,
                size_bytes=safe_legacy.stat().st_size,
                content_type=_media_type_from_key(str(safe_legacy)),
                provider="local",
            )
        return None

    async def delete(
        self,
        key: Optional[str],
        *,
        legacy_local_path: Optional[str] = None,
    ) -> None:
        if key:
            clean_key = validate_object_key(key)
            if self.active_provider == "s3":
                client = self._get_s3_client()
                bucket = settings.S3_BUCKET

                def _do_del():
                    client.delete_object(Bucket=bucket, Key=clean_key)

                try:
                    await asyncio.to_thread(_do_del)
                except Exception as exc:
                    translated = _translate_s3_client_error(exc, "delete_object")
                    if not isinstance(translated, StorageObjectNotFoundError):
                        raise translated from exc
            else:
                local_path = self._resolve_local_key_path(clean_key)
                if local_path.exists() and local_path.is_file():
                    try:
                        local_path.unlink()
                    except OSError:
                        pass

        safe_legacy = self._is_safe_legacy_path(legacy_local_path)
        if safe_legacy and safe_legacy.exists() and safe_legacy.is_file():
            try:
                safe_legacy.unlink()
            except OSError:
                pass

    async def list_keys(self, prefix: str) -> List[str]:
        clean_prefix = validate_object_key(prefix.rstrip("/")) + "/"
        if self.active_provider == "s3":
            client = self._get_s3_client()
            bucket = settings.S3_BUCKET

            def _do_list():
                keys: List[str] = []
                token: Optional[str] = None
                while True:
                    kw: Dict[str, Any] = {"Bucket": bucket, "Prefix": clean_prefix, "MaxKeys": 200}
                    if token:
                        kw["ContinuationToken"] = token
                    resp = client.list_objects_v2(**kw)
                    for item in resp.get("Contents", []) or []:
                        if item.get("Key"):
                            keys.append(str(item["Key"]))
                    if not resp.get("IsTruncated"):
                        break
                    token = resp.get("NextContinuationToken")
                return keys

            try:
                return await asyncio.to_thread(_do_list)
            except Exception as exc:
                raise _translate_s3_client_error(exc, "list_objects_v2") from exc

        local_dir = self._resolve_local_key_path(clean_prefix.rstrip("/"))
        if not local_dir.exists() or not local_dir.is_dir():
            return []
        root = self._local_root()
        found: List[str] = []
        for entry in sorted(local_dir.iterdir()):
            if entry.is_file():
                found.append(entry.resolve().relative_to(root).as_posix())
        return found

    async def delete_prefix(
        self,
        prefix: str,
        *,
        exclude_key: Optional[str] = None,
        legacy_dir: Optional[str] = None,
        legacy_prefix: Optional[str] = None,
    ) -> None:
        try:
            keys = await self.list_keys(prefix)
            clean_exclude = validate_object_key(exclude_key) if exclude_key else None
            for k in keys:
                if clean_exclude and k == clean_exclude:
                    continue
                await self.delete(k)
        finally:
            if legacy_dir and legacy_prefix and os.path.isdir(legacy_dir):
                abs_dir = os.path.abspath(legacy_dir)
                for fname in os.listdir(abs_dir):
                    if fname.startswith(legacy_prefix):
                        cand = os.path.join(abs_dir, fname)
                        if os.path.isfile(cand):
                            try:
                                os.remove(cand)
                            except OSError:
                                pass

    async def get_latest_by_prefix(
        self,
        prefix: str,
        *,
        legacy_dir: Optional[str] = None,
        legacy_prefix: Optional[str] = None,
    ) -> Optional[StorageObjectData]:
        keys = await self.list_keys(prefix)
        if keys:
            target_key = sorted(keys)[-1]
            return await self.get_bytes(target_key)

        if legacy_dir and legacy_prefix and os.path.isdir(legacy_dir):
            abs_dir = os.path.abspath(legacy_dir)
            matches = sorted(f for f in os.listdir(abs_dir) if f.startswith(legacy_prefix))
            for fname in reversed(matches):
                cand = os.path.join(abs_dir, fname)
                legacy_obj = await self._read_legacy_if_present(
                    f"{prefix}{fname}",
                    cand,
                )
                if legacy_obj is not None:
                    return legacy_obj
        return None

    async def generate_presigned_download_url(
        self,
        key: str,
        *,
        filename: Optional[str] = None,
        inline: bool = False,
        expires_in: Optional[int] = None,
    ) -> Optional[str]:
        if self.active_provider != "s3":
            return None
        clean_key = validate_object_key(key)
        client = self._get_s3_client()
        ttl = max(60, min(3600, int(expires_in or settings.S3_PRESIGNED_URL_TTL_SECONDS)))
        params: Dict[str, Any] = {"Bucket": settings.S3_BUCKET, "Key": clean_key}
        if filename:
            safe_name = safe_header_filename(filename)
            disp = f'inline; filename="{safe_name}"' if inline else f'attachment; filename="{safe_name}"'
            params["ResponseContentDisposition"] = disp

        def _do_sign():
            return client.generate_presigned_url(
                ClientMethod="get_object",
                Params=params,
                ExpiresIn=ttl,
            )

        try:
            return await asyncio.to_thread(_do_sign)
        except Exception as exc:
            raise _translate_s3_client_error(exc, "generate_presigned_url") from exc


async def read_upload_bytes(upload_file: Any, max_size_bytes: int) -> bytes:
    """
    Read an UploadFile in bounded 64 KB chunks into memory while enforcing max_size_bytes,
    closing the upload handle unconditionally and returning 413 if limit is exceeded.
    """
    chunks: List[bytes] = []
    total_bytes = 0
    chunk_size = 64 * 1024
    try:
        while True:
            chunk = await upload_file.read(chunk_size)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_size_bytes:
                max_mb = max_size_bytes / (1024 * 1024)
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail={
                        "code": "file_too_large",
                        "message": f"File exceeds maximum allowed upload size of {max_mb:.0f} MB.",
                    },
                )
            chunks.append(chunk)
    finally:
        await upload_file.close()
    return b"".join(chunks)


def raise_post_commit_cleanup_failure(
    resource_label: str,
    resource_id: str,
    exc: StorageError,
) -> None:
    """Log and report post-commit object cleanup failure explicitly without rolling back DB state."""
    logger.error(
        "Post-commit storage cleanup failed for %s (%s): code=%s status=%s",
        resource_label,
        resource_id,
        exc.code,
        exc.status_code,
    )
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "code": "storage_cleanup_failed",
            "db_committed": True,
            "message": f"{resource_label} was removed in the database, but storage cleanup failed ({exc.code}).",
        },
    ) from exc


storage_service = StorageService()
