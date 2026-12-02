"""E-mail notifications on new entries (SPEC 18): message building, SMTP sending, background task."""
from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid
from typing import Any, Callable

from markupsafe import escape
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session, selectinload

from .config import Settings
from .db import Entry, NotifyLog, NotifyRecipient, User, utcnow
from .questions import answers_display
from .views import to_local

log = logging.getLogger(__name__)

NOT_CONFIGURED = "smtp not configured"
RESERVED_DOMAIN = "reserved non-deliverable recipient domain"
ERROR_MAX = 500

_RESERVED_TLDS = ("test", "example", "invalid", "localhost")
_RESERVED_DOMAINS = ("example.com", "example.org", "example.net")

Sender = Callable[[Settings, EmailMessage], None]


class ReservedRecipientError(RuntimeError):
    pass


def reserved_recipient_domain(address: str | None) -> str | None:
    """Return the RFC 2606/6761 reserved domain used by an address, if any.

    The explicit example domains and their subdomains are covered in addition
    to every domain below the four reserved TLDs.  Display-name address forms
    are accepted because auth messages pass their rendered ``To`` header.
    """
    parsed = getaddresses([str(address or "")])
    email = (parsed[0][1] if parsed else "").strip().lower()
    if "@" not in email:
        return None
    domain = email.rsplit("@", 1)[1].rstrip(".")
    for reserved in _RESERVED_DOMAINS:
        if domain == reserved or domain.endswith("." + reserved):
            return domain
    for tld in _RESERVED_TLDS:
        if domain == tld or domain.endswith("." + tld):
            return domain
    return None


def reserved_recipient_error(address: str | None) -> str | None:
    domain = reserved_recipient_domain(address)
    return f"{RESERVED_DOMAIN}: {domain}" if domain else None


def reserved_message_error(msg: EmailMessage) -> str | None:
    headers = [str(msg.get(name)) for name in ("To", "Cc", "Bcc") if msg.get(name)]
    for _name, address in getaddresses(headers):
        reason = reserved_recipient_error(address)
        if reason:
            return reason
    return None


def send_guarded(settings: Settings, sender: Sender, msg: EmailMessage) -> None:
    """Protect direct mail paths that do not go through :func:`deliver`."""
    reason = reserved_message_error(msg)
    if reason:
        log.warning("mail skipped: %s", reason)
        raise ReservedRecipientError(reason)
    sender(settings, msg)


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _from_header(settings: Settings) -> str:
    return formataddr((_one_line(settings.mail_from_name), settings.mail_from))


def _base(settings: Settings, to: str | None, subject: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = _one_line(subject)
    msg["From"] = _from_header(settings)
    if to:
        msg["To"] = to
    msg["Date"] = formatdate(usegmt=True)
    domain = settings.mail_from.rsplit("@", 1)[-1] if "@" in settings.mail_from else None
    msg["Message-ID"] = make_msgid(domain=domain)
    return msg


def build_message(entry: Entry, user: User, questions: list[dict], lang: str, translator, settings: Settings,
                  to: str | None = None, author: str | None = None, project: str | None = None,
                  anonymous: bool = False) -> EmailMessage:
    """Full entry as plain text + HTML alternative, in ``lang`` (``translator`` = t for that language).
    ``author`` replaces the real name and e-mail (R5.7: anonymous entry → "Enseignant(e) · Matière", student
    entry → "Auto-évaluation (élève)")."""
    t = translator
    created = to_local(entry.created_at, settings.tz)
    when = created.strftime("%d.%m.%Y %H:%M")
    if author is not None:
        name = teacher = _one_line(author)
    else:
        name = _one_line(user.name or user.email)
        teacher = f"{name} <{user.email}>"
    project_name = project or t("app.title")
    subject = t("r7.mail.entry_subject", project=project_name, author=name, when=when)
    answers = answers_display(questions, entry.answers or {}, lang, t)
    stage = entry.stage
    student = ""
    questionnaire = ""
    project_url = settings.base_url.rstrip("/") + "/admin"
    if stage is not None:
        from .campaigns import stage_title
        questionnaire = f"{stage_title(stage, lang, numbered=False)} · {when}"
        # Notification recipients may be project readers rather than project
        # administrators.  The shared admin landing page resolves the right
        # project-scoped destination for either access level.
        project_url = settings.base_url.rstrip("/") + "/admin"
        if stage.campaign is not None and stage.campaign.student_id is not None:
            from .db import Student
            session = object_session(entry)
            card = session.get(Student, stage.campaign.student_id) if session is not None else None
            student = card.label if card is not None else ""
    from .scheduler import MailModel, render_mail
    m = MailModel(kind="entry", lang=lang, subject=subject, kicker=t("r7.mail.entry_kicker"),
                  title=t("r7.mail.entry_title", project=project_name), brand=t("app.title"),
                  brand_footer=t("m5.brand_footer"),
                  address=t("m5.address", url=settings.base_url.rstrip("/")),
                  reason=t("r7.mail.entry_footer", project=project_name))
    m.facts([(t("r7.mail.author"), teacher), (t("r7b.mail.student"), student),
             (t("r7.mail.questionnaire"), questionnaire)])
    m.blocks.append({"type": "answers", "rows": answers})
    if anonymous:
        note = t("r7.mail.anonymous_note")
        m.small(escape(note), note, gap=True)
    m.button(t("r7.mail.open_project"), project_url)
    return render_mail(m, settings, to or "")


def build_test_message(lang: str, translator, settings: Settings, to: str | None = None) -> EmailMessage:
    t = translator
    msg = _base(settings, to, t("mail.test_subject", title=t("app.title")))
    msg.set_content(t("mail.test_body", title=t("app.title")) + "\n")
    return msg


def smtp_send(settings: Settings, msg: EmailMessage) -> None:
    """Default sender: STARTTLS + login (Brevo)."""
    reason = reserved_message_error(msg)
    if reason:
        log.warning("mail skipped: %s", reason)
        raise ReservedRecipientError(reason)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(settings.smtp_user, settings.smtp_password)
        smtp.send_message(msg)


def _error_text(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}".strip()
    return text[:ERROR_MAX]


def _log(db: Session, recipient: str, entry_id: int | None, ok: bool, error: str = "",
         kind: str | None = None) -> None:
    project_id = None
    if entry_id is not None:
        entry = db.get(Entry, entry_id)
        if entry is not None and entry.stage_id is not None:
            from .db import Stage
            stage = db.get(Stage, entry.stage_id)
            project_id = stage.campaign_id if stage is not None else None
    db.add(NotifyLog(at=utcnow(), recipient=recipient, entry_id=entry_id, project_id=project_id,
                     ok=ok, error=error, kind=kind))
    db.commit()


def _safe_log(db: Session, recipient: str, entry_id: int | None, ok: bool, error: str = "",
              kind: str | None = None) -> None:
    try:
        _log(db, recipient, entry_id, ok, error, kind)
    except Exception:  # a failed log write must not stop the remaining recipients
        log.exception("could not write notify_log for %s", recipient)
        try:
            db.rollback()
        except Exception:
            pass


def deliver(db: Session, settings: Settings, sender: Sender, recipient: str, entry_id: int | None,
            build: Callable[[], EmailMessage], kind: str | None = None) -> tuple[bool, str]:
    """Build + send one message, record the attempt in notify_log (``kind``: round-5 scheduler mail kind).
    Never raises."""
    reserved = reserved_recipient_error(recipient)
    if reserved:
        log.info("notification to %s skipped: %s", recipient, reserved)
        _safe_log(db, recipient, entry_id, False, reserved, kind)
        return False, reserved
    if not settings.smtp_configured:
        _safe_log(db, recipient, entry_id, False, NOT_CONFIGURED, kind)
        return False, NOT_CONFIGURED
    try:
        msg = build()
        sender(settings, msg)
    except Exception as exc:  # any SMTP / network / build failure is logged, never propagated
        log.warning("notification to %s failed", recipient, exc_info=True)
        err = _error_text(exc)
        _safe_log(db, recipient, entry_id, False, err, kind)
        return False, err
    _safe_log(db, recipient, entry_id, True, "", kind)
    return True, ""


def entry_recipient_filter(db: Session, entry: Entry, role: str, settings) -> set[str] | None:
    """Review decision (owner 2026-11-30): new-entry mails of PARENT and STUDENT entries go only to recipients who
    are administrators (owner or added) or readers / parents granted the entry's campaign (lower-case e-mails).
    None = no filter (teacher entries, unchanged)."""
    if role not in ("parent", "student"):
        return None
    from . import access
    from .db import ProjectMember, Stage
    allowed: set[str] = set()
    stage = db.get(Stage, entry.stage_id) if entry.stage_id is not None else None
    if stage is not None:
        if not access.is_unmigrated_legacy(db, stage.campaign_id):
            allowed |= set(db.scalars(select(ProjectMember.email).where(
                ProjectMember.project_id == stage.campaign_id,
                (ProjectMember.is_admin.is_(True) | ProjectMember.read_access.is_(True) |
                 (ProjectMember.role == "reader")))).all())
            owner = access.owner_email(db) if hasattr(access, "owner_email") else ""
            if owner:
                allowed.add(owner)
        else:
            from .admins import admin_emails
            from .db import CampaignReader
            allowed |= admin_emails(db, settings)
            allowed |= set(db.scalars(select(CampaignReader.email).where(
                CampaignReader.campaign_id == stage.campaign_id)).all())
    return allowed


def notify_new_entry(sessionmaker, settings: Settings, translations, sender: Sender, load_questions,
                     entry_id: int) -> None:
    """Background task: one mail per recipient, each in its own language."""
    try:
        db: Session = sessionmaker()
    except Exception:  # pragma: no cover - DB unavailable
        log.exception("notify: cannot open DB session")
        return
    try:
        entry = db.scalar(select(Entry).where(Entry.id == entry_id).options(selectinload(Entry.user)))
        if entry is None:
            return
        questions = load_questions(db)
        from . import access
        from .db import ProjectNotifyRecipient, Stage
        stage = db.get(Stage, entry.stage_id) if entry.stage_id is not None else None
        recipients = (db.scalars(select(ProjectNotifyRecipient).where(
            ProjectNotifyRecipient.project_id == stage.campaign_id)
            .order_by(ProjectNotifyRecipient.id)).all() if stage is not None and
            not access.is_unmigrated_legacy(db, stage.campaign_id) else
            db.scalars(select(NotifyRecipient).order_by(NotifyRecipient.id)).all())
        from .anonymity import MAIL_VIEW, author_view
        from .roles import entry_author_role
        role = entry_author_role(db, entry, settings)
        allowed = entry_recipient_filter(db, entry, role, settings)
        for r in recipients:
            email, lang = r.email, r.lang
            if allowed is not None and (email or "").strip().lower() not in allowed:
                continue      # review decision: parent / student entries only to admins and granted readers
            t = translations.translator(lang)
            view = author_view(db, entry, role, MAIL_VIEW, t, lang)
            author = view.name if view.kind in ("anon", "student") else None

            project = None
            if entry.stage is not None and entry.stage.campaign is not None:
                from .campaigns import campaign_name
                project = campaign_name(entry.stage.campaign, lang)

            anonymous = view.kind == "anon"

            def build(email=email, lang=lang, author=author, project=project,
                      anonymous=anonymous) -> EmailMessage:
                return build_message(entry, entry.user, questions, lang, translations.translator(lang),
                                     settings, to=email, author=author, project=project, anonymous=anonymous)

            deliver(db, settings, sender, email, entry.id, build)
    except Exception:
        log.exception("notify: unexpected failure for entry %s", entry_id)
    finally:
        db.close()


def log_rows(db: Session, tz, limit: int = 20) -> list[dict[str, Any]]:
    rows = db.scalars(select(NotifyLog).order_by(NotifyLog.at.desc(), NotifyLog.id.desc()).limit(limit)).all()
    return [{"at": to_local(r.at, tz), "recipient": r.recipient, "entry_id": r.entry_id, "ok": bool(r.ok),
             "error": r.error or "", "kind": r.kind} for r in rows]
