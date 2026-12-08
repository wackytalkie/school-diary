"""Mail to an existing account added to a project or made its administrator.

New accounts get the package invitation instead (``Auth.import_invites``); an
account that is still only invited gets a fresh invitation for this project.
"""
from __future__ import annotations

import logging

from baltcore_auth import Account
from baltcore_auth.models import PURPOSE_INVITE, Token
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import access, campaigns, datefmt, invites5, mailer, project_mails
from .core9 import project_dates
from .db import Campaign, ProjectMember, SentMail, Student, utcnow
from .i18n import LANG_CODES
from .migrate7b import owner_email

log = logging.getLogger(__name__)

ADDED, ADMIN = "added", "admin"
RESPONDENT_ROLES = ("teacher", "parent", "student")
FIRST_LOGIN = "first_login"


def admin_recipients(db: Session, project_id: int, *, exclude: str = "") -> set[str]:
    """The owner plus explicit project admins, optionally excluding the subject person."""
    recipients = set(db.scalars(select(ProjectMember.email).where(
        ProjectMember.project_id == project_id, ProjectMember.is_admin.is_(True))).all())
    owner = owner_email(db)
    if owner:
        recipients.add(owner)
    excluded = access.norm(exclude)
    return {access.norm(email) for email in recipients if access.norm(email) != excluded}

def _send(settings, sender, msg) -> None:
    try:
        mailer.send_guarded(settings, sender, msg)
    except Exception:
        log.warning("member mail to %s failed", msg["To"], exc_info=True)


def _is_invitation_activation(db: Session, account: Account) -> bool:
    """True only during the login that accepted/invalidated an e-mail invite token."""
    if account.last_login_at is None:
        return False
    return db.scalar(select(Token.id).where(
        Token.account_id == account.id, Token.purpose == PURPOSE_INVITE,
        Token.used_at == account.last_login_at).limit(1)) is not None


def notify_first_login(app, db: Session, account: Account) -> int:
    """Notify each project's admins once when an app e-mail invitation becomes active.

    Claims are committed before delivery, matching the scheduler's at-most-once
    policy: a crash can lose a notification but cannot send duplicates.
    """
    if not _is_invitation_activation(db, account):
        return 0
    memberships = list(db.scalars(select(ProjectMember).where(
        ProjectMember.email == account.email,
        ProjectMember.joined_link_id.is_(None)).order_by(ProjectMember.project_id)).all())
    claimed: list[tuple[SentMail, Campaign, ProjectMember, str]] = []
    for member in memberships:
        project = db.get(Campaign, member.project_id)
        if project is None:
            continue
        for recipient in sorted(admin_recipients(db, project.id, exclude=account.email)):
            marker = db.scalar(select(SentMail).where(
                SentMail.kind == FIRST_LOGIN, SentMail.campaign_id == project.id,
                SentMail.stage_id == 0, SentMail.email == recipient,
                SentMail.period_key == account.email))
            if marker is not None:
                continue
            marker = SentMail(kind=FIRST_LOGIN, campaign_id=project.id, stage_id=0,
                              email=recipient, period_key=account.email, sent_at=utcnow(),
                              ok=False, attempts=0, error="")
            db.add(marker)
            claimed.append((marker, project, member, recipient))
    if not claimed:
        return 0
    try:
        db.commit()
    except IntegrityError:  # another concurrent first-login request claimed them
        db.rollback()
        return 0

    settings = app.state.settings
    recipient_accounts = {row.email: row for row in db.scalars(select(Account).where(
        Account.email.in_({recipient for *_rest, recipient in claimed}))).all()}
    for marker, project, member, recipient in claimed:
        recipient_account = recipient_accounts.get(recipient)
        lang = (recipient_account.lang if recipient_account and recipient_account.lang in LANG_CODES
                else settings.default_language)
        t = app.state.translations.translator(lang)   # r9r14m_* overlay (auto-loaded)
        role = t(f"r7b.admin.role.{member.role}")
        if member.is_admin:
            role += " · " + t("r7b.role.project_admin")
        msg = project_mails.first_login_active(
            settings, t, to=recipient, name=account.name or account.email, email=account.email,
            project=campaigns.campaign_name(project, lang), role=role,
            url=settings.base_url.rstrip("/") + f"/admin/projects/{project.id}/members", lang=lang,
        )
        marker.attempts = 1
        try:
            if not settings.smtp_configured:
                raise RuntimeError(mailer.NOT_CONFIGURED)
            mailer.send_guarded(settings, app.state.mail_sender, msg)
            marker.ok = True
        except Exception as exc:
            marker.error = str(exc)[:1000]
            log.warning("first-login notification to %s failed", recipient, exc_info=True)
        db.commit()
    return len(claimed)


def notify(app, background, db: Session, project: Campaign, email: str, *, kind: str,
           actor_email: str) -> None:
    """Queue the mail for ``email`` after the caller commits (no-op for oneself or a blocked account)."""
    email = access.norm(email)
    if email == access.norm(actor_email):
        return
    member = access.membership(db, project.id, email)
    account = db.scalar(select(Account).where(Account.email == email))
    if member is None or account is None or account.blocked:
        return
    settings = app.state.settings
    lang = account.lang if account.lang in LANG_CODES else settings.default_language
    t = app.state.translations.translator(lang)
    actor = db.scalar(select(Account).where(Account.email == access.norm(actor_email)))
    actor_label = (actor.name or actor.email) if actor else actor_email
    project_name = campaigns.campaign_name(project, lang)
    role = t(f"r7b.admin.role.{member.role}")
    if member.is_admin:
        role += " · " + t("r7b.role.project_admin")
    student = db.get(Student, project.student_id) if project.student_id else None
    start, end, _source = project_dates(project)
    dates = datefmt.range_(start, end, t)
    if account.status == "invited":
        kwargs = invites5.invite_mail_kwargs(member.role)
        kwargs.update({"mail_subject_key": "r7b.invite.subject", "mail_context": {
            "project": project_name, "project_name": project_name, "role": role, "role_label": role,
            "student_label": student.label if student else "", "subjects": [],
            "inviter": actor_label, "project_dates": dates}})
        auth = app.state.auth
        account_id = account.id
        background.add_task(_resend_invite, app, auth, account_id, kwargs)
        return
    if account.status != "active":
        return
    if not settings.smtp_configured:
        return
    msg = project_mails.project_member(
        settings, t, to=email, name=account.name or email, project=project_name, role=role,
        student=student.label if student else "", dates=dates, actor=actor_label,
        url=settings.base_url.rstrip("/") + (f"/admin/projects/{project.id}" if member.is_admin
                                             else f"/fill?project={project.id}"), lang=lang,
        admin_granted=kind == ADMIN, respondent=member.role in RESPONDENT_ROLES)
    background.add_task(_send, settings, app.state.mail_sender, msg)


def _resend_invite(app, auth, account_id: int, kwargs: dict) -> None:
    with app.state.sessionmaker() as db:
        try:
            auth.resend_invite(db, account_id, **kwargs)
            db.commit()
        except Exception:
            log.warning("invitation resend to account %s failed", account_id, exc_info=True)
