"""Role-specific invitation mails (R5.1 / R5.8; R6.1 parents) through baltcore-auth v0.2.0.

The package sends invitation mails itself (``Auth.import_invites`` / ``Auth.resend_invite`` / forgot-password of an
invited account). Readers and the student get their own wording (``templates/auth/mail/invite_reader.*``,
``invite_student.*``; the student is addressed with "tu"); teachers keep the round-4 invitation
(``auth/mail/invite.*``).

* Admin pages pass the role chosen in the invite form explicitly (the role row does not exist yet when the mail is
  sent)::

      auth.import_invites(db, raw, lang, **invites5.invite_mail_kwargs(role))
      auth.resend_invite(db, account_id, **invites5.invite_mail_kwargs(role))

* Every other invitation mail (forgot-password of an invited account, resend without kwargs) goes through
  ``mail_override_hook`` (``AuthConfig.mail_override``), which looks the role up by e-mail.
"""
from __future__ import annotations

from typing import Any, Callable

from . import admins
from .roles import ADMIN, ANY_DOMAIN_ROLES, PARENT, READER, STUDENT, TEACHER, get_role

TEMPLATES = {READER: "auth/mail/invite_reader", STUDENT: "auth/mail/invite_student",
             PARENT: "auth/mail/invite_parent", ADMIN: "auth/mail/invite_admin"}


def invite_mail_kwargs(role: str | None) -> dict[str, Any]:
    """Keyword arguments for ``Auth.resend_invite`` (and the mail part of ``import_invites``) for an account of
    ``role`` (empty for teachers and unknown roles: the default invitation)."""
    if role not in TEMPLATES:
        return {}
    return {"mail_template": TEMPLATES[role], "mail_subject_key": f"c5u.mail.invite_{role}.subject"}


def import_kwargs(role: str | None) -> dict[str, Any]:
    """Keyword arguments for ``Auth.import_invites`` (R6.1): the role's invitation mail and, for readers and
    parents, ``allow_any_domain=True`` (any e-mail address; such accounts are password-only, Google refused).
    Teachers and the student stay inside ALLOWED_DOMAIN."""
    kw = invite_mail_kwargs(role)
    if role in ANY_DOMAIN_ROLES or role == ADMIN:
        kw["allow_any_domain"] = True
    return kw


def import_invites(auth, db, raw: str, lang: str, role: str, by_email: str | None = None, settings=None):
    """Wrapper used by the Enseignants page: ``auth.import_invites`` with :func:`import_kwargs`.

    ``role="admin"`` (sheet 33): owner only (``admins.AdminError("error.owner_only")`` before anything is
    created — pass ``by_email`` and ``settings``); any address; the administrator invitation mail in ``lang``; every
    created account becomes an added administrator (not "Aussi parent"). Existing accounts are reported in
    ``result.existing`` and NOT promoted. Other roles: the caller stores the role (``roles.set_role``) as before."""
    if role == ADMIN:
        admins.require_owner(by_email, settings)
    res = auth.import_invites(db, raw, lang, **import_kwargs(role))
    if role == ADMIN:
        for acc in list(res.sent) + list(res.mail_failed):
            admins.add_admin(db, acc.email, by_email, settings, also_parent_flag=False)
        db.commit()
    return res


def mail_override_hook(sessionmaker, settings) -> Callable[[str, Any], dict | None]:
    """``AuthConfig.mail_override``: invitation mails of reader / student accounts use their own wording."""

    def hook(kind: str, account) -> dict | None:
        if kind != "invite":
            return None
        with sessionmaker() as db:
            role = get_role(db, account.email, settings)
        kw = invite_mail_kwargs(role if role != TEACHER else None)
        if not kw:
            return None
        return {"template": kw["mail_template"], "subject_key": kw["mail_subject_key"], "context": {}}

    return hook
