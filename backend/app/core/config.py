from datetime import date
import re
from typing import List, Optional, Union
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from email_validator import EmailNotValidError, validate_email as _validate_email_addr
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    ENVIRONMENT: str = "production"
    PROJECT_NAME: str = "Live Workspace SaaS API"
    DEBUG: bool = False

    HOST: str = "0.0.0.0"
    PORT: int = 8000
    API_V1_PREFIX: str = "/api/v1"
    PUBLIC_API_BASE_URL: Optional[str] = None
    FRONTEND_BASE_URL: Optional[str] = None

    # Brevo Transactional Email
    BREVO_API_KEY: Optional[str] = None
    BREVO_SENDER_EMAIL: Optional[str] = None
    BREVO_SENDER_NAME: str = "Live Workspace"
    BREVO_API_BASE_URL: Optional[str] = "https://api.brevo.com/v3"
    BREVO_TIMEOUT_SECONDS: float = 10.0
    BREVO_MAX_RETRIES: int = 1
    SUPPORT_EMAIL: Optional[str] = None

    # Google OAuth 2.0 / OpenID Connect
    GOOGLE_CLIENT_ID: Optional[str] = None
    GOOGLE_CLIENT_SECRET: Optional[str] = None
    GOOGLE_REDIRECT_URI: Optional[str] = None
    GOOGLE_OAUTH_TIMEOUT_SECONDS: float = 10.0
    GOOGLE_AUTH_URL: str = "https://accounts.google.com/o/oauth2/v2/auth"
    GOOGLE_TOKEN_URL: str = "https://oauth2.googleapis.com/token"
    GOOGLE_JWKS_URL: str = "https://www.googleapis.com/oauth2/v3/certs"

    # Security
    SECRET_KEY: str = "default_secret_key_change_in_production"
    JWT_SECRET: str = "default_jwt_secret_change_in_production"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Cookie & CSRF Authentication
    AUTH_COOKIE_ACCESS_NAME: str = "lw_access_token"
    AUTH_COOKIE_REFRESH_NAME: str = "lw_refresh_token"
    AUTH_COOKIE_CSRF_NAME: str = "lw_csrf_token"
    AUTH_COOKIE_SAMESITE: str = "lax"
    AUTH_COOKIE_SECURE: Optional[bool] = None
    AUTH_COOKIE_DOMAIN: Optional[str] = None

    # Feature / Rollout Controls
    MANUAL_INVITATION_LINKS_ENABLED: bool = False
    LEGACY_MEMBERSHIP_FALLBACK_ENABLED: bool = False

    # Organization Onboarding
    REQUIRE_EMAIL_VERIFICATION: bool = True

    # Legal Policies & User Acceptance (ENH-002)
    LEGAL_COMPANY_NAME: Optional[str] = None
    LEGAL_EFFECTIVE_DATE: Optional[str] = None
    LEGAL_GOVERNING_LAW: Optional[str] = None
    LEGAL_JURISDICTION: Optional[str] = None
    LEGAL_SUPPORT_EMAIL: Optional[str] = None
    LEGAL_PRIVACY_EMAIL: Optional[str] = None

    # Database (Neon PostgreSQL / Hosted PostgreSQL)
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/live_workspace"
    DATABASE_URL_POOLED: Optional[str] = None
    SYNC_DATABASE_URL: Optional[str] = None

    # S3 Object Storage (Neon S3 Compatible)
    STORAGE_PROVIDER: str = "local"  # "s3" or "local"
    AWS_ENDPOINT_URL_S3: Optional[str] = None
    AWS_ACCESS_KEY_ID: Optional[str] = None
    AWS_SECRET_ACCESS_KEY: Optional[str] = None
    AWS_REGION: str = "ap-southeast-1"
    S3_BUCKET: str = "uploads"
    S3_CONNECT_TIMEOUT_SECONDS: float = 5.0
    S3_READ_TIMEOUT_SECONDS: float = 20.0
    S3_MAX_RETRIES: int = 2
    S3_PRESIGNED_URL_TTL_SECONDS: int = 300
    UPLOAD_DIR: str = "./uploads"
    MAX_ATTACHMENT_SIZE_BYTES: int = 25 * 1024 * 1024  # 25 MB

    # Ticket Attachments & Limits
    ATTACHMENT_ALLOWED_EXTENSIONS: List[str] = [
        ".png", ".jpg", ".jpeg", ".webp", ".gif",
        ".pdf",
        ".txt", ".log", ".csv", ".json",
    ]
    ATTACHMENT_MAX_FILE_SIZE_BYTES: int = 10 * 1024 * 1024  # 10 MB per file
    ATTACHMENT_MAX_FILES_PER_COMMENT: int = 5               # 5 files per comment
    ATTACHMENT_MAX_FILES_PER_TICKET: int = 50               # per-ticket file count limit
    ATTACHMENT_RATE_LIMIT_PER_MINUTE: int = 30              # rate limit uploads per user/min
    ATTACHMENT_UPLOAD_DIR: str = "./uploads/ticket_attachments"

    # Ticket Acknowledgment
    TICKET_ACK_DEFAULT_MINUTES: Optional[int] = None

    # Automatic SLA Background Processing (Batch 12)
    # Disabled by default so development/test backends sharing Neon never emit background SLA writes unless explicitly enabled.
    SLA_BACKGROUND_MONITOR_ENABLED: bool = False
    SLA_MONITOR_INTERVAL_SECONDS: int = 60
    SLA_MONITOR_INITIAL_DELAY_SECONDS: float = 5.0
    SLA_MONITOR_BATCH_SIZE: int = 200
    SLA_MONITOR_MAX_BATCHES: int = 50
    SLA_MONITOR_ADVISORY_LOCK_ENABLED: bool = True
    SLA_MONITOR_LOCK_DATABASE_URL: Optional[str] = None
    SLA_MONITOR_LOCK_TIMEOUT_SECONDS: float = 5.0

    # Realtime / Subscriptions
    NEON_REALTIME_URL: Optional[str] = None
    NEON_REALTIME_SECRET: Optional[str] = None
    NEON_AUTH_BASE_URL: Optional[str] = None

    # CORS & Trusted Proxies
    BACKEND_CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]
    TRUSTED_PROXY_IPS: List[str] = []

    @field_validator("PUBLIC_API_BASE_URL", "FRONTEND_BASE_URL", "BREVO_API_BASE_URL", "GOOGLE_REDIRECT_URI", "AWS_ENDPOINT_URL_S3", mode="before")
    @classmethod
    def assemble_public_api_base_url(cls, v: Optional[str]) -> Optional[str]:
        if not v:
            return None
        cleaned = str(v).strip().strip('"').strip("'").rstrip("/")
        return cleaned if cleaned else None

    @field_validator(
        "BREVO_API_KEY",
        "BREVO_SENDER_EMAIL",
        "SUPPORT_EMAIL",
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "LEGAL_COMPANY_NAME",
        "LEGAL_EFFECTIVE_DATE",
        "LEGAL_GOVERNING_LAW",
        "LEGAL_JURISDICTION",
        "LEGAL_SUPPORT_EMAIL",
        "LEGAL_PRIVACY_EMAIL",
        mode="before",
    )
    @classmethod
    def strip_optional_brevo_str(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = str(v).strip()
        if (cleaned.startswith('"') and cleaned.endswith('"')) or (
            cleaned.startswith("'") and cleaned.endswith("'")
        ):
            cleaned = cleaned[1:-1].strip()
        return cleaned if cleaned else None

    @field_validator("BREVO_SENDER_NAME", mode="before")
    @classmethod
    def strip_brevo_sender_name(cls, v: Optional[str]) -> str:
        if v is None:
            return "Live Workspace"
        cleaned = str(v).strip()
        if (cleaned.startswith('"') and cleaned.endswith('"')) or (
            cleaned.startswith("'") and cleaned.endswith("'")
        ):
            cleaned = cleaned[1:-1].strip()
        return cleaned if cleaned else "Live Workspace"

    @field_validator("BACKEND_CORS_ORIGINS", "ATTACHMENT_ALLOWED_EXTENSIONS", "TRUSTED_PROXY_IPS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str) and not v.startswith("["):
            return [i.strip() for i in v.split(",") if i.strip()]
        return v

    @field_validator("DATABASE_URL", "DATABASE_URL_POOLED", "SLA_MONITOR_LOCK_DATABASE_URL", mode="before")
    @classmethod
    def assemble_async_db_url(cls, v: Optional[str]) -> Optional[str]:
        if not v:
            return v
        url = v.strip().strip('"').strip("'")
        if url.startswith("postgres://"):
            url = "postgresql+asyncpg://" + url[len("postgres://"):]
        elif url.startswith("postgresql://"):
            url = "postgresql+asyncpg://" + url[len("postgresql://"):]
        elif url.startswith("sqlite:///"):
            url = "sqlite+aiosqlite:///" + url[len("sqlite:///"):]

        # For asyncpg, normalize ssl parameter and strip channel_binding safely without breaking '?'
        if "?" in url:
            parts = urlsplit(url)
            kept_params = []
            has_ssl = any(k.lower() == "ssl" for k, _ in parse_qsl(parts.query, keep_blank_values=True))
            for k, val in parse_qsl(parts.query, keep_blank_values=True):
                kl = k.lower()
                if kl == "channel_binding":
                    continue
                if kl == "sslmode" and not has_ssl:
                    kept_params.append(("ssl", val))
                    has_ssl = True
                    continue
                kept_params.append((k, val))
            new_query = urlencode(kept_params)
            url = urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
        return url

    @field_validator("SYNC_DATABASE_URL", mode="before")
    @classmethod
    def assemble_sync_db_url(cls, v: Optional[str]) -> Optional[str]:
        if not v:
            return None
        url = v.strip().strip('"').strip("'")
        if url.startswith("postgresql+asyncpg://"):
            url = "postgresql+psycopg2://" + url[len("postgresql+asyncpg://"):]
        elif url.startswith("postgres://"):
            url = "postgresql+psycopg2://" + url[len("postgres://"):]
        elif url.startswith("postgresql://") and not url.startswith("postgresql+psycopg2://"):
            url = "postgresql+psycopg2://" + url[len("postgresql://"):]
        return url

    @model_validator(mode="after")
    def derive_database_urls(self) -> "Settings":
        """Automatically derives SYNC_DATABASE_URL and DATABASE_URL_POOLED from a single DATABASE_URL."""
        if not self.SYNC_DATABASE_URL and self.DATABASE_URL:
            raw = self.DATABASE_URL
            if raw.startswith("postgresql+asyncpg://"):
                sync_url = "postgresql+psycopg2://" + raw[len("postgresql+asyncpg://"):]
            elif raw.startswith("postgres://"):
                sync_url = "postgresql+psycopg2://" + raw[len("postgres://"):]
            elif raw.startswith("postgresql://") and not raw.startswith("postgresql+psycopg2://"):
                sync_url = "postgresql+psycopg2://" + raw[len("postgresql://"):]
            elif raw.startswith("sqlite+aiosqlite:///"):
                sync_url = "sqlite:///" + raw[len("sqlite+aiosqlite:///"):]
            else:
                sync_url = raw

            # Normalize SSL for psycopg2: replace ssl=require with sslmode=require
            if "ssl=require" in sync_url and "sslmode=require" not in sync_url:
                sync_url = sync_url.replace("ssl=require", "sslmode=require")
            self.SYNC_DATABASE_URL = sync_url

        if not (self.DATABASE_URL_POOLED or "").strip():
            self.DATABASE_URL_POOLED = self.DATABASE_URL

        return self

    @property
    def normalized_environment(self) -> str:
        env = (self.ENVIRONMENT or "").strip().lower()
        return env if env else "production"

    @property
    def is_explicit_dev_or_test(self) -> bool:
        return self.normalized_environment in ("development", "dev", "local", "testing", "test")

    @property
    def is_testing(self) -> bool:
        return self.normalized_environment in ("testing", "test")

    @property
    def is_production(self) -> bool:
        return not self.is_explicit_dev_or_test

    @property
    def cookie_secure(self) -> bool:
        if self.AUTH_COOKIE_SECURE is not None:
            return bool(self.AUTH_COOKIE_SECURE)
        return self.is_production

    @model_validator(mode="after")
    def validate_security_configuration(self) -> "Settings":
        """
        Fail-safe security validation:
        Reject empty, placeholder, default, or weak SECRET_KEY / JWT_SECRET outside
        explicitly configured development or testing environments.
        Never logs or embeds secret values in error messages.
        """
        if self.ACCESS_TOKEN_EXPIRE_MINUTES <= 0:
            raise ValueError("ACCESS_TOKEN_EXPIRE_MINUTES must be positive.")
        if self.ACCESS_TOKEN_EXPIRE_MINUTES > 15:
            self.ACCESS_TOKEN_EXPIRE_MINUTES = 15
        if self.REFRESH_TOKEN_EXPIRE_DAYS <= 0:
            raise ValueError("REFRESH_TOKEN_EXPIRE_DAYS must be positive.")
        if self.REFRESH_TOKEN_EXPIRE_DAYS > 7:
            self.REFRESH_TOKEN_EXPIRE_DAYS = 7

        if self.SLA_MONITOR_INTERVAL_SECONDS < 5:
            self.SLA_MONITOR_INTERVAL_SECONDS = 5
        if self.SLA_MONITOR_INITIAL_DELAY_SECONDS < 0:
            self.SLA_MONITOR_INITIAL_DELAY_SECONDS = 0.0
        if self.SLA_MONITOR_BATCH_SIZE < 1:
            self.SLA_MONITOR_BATCH_SIZE = 1
        elif self.SLA_MONITOR_BATCH_SIZE > 500:
            self.SLA_MONITOR_BATCH_SIZE = 500
        if self.SLA_MONITOR_MAX_BATCHES < 1:
            self.SLA_MONITOR_MAX_BATCHES = 1
        if self.SLA_MONITOR_LOCK_TIMEOUT_SECONDS <= 0:
            self.SLA_MONITOR_LOCK_TIMEOUT_SECONDS = 5.0

        if not self.BREVO_API_BASE_URL:
            self.BREVO_API_BASE_URL = "https://api.brevo.com/v3"
        elif not (
            self.BREVO_API_BASE_URL.startswith("https://")
            or self.BREVO_API_BASE_URL.startswith("http://")
        ):
            raise ValueError("BREVO_API_BASE_URL must use http:// or https://.")

        if self.FRONTEND_BASE_URL and not (
            self.FRONTEND_BASE_URL.startswith("https://")
            or self.FRONTEND_BASE_URL.startswith("http://")
        ):
            raise ValueError("FRONTEND_BASE_URL must use http:// or https://.")

        if self.BREVO_TIMEOUT_SECONDS <= 0:
            self.BREVO_TIMEOUT_SECONDS = 10.0
        elif self.BREVO_TIMEOUT_SECONDS > 30.0:
            self.BREVO_TIMEOUT_SECONDS = 30.0

        provider_clean = (self.STORAGE_PROVIDER or "local").strip().strip('"').strip("'").lower()
        if provider_clean not in ("local", "s3"):
            raise ValueError("STORAGE_PROVIDER must be 'local' or 's3'.")
        self.STORAGE_PROVIDER = provider_clean
        self.AWS_REGION = (self.AWS_REGION or "ap-southeast-1").strip().strip('"').strip("'") or "ap-southeast-1"
        self.S3_BUCKET = (self.S3_BUCKET or "uploads").strip().strip('"').strip("'") or "uploads"
        if self.AWS_ENDPOINT_URL_S3 and not (
            self.AWS_ENDPOINT_URL_S3.startswith("https://")
            or self.AWS_ENDPOINT_URL_S3.startswith("http://")
        ):
            raise ValueError("AWS_ENDPOINT_URL_S3 must use http:// or https://.")
        if self.S3_CONNECT_TIMEOUT_SECONDS <= 0 or self.S3_CONNECT_TIMEOUT_SECONDS > 30.0:
            self.S3_CONNECT_TIMEOUT_SECONDS = 5.0
        if self.S3_READ_TIMEOUT_SECONDS <= 0 or self.S3_READ_TIMEOUT_SECONDS > 60.0:
            self.S3_READ_TIMEOUT_SECONDS = 20.0
        self.S3_MAX_RETRIES = max(0, min(5, int(self.S3_MAX_RETRIES)))
        self.S3_PRESIGNED_URL_TTL_SECONDS = max(60, min(3600, int(self.S3_PRESIGNED_URL_TTL_SECONDS)))

        if self.BREVO_MAX_RETRIES < 0:
            self.BREVO_MAX_RETRIES = 0
        elif self.BREVO_MAX_RETRIES > 2:
            self.BREVO_MAX_RETRIES = 2

        if self.LEGAL_EFFECTIVE_DATE:
            try:
                date.fromisoformat(self.LEGAL_EFFECTIVE_DATE)
            except ValueError as exc:
                raise ValueError("LEGAL_EFFECTIVE_DATE must be a valid ISO date in YYYY-MM-DD format.") from exc

        for legal_email_field in ("LEGAL_SUPPORT_EMAIL", "LEGAL_PRIVACY_EMAIL"):
            legal_email_val = getattr(self, legal_email_field, None)
            if legal_email_val:
                try:
                    info = _validate_email_addr(legal_email_val, check_deliverability=False)
                    setattr(self, legal_email_field, info.normalized.lower())
                except EmailNotValidError as exc:
                    raise ValueError(f"{legal_email_field} must be a valid email address.") from exc

        if self.is_production and self.DEBUG:
            raise ValueError(
                "DEBUG cannot be enabled in production."
            )

        if self.is_production and not self.REQUIRE_EMAIL_VERIFICATION:
            raise ValueError(
                "REQUIRE_EMAIL_VERIFICATION cannot be disabled in production."
            )

        samesite_clean = (self.AUTH_COOKIE_SAMESITE or "lax").strip().lower()
        if samesite_clean not in ("lax", "strict", "none"):
            raise ValueError("AUTH_COOKIE_SAMESITE must be one of 'lax', 'strict', or 'none'.")
        self.AUTH_COOKIE_SAMESITE = samesite_clean
        if samesite_clean == "none" and self.is_production and not self.cookie_secure:
            raise ValueError("AUTH_COOKIE_SECURE must be True when AUTH_COOKIE_SAMESITE is 'none' in production.")

        if self.is_production and "*" in (self.BACKEND_CORS_ORIGINS or []):
            raise ValueError("Wildcard '*' in BACKEND_CORS_ORIGINS is not permitted with credentialed cookie authentication.")
        insecure_placeholders = {
            "default_secret_key_change_in_production",
            "default_jwt_secret_change_in_production",
            "secret",
            "jwt_secret",
            "changeme",
            "change-me",
            "placeholder",
            "your-secret-key",
            "your_secret_key",
        }
        if not self.is_explicit_dev_or_test:
            for field_name in ("SECRET_KEY", "JWT_SECRET"):
                raw_val = getattr(self, field_name, "") or ""
                cleaned = raw_val.strip()
                lowered = cleaned.lower()
                if (
                    not cleaned
                    or len(cleaned) < 32
                    or lowered in insecure_placeholders
                    or "default_" in lowered
                    or "change_in_production" in lowered
                ):
                    raise ValueError(
                        f"Invalid security configuration for '{field_name}' in environment "
                        f"'{self.normalized_environment}': must be explicitly configured with a "
                        f"strong non-default value of at least 32 characters."
                    )
        return self

    def resolve_frontend_base_url(self) -> Optional[str]:
        """
        Resolve trusted frontend application base URL strictly from configuration
        (FRONTEND_BASE_URL or BACKEND_CORS_ORIGINS), never from untrusted request headers.
        """
        if self.FRONTEND_BASE_URL:
            cleaned = self.FRONTEND_BASE_URL.strip().rstrip("/")
            if cleaned.startswith(("https://", "http://")):
                return cleaned

        candidates = [
            str(origin).strip().rstrip("/")
            for origin in (self.BACKEND_CORS_ORIGINS or [])
            if origin and str(origin).strip() != "*"
        ]
        valid_http = [c for c in candidates if c.startswith(("https://", "http://"))]

        if self.is_explicit_dev_or_test:
            for preferred_port in (":5173", ":3000"):
                for c in valid_http:
                    if c.endswith(preferred_port):
                        return c
            if valid_http:
                return valid_http[0]
            return "http://localhost:5173"

        # In production, prefer explicit non-localhost https/http origin if FRONTEND_BASE_URL wasn't set
        non_local = [
            c
            for c in valid_http
            if "localhost" not in c.lower() and "127.0.0.1" not in c.lower()
        ]
        if len(non_local) == 1:
            return non_local[0]
        if non_local:
            https_non_local = [c for c in non_local if c.startswith("https://")]
            if https_non_local:
                return https_non_local[0]
            return non_local[0]
        return None

    def resolve_google_redirect_uri(self) -> Optional[str]:
        """
        Resolve trusted Google OAuth backend callback URI strictly from server configuration,
        never from untrusted Host/Origin/Referer headers.
        """
        api_prefix = (self.API_V1_PREFIX or "/api/v1").strip()
        if not api_prefix.startswith("/"):
            api_prefix = "/" + api_prefix
        callback_suffix = f"{api_prefix.rstrip('/')}/auth/google/callback"

        if self.GOOGLE_REDIRECT_URI:
            parts = urlsplit(self.GOOGLE_REDIRECT_URI.strip())
            if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
                return None
            if not parts.path.rstrip("/").endswith("/auth/google/callback"):
                return None
            if self.is_production and (
                parts.scheme != "https" or "localhost" in parts.netloc.lower() or "127.0.0.1" in parts.netloc.lower()
            ):
                return None
            return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))

        if self.PUBLIC_API_BASE_URL:
            parts = urlsplit(self.PUBLIC_API_BASE_URL.strip())
            if parts.scheme in ("http", "https") and parts.netloc:
                base_path = parts.path.rstrip("/")
                return urlunsplit((parts.scheme, parts.netloc, f"{base_path}{callback_suffix}", "", ""))

        if self.is_explicit_dev_or_test:
            port_part = f":{self.PORT}" if self.PORT not in (80, 443) else ""
            return f"http://localhost{port_part}{callback_suffix}"

        return None

    model_config = SettingsConfigDict(
        env_file=(".env", "backend/.env", "../.env", "../../.env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
        hide_input_in_errors=True,
    )


settings = Settings()
