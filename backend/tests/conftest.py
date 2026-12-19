"""
Global pytest safety guard for backend/tests:
Ensures `.env` Brevo/OAuth/S3/DB credentials and shared Neon database URLs are
isolated and fail-closed in automated tests so no test ever dispatches real
outbound emails, mutates shared databases, or leaks credentials.
"""
import functools
import os

from alembic import command as alembic_command
import pytest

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


@pytest.fixture(autouse=True)
def _isolate_brevo_in_tests(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(settings, "DATABASE_URL_POOLED", None)
    monkeypatch.setattr(settings, "SLA_MONITOR_LOCK_DATABASE_URL", None)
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

    email_service.set_transport(None)
    google_oauth_service.set_transport(None)
    storage_service.set_s3_client(None)
    yield
    email_service.set_transport(None)
    google_oauth_service.set_transport(None)
    storage_service.set_s3_client(None)
