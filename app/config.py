"""Application settings, read from the environment (and an optional .env file)."""
from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field, replace
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = Path(__file__).resolve().parent

_TRUE = {"1", "true", "yes", "on"}


def _load_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env parser: KEY=VALUE lines, '#' comments, optional quotes."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _int(raw: str, default: int) -> int:
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    google_client_id: str = ""
    google_client_secret: str = ""
    secret_key: str = ""
    # Empty means "use the language catalog".  These are deployment
    # overrides, not generic defaults: an unset override must preserve the
    # established FR/LT/EN product names and footer.
    site_name: str = ""
    site_copyright: str = ""
    base_url: str = "http://localhost:8000"
    allowed_domain: str = "school.example"
    admin_emails: tuple[str, ...] = ("owner@example.org",)
    default_language: str = "fr"
    student_label: str = "Alex Martin · Grade 8"
    database_path: str = "/data/diary.db"
    questions_path: str = "questions.yaml"
    cookie_secure: bool = True
    timezone: str = "Europe/Vilnius"
    templates_dir: str = str(APP_DIR / "templates")
    static_dir: str = str(APP_DIR / "static")
    i18n_dir: str = str(APP_DIR / "i18n")
    session_max_age: int = 30 * 24 * 3600
    smtp_host: str = "smtp-relay.brevo.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = "diary@example.org"
    mail_from_name: str = "Student Support Diary"
    contact_email: str = "contact@example.org"
    # Round 5 (R5.5): in-process scheduler loop (every minute). Tests and one-off scripts turn it off.
    scheduler_enabled: bool = True

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_user and self.smtp_password and self.mail_from)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def is_admin_email(self, email: str) -> bool:
        return email.strip().lower() in self.admin_emails

    def resolved_questions_path(self) -> Path:
        p = Path(self.questions_path)
        if p.is_absolute() or p.exists():
            return p
        return PROJECT_ROOT / p

    def with_(self, **kwargs) -> "Settings":
        return replace(self, **kwargs)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        if env is None:
            env = {**_load_dotenv(Path.cwd() / ".env"), **os.environ}
        get = env.get
        admins = get("ADMIN_EMAILS", "owner@example.org")
        cookie_secure = get("COOKIE_SECURE", "true").strip().lower() in _TRUE
        secret = get("SECRET_KEY", "")
        if not secret:
            if cookie_secure:
                raise RuntimeError("SECRET_KEY must be set (COOKIE_SECURE is on, i.e. production)")
            log.warning("SECRET_KEY not set: using an ephemeral random key (dev only)")
            secret = secrets.token_urlsafe(32)
        defaults = cls()
        default_language = get("DEFAULT_LANGUAGE", defaults.default_language).strip().lower()
        if default_language not in {"fr", "lt", "en"}:
            default_language = defaults.default_language
        return cls(
            google_client_id=get("GOOGLE_CLIENT_ID", ""),
            google_client_secret=get("GOOGLE_CLIENT_SECRET", ""),
            secret_key=secret,
            site_name=get("SITE_NAME", "").strip(),
            site_copyright=get("SITE_COPYRIGHT", "").strip(),
            base_url=get("BASE_URL", defaults.base_url).rstrip("/"),
            allowed_domain=get("ALLOWED_DOMAIN", defaults.allowed_domain).strip().lower(),
            admin_emails=tuple(dict.fromkeys(e.strip().lower() for e in admins.split(",") if e.strip())),
            default_language=default_language,
            student_label=get("STUDENT_LABEL", defaults.student_label),
            database_path=get("DATABASE_PATH", defaults.database_path),
            questions_path=get("QUESTIONS_PATH", defaults.questions_path),
            cookie_secure=cookie_secure,
            timezone=get("TIMEZONE", defaults.timezone),
            smtp_host=get("SMTP_HOST", defaults.smtp_host).strip() or defaults.smtp_host,
            smtp_port=_int(get("SMTP_PORT", ""), defaults.smtp_port),
            smtp_user=get("SMTP_USER", "").strip(),
            smtp_password=get("SMTP_PASSWORD", ""),
            mail_from=get("MAIL_FROM", defaults.mail_from).strip(),
            contact_email=get("CONTACT_EMAIL", defaults.contact_email).strip() or defaults.contact_email,
            mail_from_name=get("MAIL_FROM_NAME", defaults.mail_from_name).strip() or defaults.mail_from_name,
            scheduler_enabled=get("SCHEDULER_ENABLED", "true").strip().lower() in _TRUE,
        )
