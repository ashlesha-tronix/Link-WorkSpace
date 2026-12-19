"""
Global pytest safety guard for backend/tests:
Ensures `.env` Brevo/OAuth/S3/DB credentials and shared Neon database URLs are
isolated and fail-closed in automated tests so no test ever dispatches real
outbound emails, mutates shared databases, or leaks credentials.
"""
import functools
import os
import subprocess

from alembic import command as alembic_command
import asyncpg
import pytest
import sqlalchemy as sa
import sqlalchemy.ext.asyncio as sa_asyncio

from backend.app.core.config import settings
from backend.app.services.email_service import email_service
from backend.app.services.google_oauth import google_oauth_service
from backend.app.services.storage_service import storage_service


def _is_safe_test_db_url(url: str | None) -> bool:
    if not url:
        return False
    lowered = str(url).strip().lower()
    if lowered.startswith("sqlite"):
        return True
    return ("localhost" in lowered or "127.0.0.1" in lowered) and bool(
        os.environ.get("ALEMBIC_TEST_SCHEMA")
    )


def _assert_safe_alembic_target(alembic_cfg) -> None:
    target_url = (
        os.environ.get("SYNC_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or (alembic_cfg.get_main_option("sqlalchemy.url") if alembic_cfg is not None else None)
    )
    if not _is_safe_test_db_url(target_url):
        raise RuntimeError(
            "Fail-closed test DB guard: alembic.command cannot run against a remote or shared database during tests."
        )


def _assert_safe_asyncpg_target(*args, **kwargs) -> None:
    dsn = kwargs.get("dsn") if "dsn" in kwargs else (args[0] if args else None)
    host = kwargs.get("host")
    if dsn is not None:
        if not _is_safe_test_db_url(str(dsn)):
            raise RuntimeError(
                "Fail-closed test DB guard: direct asyncpg connections to a remote or shared database are forbidden during tests."
            )
        return
    if host and str(host).strip().lower() in ("localhost", "127.0.0.1") and os.environ.get("ALEMBIC_TEST_SCHEMA"):
        return
    raise RuntimeError(
        "Fail-closed test DB guard: direct asyncpg connections require an explicitly isolated local test target."
    )


@pytest.fixture(autouse=True)
def _isolate_brevo_in_tests(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "DATABASE_URL_POOLED", None)
    monkeypatch.setattr(settings, "SLA_MONITOR_LOCK_DATABASE_URL", None)
    monkeypatch.setattr(settings, "PUBLIC_API_BASE_URL", None)
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", None)
    monkeypatch.setattr(settings, "BREVO_API_KEY", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_EMAIL", None)
    monkeypatch.setattr(settings, "BREVO_SENDER_NAME", "Live Workspace")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", None)
    monkeypatch.setattr(settings, "GOOGLE_REDIRECT_URI", None)
    monkeypatch.setattr(settings, "STORAGE_PROVIDER", "local")
    monkeypatch.setattr(settings, "AWS_ENDPOINT_URL_S3", None)
    monkeypatch.setattr(settings, "AWS_ACCESS_KEY_ID", None)
    monkeypatch.setattr(settings, "AWS_SECRET_ACCESS_KEY", None)
    monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "http://localhost:5173")

    for fn_name in ("upgrade", "downgrade", "stamp"):
        orig_fn = getattr(alembic_command, fn_name)

        @functools.wraps(orig_fn)
        def _guarded(config, *args, __orig=orig_fn, **kwargs):
            _assert_safe_alembic_target(config)
            return __orig(config, *args, **kwargs)

        monkeypatch.setattr(alembic_command, fn_name, _guarded)

    for fn_name in ("connect", "create_pool"):
        orig_asyncpg_fn = getattr(asyncpg, fn_name)

        @functools.wraps(orig_asyncpg_fn)
        def _guarded_asyncpg(*args, __orig=orig_asyncpg_fn, **kwargs):
            _assert_safe_asyncpg_target(*args, **kwargs)
            return __orig(*args, **kwargs)

        monkeypatch.setattr(asyncpg, fn_name, _guarded_asyncpg)

    orig_create_engine = sa.create_engine
    orig_create_async_engine = sa_asyncio.create_async_engine

    @functools.wraps(orig_create_engine)
    def _guarded_sync_engine(url, *args, **kwargs):
        if not _is_safe_test_db_url(str(url)):
            raise RuntimeError(
                "Fail-closed test DB guard: SQLAlchemy sync engines cannot target a remote or shared database during tests."
            )
        return orig_create_engine(url, *args, **kwargs)

    @functools.wraps(orig_create_async_engine)
    def _guarded_async_engine(url, *args, **kwargs):
        if not _is_safe_test_db_url(str(url)):
            raise RuntimeError(
                "Fail-closed test DB guard: SQLAlchemy async engines cannot target a remote or shared database during tests."
            )
        return orig_create_async_engine(url, *args, **kwargs)

    monkeypatch.setattr(sa, "create_engine", _guarded_sync_engine)
    monkeypatch.setattr(sa_asyncio, "create_async_engine", _guarded_async_engine)

    orig_subprocess_run = subprocess.run

    @functools.wraps(orig_subprocess_run)
    def _guarded_subprocess_run(cmd, *args, **kwargs):
        cmd_tokens = [str(c).lower() for c in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd).lower()]
        if any("alembic" in tok for tok in cmd_tokens):
            sub_env = kwargs.get("env") or {}
            target_url = sub_env.get("SYNC_DATABASE_URL") or sub_env.get("DATABASE_URL")
            if not _is_safe_test_db_url(target_url):
                raise RuntimeError(
                    "Fail-closed test DB guard: alembic subprocesses require an explicit isolated test database URL."
                )
        return orig_subprocess_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _guarded_subprocess_run)

    email_service.set_transport(None)
    google_oauth_service.set_transport(None)
    storage_service.set_s3_client(None)
    yield
    email_service.set_transport(None)
    google_oauth_service.set_transport(None)
    storage_service.set_s3_client(None)
