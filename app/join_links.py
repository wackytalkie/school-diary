"""Round-11 reusable project invitation links and verified pending joins."""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta

from baltcore_auth import Account, passwords
from baltcore_auth.models import PURPOSE_VERIFY, Token
from baltcore_auth.routes import auth_context
from baltcore_auth.routes import ERR_CAPTCHA
from baltcore_auth.service import clean_name, normalize_email, valid_email
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from . import access, audit, campaigns, datefmt, lists, mailer, member_mails, project_mails
from .db import (AccountPref, Campaign, InvitationLink, PendingJoin, ProjectMember,
                 ProjectTeacherSubject, User, utcnow)
from .i18n import LANG_CODES, request_lang
from .security import CSRF_FIELD, csrf_valid, get_csrf_token

log = logging.getLogger(__name__)
router = APIRouter()


def get_db(request: Request):
    db = request.app.state.sessionmaker()
    try:
        yield db
    finally:
        db.close()


def link_url(settings, link: InvitationLink) -> str:
    return settings.base_url.rstrip("/") + f"/join/{link.token}"


def create_link(db: Session, *, project_id: int, role: str, created_by: str,
                valid_until: datetime | None = None, read_access: bool = False,
                trends_access: bool = False, now: datetime | None = None) -> InvitationLink:
    now = now or utcnow()
    if role not in access.ROLES:
        raise ValueError("invalid_role")
    until = valid_until or (now + timedelta(days=7))
    if until <= now:
        raise ValueError("invalid_expiry")
    link = InvitationLink(
        project_id=project_id, role=role, read_access=bool(read_access),
        trends_access=bool(trends_access), token=secrets.token_urlsafe(24),
        created_by=access.norm(created_by), created_at=now, valid_until=until,
    )
    db.add(link)
    db.flush()
    return link


def revoke_link(db: Session, link: InvitationLink, by_email: str, now: datetime | None = None) -> None:
    if link.revoked_at is None:
        link.revoked_by = access.norm(by_email)
        link.revoked_at = now or utcnow()
        db.flush()


def state(link: InvitationLink, now: datetime | None = None) -> str:
    if link.revoked_at is not None:
        return "revoked"
    if link.valid_until <= (now or utcnow()):
        return "expired"
    return "active"


def purge_pending(db: Session, older_than: datetime) -> int:
    result = db.execute(delete(PendingJoin).where(
        PendingJoin.applied_at.is_(None), PendingJoin.submitted_at < older_than))
    return int(result.rowcount or 0)


def _pending_for_account(db: Session, email: str) -> list[PendingJoin]:
    return list(db.scalars(select(PendingJoin).where(
        PendingJoin.email == access.norm(email), PendingJoin.applied_at.is_(None))
        .order_by(PendingJoin.submitted_at, PendingJoin.id)).all())


def _subject_rows(db: Session, pending: PendingJoin, link: InvitationLink) -> list:
    if link.role != "teacher":
        return []
    valid = {item.id: item for item in lists.items(db, lists.SUBJECT, include_hidden=False)}
    return [valid[sid] for sid in pending.subject_ids if sid in valid]


def _notify_admins(app, db: Session, link: InvitationLink, pending: PendingJoin,
                   name: str, subjects: list) -> None:
    project = db.get(Campaign, link.project_id)
    if project is None:
        return
    recipients = member_mails.admin_recipients(db, project.id, exclude=pending.email)
    if not recipients:
        return
    accounts = {a.email: a for a in db.scalars(select(Account).where(Account.email.in_(recipients))).all()}
    settings = app.state.settings
    for recipient in sorted(recipients):
        account = accounts.get(recipient)
        lang = account.lang if account and account.lang in LANG_CODES else settings.default_language
        t = app.state.translations.translator(lang)
        msg = project_mails.link_joined(
            settings, t, to=recipient, name=name, email=pending.email,
            project=campaigns.campaign_name(project, lang), role=t(f"r11.role.{link.role}"),
            subjects=[lists.label(item, lang) for item in subjects],
            valid_until=t("r11.mail.admin.link_value", role=t(f"r7b.admin.role.{link.role}"),
                          date=t("r11.date.with_year", date=datefmt.weekday(link.valid_until, t),
                                 year=link.valid_until.year)),
            url=settings.base_url.rstrip("/") + f"/admin/projects/{project.id}/members", lang=lang,
        )
        try:
            if settings.smtp_configured:
                mailer.send_guarded(settings, app.state.mail_sender, msg)
        except Exception:
            log.warning("link-join notification to %s failed", recipient, exc_info=True)


def apply_pending(app, db: Session, account: Account, *, login_only: bool = False,
                  verified_only: bool = False,
                  verified_token_ids: set[int] | None = None) -> int:
    """Apply eligible acted-in-time pending joins for this proven address."""
    applied = 0
    handled_projects: set[int] = set()
    for pending in _pending_for_account(db, account.email):
        issued_ids = {token_id for token_id in (pending.verify_token_ids or [])
                      if isinstance(token_id, int) and not isinstance(token_id, bool)}
        # ``on_verified`` is invoked in the same SQLAlchemy session in which
        # baltcore-auth loaded and consumed the raw token.  The hook passes
        # that loaded token's identity; invalidated siblings are never
        # mistaken for the consumed token.
        consumed = issued_ids & (verified_token_ids or set())
        if consumed:
            pending.verify_token_id = min(consumed)
            db.flush()
        token_proven = pending.verify_token_id in issued_ids
        if login_only:
            if account.email_verified_at is None or not (token_proven or pending.apply_on_login):
                continue
        elif verified_only and not token_proven:
            continue
        link = db.get(InvitationLink, pending.link_id)
        if link is None or link.revoked_at is not None or pending.submitted_at > link.valid_until:
            continue
        project = db.get(Campaign, link.project_id)
        if project is None:
            continue
        # A project membership is the idempotency boundary. Repeated form
        # submissions, or another link for a project the address already
        # belongs to, must not rewrite profile choices or notify admins again.
        existing = access.membership(db, project.id, account.email)
        if project.id in handled_projects or existing is not None:
            pending.applied_at = utcnow()
            db.flush()
            continue
        try:
            member = access.add_member_from_link(
                db, project.id, account.email, link.role, link_id=link.id,
                read_access=link.read_access, trends_access=link.trends_access,
                joined_at=utcnow(),
            )
        except ValueError:
            continue
        subjects = _subject_rows(db, pending, link)
        if member.joined_link_id == link.id and link.role == "teacher":
            db.execute(delete(ProjectTeacherSubject).where(
                ProjectTeacherSubject.project_id == project.id,
                ProjectTeacherSubject.email == account.email))
            for position, subject in enumerate(subjects, start=1):
                db.add(ProjectTeacherSubject(project_id=project.id, email=account.email,
                                             subject_id=subject.id, position=position))
        pref = db.get(AccountPref, account.email)
        if pref is None:
            pref = AccountPref(email=account.email, anonymous_default=bool(pending.anonymous))
            db.add(pref)
        else:
            pref.anonymous_default = bool(pending.anonymous)
        name = clean_name(f"{pending.first_name} {pending.last_name}")
        account.name = name
        user = db.scalar(select(User).where(User.email == account.email))
        if user is None:
            db.add(User(email=account.email, name=name))
        else:
            user.name = name
        pending.applied_at = utcnow()
        db.flush()
        audit.record(db, "access.invitation_joined", actor_email=account.email,
                     object_type="member", object_id=account.email, object_label=name,
                     project_id=project.id, changes={"role": [None, link.role]},
                     meta={"invitation_link_id": link.id})
        _notify_admins(app, db, link, pending, name, subjects)
        handled_projects.add(project.id)
        applied += 1
    return applied


def mail_override(app, fallback):
    """Package mail override for the two anti-enumeration join messages."""
    def hook(kind: str, account: Account):
        if kind in ("verify", "already_registered"):
            with app.state.sessionmaker() as db:
                pending = db.scalars(select(PendingJoin).where(
                    PendingJoin.email == account.email, PendingJoin.applied_at.is_(None))
                    .order_by(PendingJoin.id.desc())).first()
                link = db.get(InvitationLink, pending.link_id) if pending else None
                project = db.get(Campaign, link.project_id) if link else None
                if pending and link and project:
                    context = {
                        "project": campaigns.campaign_name(project, pending.lang),
                        "role": app.state.translations.translator(pending.lang)(f"r11.role.{link.role}"),
                        "join_url": link_url(app.state.settings, link),
                    }
                    stem = "auth/mail/join_verify" if kind == "verify" else "auth/mail/join_existing"
                    return {"template": stem, "context": context,
                            "subject_key": f"r11.mail.{kind}.subject"}
        return fallback(kind, account) if fallback is not None else None
    return hook


def google_signup_allowed(app, request: Request, email: str) -> bool | None:
    pending_id = request.session.get("join_pending_id")
    if not isinstance(pending_id, int):
        return None
    with app.state.sessionmaker() as db:
        pending = db.get(PendingJoin, pending_id)
        link = db.get(InvitationLink, pending.link_id) if pending else None
        if (pending is None or link is None or link.revoked_at is not None
                or pending.submitted_at > link.valid_until
                or pending.email != access.norm(email)
                or access.domain_error(db, link.project_id, email, link.role)):
            request.session.pop("join_pending_id", None)
            return False
        request.session.pop("join_pending_id", None)
        # Google has just proven this address in THIS browser session: only now may the next login apply it.
        # (A pending row typed for someone else's address never applies on that person's own later logins.)
        pending.apply_on_login = True
        db.commit()
        return True


def _link_by_token(db: Session, token: str) -> InvitationLink | None:
    if not token or len(token) > 128:
        return None
    return db.scalar(select(InvitationLink).where(InvitationLink.token == token))


def _auth_page(request: Request, template: str, data: dict, status: int = 200):
    data = {"auth": auth_context(request.app.state.auth, request),
            "base_template": request.app.state.auth.config.base_template, **data}
    return request.app.state.ctx.render(request, template, data, status)


def _values(form=None):
    form = form or {}
    return {
        "email": str(form.get("email") or ""), "first_name": str(form.get("first_name") or ""),
        "last_name": str(form.get("last_name") or ""),
        "subjects": [str(x) for x in form.getlist("subjects")] if hasattr(form, "getlist") else [],
        "anonymous": str(form.get("anonymous") or "") in ("1", "on", "true"),
    }


def _page(request: Request, db: Session, link: InvitationLink, *, values=None, errors=None,
          status_code: int = 200, sent: bool = False):
    project = db.get(Campaign, link.project_id)
    account = request.app.state.auth.current_account(request, db)
    request.state.user = None  # public layout must not expose the student through app navigation
    link_domains = access.effective_domains(db, link.project_id, link.role)
    return _auth_page(request, "join/page.html", {
        "link": link, "project": project,
        "project_name": campaigns.campaign_name(project, request_lang(request)),
        "role_label": request.app.state.ctx.t_for(request)(f"r7b.admin.role.{link.role}"),
        "role_sentence": request.app.state.ctx.t_for(request)(f"r11.role.{link.role}"),
        "subjects": lists.items(db, lists.SUBJECT, include_hidden=False),
        "values": values or _values(), "errors": errors or {}, "account": account,
        "sent": sent, "join_csrf": get_csrf_token(request.session),
        "google_available": request.app.state.auth.config.google_configured,
        "link_domains": link_domains,
    }, status_code)


@router.get("/join/{token}")
def join_page(token: str, request: Request, db: Session = Depends(get_db)):
    link = _link_by_token(db, token)
    if link is None:
        raise request.app.state.ctx.NotFound()
    link_state = state(link)
    if link_state != "active":
        request.state.user = None
        return _auth_page(request, "join/unavailable.html", {"reason": link_state, "link": link}, 410)
    return _page(request, db, link)


async def _form(request: Request):
    form = await request.form()
    if not csrf_valid(request.session, form.get(CSRF_FIELD)):
        raise request.app.state.ctx.Denied("forbidden")
    return form


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _validate(request: Request, db: Session, link: InvitationLink, form, *, google: bool = False):
    auth = request.app.state.auth
    values, errors = _values(form), {}
    email = normalize_email(values["email"])[:320]
    values["email"] = email
    ip = _client_ip(request)
    if auth.ip_blocked(db, ip):
        errors["captcha"] = "auth.err.too_many"
        return values, errors, 429
    auth.ip_record(db, ip)
    if not auth.check_captcha(db, str(form.get("altcha") or "")):
        errors["captcha"] = ERR_CAPTCHA
    if not valid_email(email):
        errors["email"] = "auth.err.email_invalid"
    elif access.domain_error(db, link.project_id, email, link.role):
        errors["email"] = "r11.join.domain"
    if not clean_name(values["first_name"]):
        errors["first_name"] = "auth.err.name_required"
    if not clean_name(values["last_name"]):
        errors["last_name"] = "auth.err.name_required"
    subject_ids = []
    if link.role == "teacher":
        for raw in values["subjects"]:
            item = lists.valid_item(db, lists.SUBJECT, raw)
            if item and item.id not in subject_ids:
                subject_ids.append(item.id)
        if not subject_ids:
            errors["subjects"] = "r11.join.subject_required"
    if not google:
        pw_errors, confirm = auth.password_errors(
            str(form.get("password") or ""), str(form.get("confirm") or ""), email)
        if pw_errors:
            errors["password"] = pw_errors
        if confirm:
            errors["confirm"] = confirm
    values["subject_ids"] = subject_ids
    return values, errors, 400 if errors else 200


def _store_pending(db: Session, link: InvitationLink, values: dict, lang: str, *,
                   apply_on_login: bool = False) -> PendingJoin:
    pending = db.scalars(select(PendingJoin).where(
        PendingJoin.link_id == link.id, PendingJoin.email == values["email"],
        PendingJoin.applied_at.is_(None)).order_by(PendingJoin.id.desc())).first()
    if pending is None:
        pending = PendingJoin(link_id=link.id, email=values["email"])
        db.add(pending)
    pending.first_name = clean_name(values["first_name"])
    pending.last_name = clean_name(values["last_name"])
    pending.subject_ids = values["subject_ids"]
    pending.anonymous = bool(values["anonymous"])
    pending.lang = lang
    pending.submitted_at = utcnow()
    pending.apply_on_login = apply_on_login
    # New unauthenticated form data must earn its own proof. In particular,
    # somebody must not be able to overwrite a previously proven-but-blocked
    # pending join after the account became active and reuse the older proof.
    pending.verify_token_id = None
    db.flush()
    return pending


@router.post("/join/{token}")
async def join_submit(token: str, request: Request, db: Session = Depends(get_db)):
    link = _link_by_token(db, token)
    if link is None:
        raise request.app.state.ctx.NotFound()
    if state(link) != "active":
        return RedirectResponse(f"/join/{token}", status_code=303)
    form = await _form(request)
    account = request.app.state.auth.current_account(request, db)
    if account is not None:
        if access.norm(form.get("confirm_email")) != account.email:
            raise request.app.state.ctx.Denied("forbidden")
        pending = db.scalars(select(PendingJoin).where(
            PendingJoin.link_id == link.id, PendingJoin.email == account.email,
            PendingJoin.applied_at.is_(None)).order_by(PendingJoin.id.desc())).first()
        if pending is None:
            pending = PendingJoin(
                link_id=link.id, email=account.email,
                first_name=(account.name.split(" ", 1)[0] if account.name else account.email),
                last_name=(account.name.split(" ", 1)[1] if " " in account.name else ""),
                subject_ids=[], anonymous=False, lang=request_lang(request), submitted_at=utcnow())
            db.add(pending)
            db.flush()
        apply_pending(request.app, db, account)
        db.commit()
        return RedirectResponse("/", status_code=303)  # home routes each role to its own start page
    values, errors, status_code = _validate(request, db, link, form)
    if errors:
        return _page(request, db, link, values=values, errors=errors, status_code=status_code)
    pending = _store_pending(db, link, values, request_lang(request))
    # Mail overrides run in their own session; publish the server-side pending
    # row before the package chooses verify vs already-registered wording.
    db.commit()
    mails = []
    outside_global = not request.app.state.auth.config.email_in_allowed_domains(values["email"])
    before_account = db.scalar(select(Account).where(Account.email == values["email"]))
    before_token_ids = ({token.id for token in db.scalars(select(Token).where(
        Token.account_id == before_account.id, Token.purpose == PURPOSE_VERIFY,
        Token.used_at.is_(None))).all()} if before_account is not None else set())
    request.app.state.auth.signup(
        db, clean_name(f"{values['first_name']} {values['last_name']}"), values["email"],
        str(form.get("password") or ""), request_lang(request), defer=mails,
        domain_exempt=outside_global,
    )
    account = db.scalar(select(Account).where(Account.email == values["email"]))
    if account is not None:
        candidates = [token for token in db.scalars(select(Token).where(
            Token.account_id == account.id, Token.purpose == PURPOSE_VERIFY,
            Token.used_at.is_(None)).order_by(Token.created_at.desc(), Token.id.desc())).all()
                      if token.id not in before_token_ids]
        password = str(form.get("password") or "")
        bound = next((token for token in candidates
                      if token.password_hash and passwords.verify_password(token.password_hash, password)), None)
        if bound is not None:
            token_ids = list(pending.verify_token_ids or [])
            if bound.id not in token_ids:
                token_ids.append(bound.id)
            pending.verify_token_ids = token_ids
            db.commit()
    response = _page(request, db, link, values=values, sent=True)
    if mails:
        response.background = BackgroundTask(request.app.state.auth.run_deferred, mails)
    return response


@router.post("/join/{token}/google")
async def join_google(token: str, request: Request, db: Session = Depends(get_db)):
    link = _link_by_token(db, token)
    if link is None:
        raise request.app.state.ctx.NotFound()
    if state(link) != "active":
        return RedirectResponse(f"/join/{token}", status_code=303)
    form = await _form(request)
    values, errors, status_code = _validate(request, db, link, form, google=True)
    if errors:
        return _page(request, db, link, values=values, errors=errors, status_code=status_code)
    pending = _store_pending(db, link, values, request_lang(request))
    db.commit()
    request.session["join_pending_id"] = pending.id
    return RedirectResponse("/auth/google", status_code=303)
