"""Mail to an existing account added to a project or made its administrator.

New accounts get the package invitation instead (``Auth.import_invites``); an
account that is still only invited gets a fresh invitation for this project.
"""
from __future__ import annotations

import logging

from baltcore_auth import Account
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import access, campaigns, datefmt, invites5, mailer, project_mails
from .core9 import project_dates
from .db import Campaign, Student
from .i18n import LANG_CODES

log = logging.getLogger(__name__)

ADDED, ADMIN = "added", "admin"
RESPONDENT_ROLES = ("teacher", "parent", "student")


def _send(settings, sender, msg) -> None:
    try:
        mailer.send_guarded(settings, sender, msg)
    except Exception:
        log.warning("member mail to %s failed", msg["To"], exc_info=True)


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
