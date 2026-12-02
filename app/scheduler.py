"""Scheduler (R5.5): status transitions and the round-5 mails, run every minute in-process.

:func:`run_due` is the whole job, synchronous and idempotent, with an injected clock (``now_utc``): it can be
called any number of times for the same instant (or after a downtime) and sends each mail at most once, thanks to
the ``sent_mails`` markers (unique (kind, campaign, stage, e-mail, period)). A marker is written *before* the mail
is sent (a crash between the two loses that mail instead of duplicating it). A failed send is retried at most
``MAX_ATTEMPTS`` times, ``RETRY_AFTER`` apart, while the mail is still relevant; "smtp not configured" is not
retried. Every attempt is logged in ``notify_log`` (with ``kind``) by ``mailer.deliver``.

Mails (recipient's account language, "tu" wording for students):

* ``invite``   — stage start (00:00 Vilnius): invitation + instruction to its respondents (also to respondents
  added later while the stage runs). Not for the legacy free journal.
* ``thanks``   — stage end: thanks; when the same person is invited to the next stage at the same time, ONE
  combined mail ("next": thanks + next stage invitation, screen 50) carries both markers.
* ``final``    — last stage end: final thanks to every respondent of the campaign (screen 51).
* ``reminder`` — current period not filled: daily 16:00 that day; weekly Friday 16:00; once 2 days before the
  end 16:00 (screen 49); only when the stage has ``reminders_on``; until the period's end (23:59).
* ``digest``   — admin weekly digest, Monday 08:00 Vilnius, previous week (screen 78; real names; free stages:
  entry counts — assumption 29).

Catch-up after a downtime: invitations while the stage is still current; thanks within 7 days of the stage end;
final thanks within 14 days of the campaign end; reminders until the period's end; the digest until the end of
its week. A missed day is represented only in the next daily reminder; there is no separate missed-day mail.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any, Callable

from baltcore_auth import Account
from baltcore_auth.mail import plural_form
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import campaigns as C
from . import mailer
from . import periods as P
from . import schedules as S
from . import lists
from .db import Campaign, Entry, ListItem, SentMail, Stage, utcnow
from .fill import entry_day, period_entry, respondent_totals, user_for_email
from .i18n import LANG_CODES
from .offdays import calendar_for, period_optional
from . import admins
from .roles import PARENT, STUDENT, TEACHER, norm, respondent_role
from .views import to_local

log = logging.getLogger(__name__)

INVITE, THANKS, NEXT, FINAL, REMINDER, MISSED, DIGEST, CANCEL = (
    "invite", "thanks", "next", "final", "reminder", "missed", "digest", "cancel")
KINDS = (INVITE, THANKS, NEXT, FINAL, REMINDER, DIGEST, CANCEL)
CATCHUP_CANCEL_DAYS = 14
CATCHUP_THANKS_DAYS = 7
CATCHUP_FINAL_DAYS = 14
RETRY_AFTER = timedelta(minutes=15)
MAX_ATTEMPTS = 3

Marker = tuple[str, int, int, str, str]   # (kind, campaign_id, stage_id, email, period_key)


# --------------------------------------------------------------------------- formatting

def fmt(d: date) -> str:
    return d.strftime("%d.%m.%Y")


def fmt_s(d: date) -> str:
    return d.strftime("%d.%m")


def weekday(d: date, lang: str, t) -> str:
    w = t(f"weekday.{d.weekday()}")
    return w if lang == "en" else w.lower()


def count_text(t, lang: str, unit: str, n: int) -> str:
    return t(f"unit.{unit}_{plural_form(lang, n)}", n=n)


def _text(s: str) -> str:
    return " ".join(str(s).split())


def _html_text(text: str) -> Markup:
    """Multi-line admin text (instruction / thanks) → escaped HTML with <br>."""
    parts = [escape(line) for line in (text or "").strip().split("\n")]
    return Markup("<br>").join(parts)


def _rich(t, key: str, strong: tuple[str, ...] = (), **params) -> tuple[Markup, str]:
    """Translate ``key`` twice: HTML (params escaped, those named in ``strong`` in <strong>) and plain text."""
    html_params = {k: (Markup("<strong>%s</strong>") % v if k in strong else escape(v)) for k, v in params.items()}
    return Markup(t(key, **html_params)), t(key, **params)


# --------------------------------------------------------------------------- mail model

@dataclass
class MailModel:
    kind: str
    lang: str
    subject: str
    kicker: str
    title: str
    brand: str
    brand_footer: str
    address: str
    reason: str
    blocks: list[dict] = field(default_factory=list)

    def p(self, html: Markup, text: str) -> None:
        self.blocks.append({"type": "p", "html": html, "text": text})

    def small(self, html: Markup, text: str, gap: bool = False) -> None:
        self.blocks.append({"type": "small", "html": html, "text": text, "gap": gap})

    def box(self, title: str, body: str, ok: bool = False) -> None:
        self.blocks.append({"type": "box", "title": title, "html": _html_text(body), "body_text": body.strip(),
                            "ok": ok})

    def facts(self, rows: list[tuple[str, str]]) -> None:
        if rows:
            self.blocks.append({"type": "facts", "rows": rows})

    def button(self, label: str, url: str) -> None:
        self.blocks.append({"type": "button", "label": label, "url": url})

    def reminder_days(self, rows: list[dict]) -> None:
        self.blocks.append({"type": "reminder_days", "rows": rows})


_envs: dict[str, tuple[Environment, Environment]] = {}


def _templates(templates_dir: str) -> tuple[Environment, Environment]:
    if templates_dir not in _envs:
        loader = FileSystemLoader(str(Path(templates_dir)))
        _envs[templates_dir] = (Environment(loader=loader, autoescape=select_autoescape(["html"])),
                                Environment(loader=loader, autoescape=False, keep_trailing_newline=True))
    return _envs[templates_dir]


def render_mail(m: MailModel, settings, to: str) -> EmailMessage:
    html_env, text_env = _templates(settings.templates_dir)
    msg = mailer._base(settings, to, m.subject)
    msg.replace_header("From", formataddr((_text(m.brand), settings.mail_from)))
    msg.set_content(text_env.get_template("mail5/mail.txt").render(m=m))
    msg.add_alternative(html_env.get_template("mail5/mail.html").render(m=m), subtype="html")
    return msg


# --------------------------------------------------------------------------- environment

@dataclass
class SchedEnv:
    settings: Any
    translations: Any
    sender: Callable[[Any, EmailMessage], None]
    student_label: Callable[[], str]


@dataclass
class Recipient:
    email: str
    name: str
    lang: str
    role: str
    user_id: int | None

    @property
    def tu(self) -> bool:
        return self.role == STUDENT

    @property
    def parent(self) -> bool:
        return self.role == PARENT


def digest_recipients(db: Session, settings) -> list[str]:
    """Active project admins. The owner is included only for projects he explicitly administers."""
    from .db import ProjectMember
    out = []
    emails = set(db.scalars(select(ProjectMember.email).where(ProjectMember.is_admin.is_(True))).all())
    from . import access
    if any(access.is_unmigrated_legacy(db, cid) for cid in db.scalars(select(Campaign.id)).all()):
        from .admins import admin_emails
        emails |= admin_emails(db, settings)
    for email in sorted(emails):
        acc = db.scalar(select(Account).where(Account.email == email))
        if acc is None or acc.blocked or acc.status != "active":
            continue
        out.append(email)
    return out


def _recipient(db: Session, email: str, env: SchedEnv, respondent: bool = True) -> Recipient | None:
    email = norm(email)
    acc = db.scalar(select(Account).where(Account.email == email))
    if acc is None or acc.blocked or acc.status != "active":
        return None
    role = respondent_role(db, email, env.settings)   # an admin "Aussi parent" answers as parent
    if respondent and role not in (TEACHER, STUDENT, PARENT):
        return None
    u = user_for_email(db, email)
    lang = acc.lang if acc.lang in LANG_CODES else "fr"
    return Recipient(email, (acc.name or (u.name if u else "") or email), lang, role, u.id if u else None)


def _base_model(kind: str, r_lang: str, t, env: SchedEnv, subject: str, kicker: str, title: str,
                reason_key: str) -> MailModel:
    base = env.settings.base_url.rstrip("/")
    return MailModel(kind=kind, lang=r_lang, subject=_text(subject), kicker=kicker, title=title,
                     brand=t("app.title"), brand_footer=t("m5.brand_footer"), address=t("m5.address", url=base),
                     reason=t(reason_key))


def _fill_url(env: SchedEnv, stage: Stage) -> str:
    return f"{env.settings.base_url.rstrip('/')}/fill/{stage.id}"


def _button_label(t, stage: Stage) -> str:
    return t({P.WEEKLY: "m5.btn_weekly", P.DAILY: "m5.btn_daily"}.get(stage.periodicity, "m5.btn_other"))


def _stage_facts(t, lang: str, sd: C.StageDates, tu: bool) -> list[tuple[str, str]]:
    st = sd.stage
    rows = []
    if sd.end is None:
        rows.append((t("m5.fact_period"), t("m5.period_open", start=fmt(sd.start))))
    else:
        rows.append((t("m5.fact_period"), t("m5.period_range", wd_start=weekday(sd.start, lang, t), start=fmt(sd.start),
                                            wd_end=weekday(sd.end, lang, t), end=fmt(sd.end))))
    freq = {P.ONCE: "m5.freq_once", P.WEEKLY: "m5.freq_weekly", P.FREE: "m5.freq_free",
            P.CUSTOM: "r7.mail.freq_custom",
            P.DAILY: "m5.freq_daily_school" if st.school_days_only else "m5.freq_daily"}[st.periodicity]
    rows.append((t("m5.fact_frequency"), t(freq)))
    if st.reminders_on and st.periodicity != P.FREE:
        if st.periodicity == P.ONCE and sd.end is not None:
            p = P.Period(P.ONCE_KEY, sd.start, sd.end)
            rows.append((t("m5.fact_reminder"), t("m5.rem_once", date=fmt(P.reminder_day(p, P.ONCE)))))
        elif st.periodicity in (P.DAILY, P.WEEKLY):
            rows.append((t("m5.fact_reminder"), t(f"m5.rem_{st.periodicity}")))
        elif st.periodicity == P.CUSTOM:
            rows.append((t("m5.fact_reminder"), t("r7.mail.custom_reminder_fact")))
    return rows


def _invite_blocks(m: MailModel, t, lang: str, sd: C.StageDates, idx: int, total: int, today: date,
                   r: Recipient, env: SchedEnv, with_intro: bool = True) -> None:
    st = sd.stage
    if with_intro:
        late = sd.start < today
        if r.tu:
            key = "m5.invite_intro_tu_late" if late else "m5.invite_intro_tu"
            m.p(*_rich(t, key, stage=C.tr(st.name, lang), date=fmt(sd.start)))
        elif total > 1:
            key = ("m5.invite_intro_late" if late else "m5.invite_intro_n") + ("_parent" if r.parent else "")
            m.p(*_rich(t, key, n=str(idx + 1), total=str(total), date=fmt(sd.start)))
        else:
            key = "m5.invite_intro_1_late" if late else "m5.invite_intro_1"
            m.p(*_rich(t, key, date=fmt(sd.start)))
    instruction = C.tr(st.instruction, lang)
    if instruction:
        m.box(t("m5.instruction"), instruction)
    m.facts(_stage_facts(t, lang, sd, r.tu))
    m.button(_button_label(t, st), _fill_url(env, st))


def _hello(m: MailModel, t, r: Recipient) -> None:
    # Transactional mail greets a person by their first name.  An address is
    # not a name, so accounts created from the e-mail-only invite form use the
    # language's name-less greeting instead.
    name = "" if "@" in r.name else r.name.split()[0]
    key = ("m5.hello_tu" if r.tu else "m5.hello") if name else \
          ("m5.hello_tu_noname" if r.tu else "m5.hello_noname")
    m.p(*_rich(t, key, name=name))


def _kicker(db: Session, t, c: Campaign, lang: str, env: SchedEnv) -> str:
    from .db import Student
    card = db.get(Student, c.student_id) if c.student_id else None
    return t("m5.kicker", campaign=C.campaign_name(c, lang),
             student=card.label if card is not None else env.student_label())


def _reason(r: Recipient) -> str:
    return "m5.footer_resp_tu" if r.tu else "m5.footer_resp"


def build_invite(db, env, r: Recipient, c: Campaign, sd: C.StageDates, idx: int, total: int, today: date) -> MailModel:
    t = env.translations.translator(r.lang)
    name = C.tr(sd.stage.name, r.lang)
    m = _base_model(INVITE, r.lang, t, env, t("m5.invite_subject", campaign=C.campaign_name(c, r.lang), stage=name),
                    _kicker(db, t, c, r.lang, env), t("m5.invite_title", stage=name), _reason(r))
    _hello(m, t, r)
    _invite_blocks(m, t, r.lang, sd, idx, total, today, r, env)
    return m


def build_thanks(db, env, r: Recipient, c: Campaign, sd: C.StageDates, idx: int, total: int,
                 nxt: tuple[C.StageDates, int] | None, today: date) -> MailModel:
    """Thanks for stage ``sd``; with ``nxt`` the combined thanks + next-stage invitation (screen 50)."""
    t = env.translations.translator(r.lang)
    name = C.tr(sd.stage.name, r.lang)
    if nxt is not None:
        nsd, nidx = nxt
        nname = C.tr(nsd.stage.name, r.lang)
        m = _base_model(NEXT, r.lang, t, env, t("m5.next_subject", stage=nname), _kicker(db, t, c, r.lang, env),
                        t("m5.next_title"), _reason(r))
    else:
        m = _base_model(THANKS, r.lang, t, env, t("m5.thanks_subject", campaign=C.campaign_name(c, r.lang), stage=name),
                        _kicker(db, t, c, r.lang, env), t("m5.thanks_title"), _reason(r))
    _hello(m, t, r)
    thanks = C.tr(sd.stage.thanks, r.lang) or t("m5.thanks_default_tu" if r.tu else "m5.thanks_default")
    box_title = t("m5.stage_done", n=idx + 1, stage=name) if total > 1 else t("m5.stage_done_1", stage=name)
    m.box(box_title, thanks, ok=True)
    if nxt is not None:
        nsd, nidx = nxt
        m.blocks.append({"type": "divider", "label": t("m5.next_divider", n=nidx + 1, total=total)})
        m.blocks.append({"type": "h2", "label": C.tr(nsd.stage.name, r.lang)})
        _invite_blocks(m, t, r.lang, nsd, nidx, total, today, r, env, with_intro=False)
    return m


def build_final(db, env, r: Recipient, c: Campaign, today: date) -> MailModel:
    t = env.translations.translator(r.lang)
    cname = C.campaign_name(c, r.lang)
    m = _base_model(FINAL, r.lang, t, env, t("m5.final_subject_tu" if r.tu else "m5.final_subject", campaign=cname),
                    _kicker(db, t, c, r.lang, env), t("m5.final_title", campaign=cname), _reason(r))
    _hello(m, t, r)
    text = C.tr(c.final_thanks, r.lang)
    if text:
        m.p(_html_text(text), text)
    sch = C.schedule(c)
    mine = [sd for sd in sch if any(x.email == r.email for x in sd.stage.respondents)]
    done = due = 0
    for sd in mine:
        if sd.stage.periodicity != P.FREE:
            d, n = respondent_totals(db, sd, r.user_id, today)
            done, due = done + d, due + n
    rows = []
    if mine and (done or due):
        rows.append((t("m5.fact_answers_tu" if r.tu else "m5.fact_answers"),
                     t("m5.answers_count", stages=count_text(t, r.lang, "stage", len(mine)),
                       answers=count_text(t, r.lang, "answer", done), total=due)))
    last = sch[-1] if sch else None
    if last is not None and last.end is not None:
        rows.append((t("m5.fact_last_stage"), t("m5.last_stage_value", stage=C.stage_title(last.stage, r.lang),
                                                date=fmt(last.end))))
    m.facts(rows)
    note = t("m5.final_note_tu" if r.tu else "m5.final_note_parent" if r.parent else "m5.final_note")
    m.small(escape(note), note, gap=True)
    return m


def build_cancel(db, env, r: Recipient, c: Campaign, today: date) -> MailModel:
    """R6.5 cancellation mail: "campagne annulée, merci" + the admin's optional message (recipient language,
    FR fallback), facts: own answers, cancellation day."""
    t = env.translations.translator(r.lang)
    cname = C.campaign_name(c, r.lang)
    m = _base_model(CANCEL, r.lang, t, env, t("m5.cancel_subject", campaign=cname), _kicker(db, t, c, r.lang, env),
                    t("m5.cancel_title", campaign=cname), "m5.footer_resp_was_tu" if r.tu else "m5.footer_resp_was")
    _hello(m, t, r)
    m.p(*_rich(t, "m5.cancel_body_tu" if r.tu else "m5.cancel_body", campaign=cname))
    msg = C.tr(c.cancel_message, r.lang) if c.cancel_message else ""
    if msg:
        m.box(t("m5.cancel_message"), msg)
    m.p(*_rich(t, "m5.cancel_thanks_tu" if r.tu else "m5.cancel_thanks"))
    tz = env.settings.tz
    mine = [sd for sd in C.schedule(c) if any(x.email == r.email for x in sd.stage.respondents)]
    done = due = 0
    for sd in mine:
        if sd.stage.periodicity != P.FREE:
            d_, n_ = respondent_totals(db, sd, r.user_id, today, tz)
            done, due = done + d_, due + n_
    rows = []
    if mine and (done or due):
        rows.append((t("m5.fact_answers_tu" if r.tu else "m5.fact_answers"),
                     t("m5.answers_count", stages=count_text(t, r.lang, "stage", len(mine)),
                       answers=count_text(t, r.lang, "answer", done), total=due)))
    cday = C.cancelled_on(c, tz)
    if cday is not None:
        rows.append((t("m5.fact_cancelled_on"), f"{weekday(cday, r.lang, t)} {fmt(cday)}"))
    m.facts(rows)
    return m


ABSENCE = "absence"     # notify_log kind of the parent-absence notice (not a scheduler marker kind)


def build_absence_notice(db, env, r: Recipient, a) -> MailModel:
    """Review decision (owner 2026-11-30): short mail to an administrator when a PARENT records an absence —
    parent name, dates, category (recipient's language)."""
    t = env.translations.translator(r.lang)
    from .db import Student
    card = db.get(Student, a.student_id) if a.student_id else None
    student = card.label if card is not None else env.student_label()
    acc = db.scalar(select(Account).where(Account.email == a.created_by))
    if acc is not None:
        from .anonymity import ADMIN_VIEW, author_display
        display = author_display(db, acc, ADMIN_VIEW, role=a.created_by_role,
                                 t=t, lang=r.lang)
        who = display.label
        by = f"{display.label} <{display.email}>" if display.email else display.label
    else:
        who = by = a.created_by
    days = (a.end - a.start).days + 1
    m = MailModel(kind=ABSENCE, lang=r.lang, subject=_text(t("m5.abs_subject", name=who, start=fmt(a.start),
                                                                end=fmt(a.end))),
                  kicker=t("m5.abs_kicker", student=student), title=t("m5.abs_title", name=who),
                  brand=t("app.title"), brand_footer=t("m5.brand_footer"),
                  address=t("m5.address", url=env.settings.base_url.rstrip("/")), reason=t("m5.abs_footer"))
    _hello(m, t, r)
    m.p(*_rich(t, "m5.abs_body", strong=("name",), name=who, student=student))
    m.facts([(t("m5.abs_fact_dates"), t("m5.abs_dates", wd_start=weekday(a.start, r.lang, t), start=fmt(a.start),
                                         wd_end=weekday(a.end, r.lang, t), end=fmt(a.end), n=days)),
             (t("m5.abs_fact_category"), t(f"abs.cat.{a.category}")),
             (t("m5.abs_fact_by"), by)])
    m.button(t("m5.abs_button"), env.settings.base_url.rstrip("/") + "/admin/absences")
    return m


def notify_parent_absence(sessionmaker, settings, translations, sender, student_label, absence_id: int) -> None:
    """Background task (never blocks / fails the request): one notice per active administrator (owner + added,
    :func:`digest_recipients`), each in his language; every attempt is logged in notify_log (kind ``absence``)."""
    from .db import Absence
    try:
        db: Session = sessionmaker()
    except Exception:  # pragma: no cover
        log.exception("absence notice: cannot open DB session")
        return
    try:
        a = db.get(Absence, absence_id)
        if a is None or a.created_by_role != "parent":
            return
        env = SchedEnv(settings, translations, sender, student_label)
        from .db import Campaign, ProjectMember
        project_ids = set(db.scalars(select(Campaign.id).where(Campaign.student_id == a.student_id)).all())
        emails = set(db.scalars(select(ProjectMember.email).where(
            ProjectMember.project_id.in_(project_ids), ProjectMember.is_admin.is_(True))).all()) if project_ids else set()
        if project_ids:
            from .migrate7b import owner_email
            if owner_email(db):
                emails.add(owner_email(db))
        if a.student_id is None:  # pre-card compatibility; migration assigns every persisted absence
            from .admins import admin_emails
            emails |= admin_emails(db, settings)
        for email in sorted(emails):
            r = _recipient(db, email, env, respondent=False)
            if r is None or r.email == a.created_by:
                continue
            mailer.deliver(db, settings, sender, r.email, None,
                           lambda r=r: render_mail(build_absence_notice(db, env, r, a), settings, r.email), ABSENCE)
    except Exception:
        log.exception("absence notice: unexpected failure for absence %s", absence_id)
    finally:
        db.close()


def _period_words(t, lang: str, st: Stage, p: P.Period) -> str:
    if st.periodicity == P.WEEKLY:
        return t("m5.period_range", wd_start=weekday(p.start, lang, t), start=fmt_s(p.start),
                 wd_end=weekday(p.end, lang, t), end=fmt_s(p.end))
    if st.periodicity == P.DAILY:
        return f"{weekday(p.start, lang, t)} {fmt_s(p.start)}"
    return fmt(p.end)


def _unit(st: Stage) -> str | None:
    return {P.WEEKLY: "week", P.DAILY: "day"}.get(st.periodicity)


def build_reminder(db, env, r: Recipient, c: Campaign, sd: C.StageDates, p: P.Period, today: date) -> MailModel:
    t = env.translations.translator(r.lang)
    st = sd.stage
    per = st.periodicity
    name = C.tr(st.name, r.lang)
    deadline = p.end
    subj = {P.WEEKLY: t("m5.reminder_subject_weekly", stage=name, start=fmt_s(p.start), end=fmt_s(p.end)),
            P.DAILY: t("m5.reminder_subject_daily", stage=name, wd=weekday(p.start, r.lang, t), date=fmt_s(p.start)),
            P.ONCE: t("m5.reminder_subject_once", stage=name, date=fmt(deadline))}[per]
    m = _base_model(REMINDER, r.lang, t, env, subj, _kicker(db, t, c, r.lang, env), t(f"m5.reminder_title_{per}"),
                    _reason(r))
    _hello(m, t, r)
    dl = weekday(deadline, r.lang, t) if per == P.WEEKLY else fmt(deadline)
    key = f"m5.reminder_body_{per}" + ("_tu" if r.tu else "")
    m.p(*_rich(t, key, strong=("stage", "period"), stage=name, period=_period_words(t, r.lang, st, p), deadline=dl))
    m.button(_button_label(t, st), _fill_url(env, st))
    unit = _unit(st)
    if unit:
        cal = calendar_for(db, c)
        closed_p = [q for q in C.stage_periods(sd) if q.end < today
                    and not period_optional(cal, st, q.start, q.end)]          # R6.6: optional ones not counted
        closed = len(closed_p)
        if closed:
            done_closed = sum(1 for q in closed_p if period_entry(db, st.id, r.user_id, q.key) is not None) \
                if r.user_id is not None else 0
            key = "m5.progress_tu" if r.tu else "m5.progress"
            txt = t(key, done=count_text(t, r.lang, unit, done_closed), total=closed)
            m.small(escape(txt), txt)
    return m


def build_custom_reminder(db, env, r: Recipient, expected: list[S.ExpectedDay], today: date) -> MailModel:
    """One daily aggregate containing every still-open missed custom day for this recipient."""
    t = env.translations.translator(r.lang)
    n = len(expected)
    m = _base_model(REMINDER, r.lang, t, env,
                    t("r7.mail.reminder_subject_1" if n == 1 else "r7.mail.reminder_subject_n", n=n),
                    t("r7.mail.reminder_kicker"),
                    t("r7.mail.reminder_title_1" if n == 1 else "r7.mail.reminder_title_n", n=n), _reason(r))
    m.reason = t("r7.mail.reminder_footer_tu" if r.tu else "r7.mail.reminder_footer")
    _hello(m, t, r)
    m.p(*_rich(t, "r7.mail.reminder_intro_1" if n == 1 else "r7.mail.reminder_intro_n", n=n))
    rows = []
    for item in sorted(expected, key=lambda x: (x.day, C.stage_title(x.stage, r.lang), x.subject_id or 0)):
        subject = lists.label(db.get(ListItem, item.subject_id), r.lang) \
            if item.subject_id is not None else ""
        rows.append({"_day": item.day, "date": f"{weekday(item.day, r.lang, t)} {fmt_s(item.day)}",
                     "subject": subject or t("r7.mail.no_subject"),
                     "stage": C.tr(item.stage.name, r.lang),
                     "project": C.campaign_name(item.stage.campaign, r.lang),
                     "until": fmt_s(item.possible_until)})
    m.blocks.append({"type": "reminder_days", "rows": rows,
                     "headers": (t("r7.mail.day"), t("r7.mail.subject_questionnaire"),
                                 t("r7.mail.possible_until"))})
    m.small(escape(t("r7.mail.no_lesson")), t("r7.mail.no_lesson"))
    m.small(escape(t("r7.mail.one_daily")), t("r7.mail.one_daily"))
    m.button(t("r7.mail.fill"), env.settings.base_url.rstrip("/") + "/fill")
    return m


def build_daily_reminder(db, env, r: Recipient, ordinary: list[tuple], expected: list[S.ExpectedDay],
                         today: date) -> MailModel:
    """One cross-project daily reminder for ordinary and custom questionnaire days."""
    t = env.translations.translator(r.lang)
    n = len(ordinary) + len(expected)
    m = _base_model(REMINDER, r.lang, t, env,
                    t("r7.mail.reminder_subject_1" if n == 1 else "r7.mail.reminder_subject_n", n=n),
                    t("r7.mail.reminder_kicker"),
                    t("r7.mail.reminder_title_1" if n == 1 else "r7.mail.reminder_title_n", n=n), _reason(r))
    m.reason = t("r7.mail.reminder_footer_tu" if r.tu else "r7.mail.reminder_footer")
    _hello(m, t, r)
    m.p(*_rich(t, "r7.mail.reminder_intro_1" if n == 1 else "r7.mail.reminder_intro_n", n=n))
    rows = []
    for _key, project, sd, period, _due_at in ordinary:
        rows.append({"_day": period.start,
                     "date": f"{weekday(period.start, r.lang, t)} {fmt_s(period.start)}",
                     "subject": "", "stage": C.tr(sd.stage.name, r.lang),
                     "project": C.campaign_name(project, r.lang), "until": fmt_s(period.end)})
    for item in expected:
        subject = lists.label(db.get(ListItem, item.subject_id), r.lang) if item.subject_id is not None else ""
        rows.append({"_day": item.day, "date": f"{weekday(item.day, r.lang, t)} {fmt_s(item.day)}",
                     "subject": subject or t("r7.mail.no_subject"),
                     "stage": C.tr(item.stage.name, r.lang),
                     "project": C.campaign_name(item.stage.campaign, r.lang),
                     "until": fmt_s(item.possible_until)})
    rows.sort(key=lambda x: (x["_day"], x["stage"], x["subject"]))
    m.blocks.append({"type": "reminder_days", "rows": rows,
                     "headers": (t("r7.mail.day"), t("r7.mail.subject_questionnaire"),
                                 t("r7.mail.possible_until"))})
    m.small(escape(t("r7.mail.no_lesson")), t("r7.mail.no_lesson"))
    m.small(escape(t("r7.mail.one_daily")), t("r7.mail.one_daily"))
    m.button(t("r7.mail.fill"), env.settings.base_url.rstrip("/") + "/fill")
    return m


def build_missed(db, env, r: Recipient, c: Campaign, sd: C.StageDates, p: P.Period, today: date) -> MailModel:
    t = env.translations.translator(r.lang)
    st = sd.stage
    per = st.periodicity
    name = C.tr(st.name, r.lang)
    subj = {P.WEEKLY: t("m5.missed_subject_weekly", stage=name, start=fmt_s(p.start), end=fmt_s(p.end)),
            P.DAILY: t("m5.missed_subject_daily", stage=name, date=fmt_s(p.start)),
            P.ONCE: t("m5.missed_subject_once", stage=name)}[per]
    m = _base_model(MISSED, r.lang, t, env, subj, _kicker(db, t, c, r.lang, env),
                    t(f"m5.missed_title_{per}"), _reason(r))
    _hello(m, t, r)
    key = f"m5.missed_body_{per}" + ("_tu" if r.tu else "")
    m.p(*_rich(t, key, strong=("stage", "period"), stage=name, period=_period_words(t, r.lang, st, p)))
    cur = C.period_at(sd, today) if c.status == C.RUNNING and sd.state(today) == C.CURRENT else None
    if cur is not None and per in (P.WEEKLY, P.DAILY) \
            and (r.user_id is None or period_entry(db, st.id, r.user_id, cur.key) is None):
        key = f"m5.missed_now_{per}" + ("_tu" if r.tu else "")
        m.p(*_rich(t, key, period=_period_words(t, r.lang, st, cur)))
        m.button(t("m5.btn_current_week") if per == P.WEEKLY else t("m5.btn_daily"), _fill_url(env, st))
    unit = _unit(st)
    if unit:
        cal = calendar_for(db, c)
        closed = [q for q in C.stage_periods(sd) if q.end < today and not period_optional(cal, st, q.start, q.end)]
        done = 0
        if r.user_id is not None:
            done = sum(1 for q in closed if period_entry(db, st.id, r.user_id, q.key) is not None)
        key = "m5.missed_stats_tu" if r.tu else "m5.missed_stats"
        txt = t(key, done=count_text(t, r.lang, unit, done), total=len(closed))
        m.small(escape(txt), txt)
    return m


def build_digest(db, env, r_email: str, r_name: str, lang: str, today: date, tz) -> MailModel | None:
    """Admin digest for the week before ``today``'s week. None when there is nothing to report."""
    t = env.translations.translator(lang)
    ws = P.monday_of(today) - timedelta(days=7)
    # The diary is a school-week report: Monday through Friday.  Weekend
    # dates must not leak into either the heading or the expected totals.
    we = ws + timedelta(days=4)
    base = env.settings.base_url.rstrip("/")
    from . import access
    cards = []
    projects = []
    allowed = access.managed_project_ids(db, r_email)
    # Ownership alone intentionally does not subscribe the owner to every digest.
    if access.is_owner(db, r_email):
        from .db import ProjectMember
        allowed = set(db.scalars(select(ProjectMember.project_id).where(
            ProjectMember.email == norm(r_email), ProjectMember.is_admin.is_(True))).all())
    from .admins import admin_emails
    if norm(r_email) in admin_emails(db, env.settings):
        allowed |= {c.id for c in C.all_campaigns(db) if access.is_unmigrated_legacy(db, c.id)}
    for c in C.all_campaigns(db):
        if c.id not in allowed:
            continue
        if c.status not in (C.RUNNING, C.FINISHED):
            continue
        sch = C.schedule(c)
        project_cards = []
        for sd in sch:
            # A free journal has no expected questionnaire and therefore does
            # not belong in the completion digest.
            if sd.stage.periodicity == P.FREE:
                continue
            if sd.start > we or (sd.end is not None and sd.end < ws):
                continue
            card = _digest_card(db, env, t, lang, c, sd, len(sch), ws, we, today, tz)
            if card is not None:
                card["url"] = f"{base}/admin/campaigns/{c.id}/fill?stage={sd.stage.id}"
                card["link"] = t("m5.digest_link")
                cards.append(card)
                project_cards.append(card)
        if project_cards:
            from .db import Student
            student = db.get(Student, c.student_id) if c.student_id else None
            student_name = student.label if student else env.student_label()
            projects.append({"id": c.id, "name": C.campaign_name(c, lang),
                             "student": f"{t('r7b.mail.student')} : {student_name}",
                             "cards": project_cards})
    projects.sort(key=lambda project: project["id"])
    if not cards:
        return None
    m = MailModel(kind=DIGEST, lang=lang,
                  subject=_text(t("m5.digest_subject", app=t("app.title"), start=fmt_s(ws), end=fmt_s(we))),
                  kicker=t(f"r7.mail.digest_kicker_{plural_form(lang, len(projects))}", n=len(projects)),
                  title=t("m5.digest_title", start=fmt_s(ws), end=fmt_s(we)), brand=t("app.title"),
                  brand_footer=t("m5.brand_footer"), address=t("m5.address", url=base), reason=t("m5.footer_admin"))
    m.p(*_rich(t, "m5.hello", name=r_name or r_email))
    m.p(*_rich(t, "m5.digest_intro"))
    m.blocks.append({"type": "digest", "cards": cards, "projects": projects})
    note = t("m5.digest_note")
    m.small(escape(note), note, gap=True)
    return m


def _digest_card(db, env, t, lang, c: Campaign, sd: C.StageDates, n_stages: int, ws: date, we: date, today: date,
                 tz) -> dict | None:
    from . import access
    st = sd.stage
    emails = sorted(r.email for r in st.respondents)
    if not emails:
        return None
    accounts = {a.email: a for a in db.scalars(select(Account).where(Account.email.in_(emails))).all()}
    people = []
    for e in emails:
        member = access.membership(db, c.id, e)
        if member is None and not access.is_unmigrated_legacy(db, c.id):
            continue
        u = user_for_email(db, e)
        nm = (accounts[e].name if e in accounts and accounts[e].name else (u.name if u else "")) or e
        role = member.role if member is not None else respondent_role(db, e, env.settings)
        if role == STUDENT:
            nm = t("m5.digest_student", name=nm)
        elif role == PARENT:
            nm = t("m5.digest_parent", name=nm)
        people.append((nm, u))
    if not people:
        return None
    people.sort(key=lambda x: x[0].lower())
    per = st.periodicity
    sname = C.stage_title(st, lang, numbered=n_stages > 1)
    name = sname
    rows = []
    if per == P.CUSTOM:
        done_all = due_all = 0
        for email, subject_id in S.participant_rows(db, st):
            u = user_for_email(db, email)
            member = access.membership(db, c.id, email)
            if member is None and not access.is_unmigrated_legacy(db, c.id):
                continue
            nm = ((accounts[email].name if email in accounts and accounts[email].name else
                   (u.name if u else "")) or email)
            role = member.role if member is not None else respondent_role(db, email, env.settings)
            if role == STUDENT:
                nm = t("m5.digest_student", name=nm)
            elif role == PARENT:
                nm = t("m5.digest_parent", name=nm)
            expected = [x for x in S.expected_days(db, st, email, ws, we, subject_id)
                        if S.no_lesson_for(db, x) is None]
            if not expected:
                continue
            done = sum(S.entry_for(db, x) is not None for x in expected)
            missed = [fmt_s(x.day) for x in expected if S.entry_for(db, x) is None]
            subject = lists.label(db.get(ListItem, subject_id), lang) if subject_id is not None else ""
            who = f"{nm} · {subject}" if subject else nm
            row_key = "r7.mail.digest_custom_missed" if missed else "r7.mail.digest_custom_done"
            rows.append((who, "miss" if missed else "ok",
                         t(row_key, done=done, total=len(expected), dates=", ".join(missed))))
            done_all += done
            due_all += len(expected)
        if not rows:
            return None
        return {"name": name, "sub": t("r7.mail.digest_custom_sub", done=done_all, total=due_all), "rows": rows}
    ps = [p for p in C.stage_periods(sd) if p.start <= we and p.end >= ws]
    if not ps:
        return None
    cal = calendar_for(db, c)
    opt = {p.key for p in ps if period_optional(cal, st, p.start, p.end)}     # R6.6: optional periods
    if per == P.DAILY:
        done_all = 0
        due = [p for p in ps if p.key not in opt]
        for nm, u in people:
            filled, missed = 0, []
            for p in due:
                if u is not None and period_entry(db, st.id, u.id, p.key) is not None:
                    filled += 1
                else:
                    missed.append(fmt_s(p.start))
            done_all += filled
            if missed:
                rows.append((nm, "miss", t("m5.digest_days_missed", done=filled, total=len(due), dates=", ".join(missed))))
            elif opt:
                rows.append((nm, "ok", t("m5.digest_days_optional", done=filled, total=len(due), opt=len(opt))))
            else:
                rows.append((nm, "ok", t("m5.digest_days", done=filled, total=len(due))))
        key = "m5.digest_sub_daily" if st.school_days_only else "m5.digest_sub_daily_all"
        sub = t(key, start=fmt_s(ps[0].start), end=fmt_s(ps[-1].end), done=done_all, total=len(due) * len(people))
        return {"name": name, "sub": sub, "rows": rows}
    p = ps[0]
    done = 0
    for nm, u in people:
        e = period_entry(db, st.id, u.id, p.key) if u is not None else None
        if e is not None:
            done += 1
            rows.append((nm, "ok", t("m5.digest_filled", date=fmt_s(to_local(e.created_at, tz).date()))))
        elif p.key in opt:
            rows.append((nm, "n", t("m5.digest_optional")))
        elif p.end < today:
            rows.append((nm, "miss", t("m5.digest_missed")))
        else:
            rows.append((nm, "n", t("m5.digest_open")))
    if per == P.WEEKLY:
        sub = t("m5.digest_sub_weekly", start=fmt_s(max(p.start, ws)), end=fmt_s(min(p.end, we)),
                done=done, total=len(people))
    else:
        sub = t("m5.digest_sub_once", done=done, total=len(people))
    return {"name": name, "sub": sub, "rows": rows}


# --------------------------------------------------------------------------- the job

@dataclass
class PlannedMail:
    kind: str                          # NotifyLog kind (invite / thanks / next / final / reminder / missed / digest)
    email: str
    markers: list[Marker]
    build: Callable[[], MailModel | None]


def _markers_state(db: Session) -> dict[Marker, SentMail]:
    return {(m.kind, m.campaign_id, m.stage_id, m.email, m.period_key): m for m in db.scalars(select(SentMail)).all()}


def _needs(state: dict[Marker, SentMail], key: Marker, now: datetime) -> bool:
    row = state.get(key)
    if row is None:
        return True
    if row.ok or row.attempts >= MAX_ATTEMPTS or row.error == mailer.NOT_CONFIGURED:
        return False
    return now - row.sent_at >= RETRY_AFTER


def _added_on(stage: Stage, email: str, tz) -> date | None:
    for r in stage.respondents:
        if r.email == email:
            return to_local(r.added_at, tz).date() if r.added_at else None
    return None


def plan(db: Session, now: datetime, env: SchedEnv) -> list[PlannedMail]:
    """Every mail due at ``now`` (naive UTC) that has not been sent yet (status transitions applied first)."""
    tz = env.settings.tz
    today = P.local_today(now, tz)
    C.refresh_statuses(db, today)
    db.commit()
    state = _markers_state(db)
    out: list[PlannedMail] = []
    invites: dict[tuple[int, str], tuple] = {}
    thanks: dict[tuple[int, str], tuple] = {}
    custom_due: dict[str, list[tuple[Marker, S.ExpectedDay, datetime]]] = {}
    ordinary_due: dict[str, list[tuple]] = {}

    campaigns = list(db.scalars(select(Campaign).where(Campaign.status.in_((C.RUNNING, C.FINISHED)))
                                .order_by(Campaign.id)).all())
    for c in campaigns:
        try:
            sch = C.schedule(c)
            n = len(sch)
            cal = calendar_for(db, c)
            for i, sd in enumerate(sch):
                st = sd.stage
                emails = sorted(r.email for r in st.respondents)
                # invitations (never for the legacy journal)
                if not c.is_legacy and c.status == C.RUNNING and sd.state(today) == C.CURRENT \
                        and now >= P.start_utc(sd.start, tz):
                    for e in emails:
                        if _needs(state, (INVITE, c.id, st.id, e, ""), now):
                            invites[(st.id, e)] = (c, sd, i, n)
                # thanks at the end of a non-last stage
                if not c.is_legacy and sd.end is not None and i < n - 1 and today > sd.end \
                        and (today - sd.end).days <= CATCHUP_THANKS_DAYS:
                    for e in emails:
                        if _needs(state, (THANKS, c.id, st.id, e, ""), now):
                            thanks[(st.id, e)] = (c, sd, i, n, sch[i + 1])
                if st.periodicity == P.CUSTOM:
                    # Expected days are participant-specific and versioned, so they bypass the ordinary
                    # stage-period engine. Catch-up may continue after the questionnaire itself has ended.
                    if not st.reminders_on:
                        continue
                    for email, subject_id in S.participant_rows(db, st):
                        opened = [x for x in S.open_days(db, st, email, today, subject_id) if x.day < today]
                        for item in opened:
                            cal_item = calendar_for(db, item.stage.campaign)
                            first = S.add_participant_school_days(db, cal_item, st, email, subject_id, item.day,
                                                                  item.version.reminder_delay)
                            if today < first or not S.participant_school_day(db, cal_item, st, email, subject_id, today):
                                continue
                            prefix = f"r7:{item.key}@"
                            sent = sum(1 for marker, row in state.items()
                                       if marker[0] == REMINDER and marker[2] == st.id and marker[3] == email
                                       and marker[4].startswith(prefix) and row.ok)
                            if sent >= st.max_reminders:
                                continue
                            key = (REMINDER, c.id, st.id, email, prefix + today.isoformat())
                            if _needs(state, key, now):
                                due_at = P.at_local(today, S.sending_time(item.version), tz)
                                custom_due.setdefault(email, []).append((key, item, due_at))
                    continue
                if st.periodicity == P.FREE:
                    continue
                # reminders
                if c.status == C.RUNNING and st.reminders_on and sd.state(today) == C.CURRENT:
                    p = C.period_at(sd, today)
                    if p is not None and not period_optional(cal, st, p.start, p.end):   # R6.6: no reminder
                        rday = P.reminder_day(p, st.periodicity)
                        deadline = p.end
                        # Never send a reminder on a weekend, holiday, vacation,
                        # or student absence.  A reminder that still fits in the
                        # open period moves to the next school day.
                        while rday is not None and rday <= deadline and cal.day_off(rday, True):
                            rday += timedelta(days=1)
                        if rday is not None and rday <= today and now < P.end_utc(deadline, tz):
                            for e in emails:
                                key = (REMINDER, c.id, st.id, e, p.key)
                                if not _needs(state, key, now):
                                    continue
                                u = user_for_email(db, e)
                                if u is not None and period_entry(db, st.id, u.id, p.key) is not None:
                                    continue
                                due_at = P.at_local(rday, P.REMINDER_TIME, tz)
                                ordinary_due.setdefault(e, []).append((key, c, sd, p, due_at))
            # final thanks
            end = C.campaign_end(c)
            if not c.is_legacy and c.status == C.FINISHED and end is not None and 0 < (today - end).days <= CATCHUP_FINAL_DAYS:
                everyone = sorted({r.email for sd in sch for r in sd.stage.respondents})
                for e in everyone:
                    key = (FINAL, c.id, 0, e, "")
                    if _needs(state, key, now):
                        out.append(PlannedMail(FINAL, e, [key], _builder(db, env, e, build_final, c, today)))
        except Exception:  # one broken campaign must never stop the others
            log.exception("scheduler: planning failed for campaign %s", c.id)
            db.rollback()

    # One aggregate per person and local day across every project and periodicity.
    for email in sorted(set(custom_due) | set(ordinary_due)):
        custom = custom_due.get(email, [])
        ordinary = ordinary_due.get(email, [])
        master = (REMINDER, 0, 0, email, "r7#" + today.isoformat())
        if not (custom or ordinary) or not _needs(state, master, now):
            continue
        first_due = min([x[2] for x in custom] + [x[4] for x in ordinary])
        if now < first_due:
            continue
        keys = [x[0] for x in custom]
        items = [x[1] for x in custom]
        marker_keys = [x[0] for x in ordinary]
        if not ordinary:
            builder = _builder(db, env, email, build_custom_reminder, items, today)
        else:
            builder = _builder(db, env, email, build_daily_reminder, ordinary, items, today)
        # Keep the concrete questionnaire markers first for diagnostics and
        # compatibility; the final synthetic marker enforces one daily mail.
        out.append(PlannedMail(REMINDER, email, [*marker_keys, *keys, master], builder))

    # R6.5: one cancellation mail per invited respondent of a cancelled campaign (catch-up 14 days)
    for c in db.scalars(select(Campaign).where(Campaign.status == C.CANCELLED).order_by(Campaign.id)).all():
        try:
            if c.cancelled_at is None or (now - c.cancelled_at).days > CATCHUP_CANCEL_DAYS:
                continue
            # review decision: only people already sent an invitation to some stage of this campaign (a
            # campaign cancelled before it started sends nothing); still respondents at cancellation time
            invited = {norm(m.email) for m in db.scalars(select(SentMail).where(
                SentMail.kind == INVITE, SentMail.campaign_id == c.id, SentMail.ok.is_(True))).all()}
            everyone = sorted({norm(r.email) for st in c.stages for r in st.respondents} & invited)
            for e in everyone:
                key = (CANCEL, c.id, 0, e, "")
                if _needs(state, key, now):
                    out.append(PlannedMail(CANCEL, e, [key], _builder(db, env, e, build_cancel, c, today)))
        except Exception:
            log.exception("scheduler: planning failed for cancelled campaign %s", c.id)
            db.rollback()

    # thanks (+ combined next-stage invitation)
    for (sid, e), (c, sd, i, n, nsd) in sorted(thanks.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        inv = invites.pop((nsd.stage.id, e), None)
        keys = [(THANKS, c.id, sid, e, "")]
        nxt = None
        if inv is not None:
            keys.append((INVITE, c.id, nsd.stage.id, e, ""))
            nxt = (nsd, i + 1)
        out.append(PlannedMail(NEXT if nxt else THANKS, e, keys,
                               _builder(db, env, e, build_thanks, c, sd, i, n, nxt, today)))
    for (sid, e), (c, sd, i, n) in sorted(invites.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        out.append(PlannedMail(INVITE, e, [(INVITE, c.id, sid, e, "")],
                               _builder(db, env, e, build_invite, c, sd, i, n, today)))

    # admin digest: Monday 08:00 local, for the previous week; catch-up until the end of the week
    monday = P.monday_of(today)
    if now >= P.at_local(monday, P.DIGEST_TIME, tz):
        wkey = P.iso_week_key(monday - timedelta(days=7))
        for admin in digest_recipients(db, env.settings):
            key = (DIGEST, 0, 0, admin, wkey)
            if _needs(state, key, now):
                acc = db.scalar(select(Account).where(Account.email == admin))
                lang = acc.lang if acc is not None and acc.lang in LANG_CODES else "fr"
                name = acc.name if acc is not None else ""
                out.append(PlannedMail(DIGEST, admin, [key],
                                       lambda admin=admin, lang=lang, name=name:
                                       build_digest(db, env, admin, name, lang, today, tz)))
    return out


def _builder(db, env, email, fn, *args):
    def build() -> MailModel | None:
        r = _recipient(db, email, env)
        if r is None:
            return None
        return fn(db, env, r, *args)
    return build


def _claim(db: Session, keys: list[Marker], now: datetime) -> list[SentMail] | None:
    rows = []
    for kind, cid, sid, email, pkey in keys:
        row = db.scalar(select(SentMail).where(SentMail.kind == kind, SentMail.campaign_id == cid,
                                               SentMail.stage_id == sid, SentMail.email == email,
                                               SentMail.period_key == pkey))
        if row is None:
            row = SentMail(kind=kind, campaign_id=cid, stage_id=sid, email=email, period_key=pkey, sent_at=now,
                           ok=False, attempts=0, error="")
            db.add(row)
        else:
            row.sent_at = now
        rows.append(row)
    try:
        db.commit()
    except IntegrityError:  # claimed concurrently by another run
        db.rollback()
        return None
    return rows


def run_due(db: Session, now: datetime, env: SchedEnv) -> list[dict]:
    """Apply status transitions and send every due mail. Returns [{kind, email, ok, error, markers}]."""
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    results = []
    try:
        planned = plan(db, now, env)
    except Exception:
        log.exception("scheduler: planning failed")
        db.rollback()
        return results
    for pm in planned:
        subject = ""
        try:
            model = pm.build()
            if model is None:
                continue  # recipient gone / blocked / no longer a respondent, or empty digest: nothing to send
            subject = model.subject
            rows = _claim(db, pm.markers, now)
            if rows is None:
                continue
            ok, err = mailer.deliver(db, env.settings, env.sender, pm.email, None,
                                     lambda: render_mail(model, env.settings, pm.email), kind=pm.kind)
        except Exception as exc:  # a failure for one mail never stops the others; it counts as an attempt
            log.exception("scheduler: %s mail to %s failed", pm.kind, pm.email)
            db.rollback()
            ok, err = False, mailer._error_text(exc)
            try:
                rows = _claim(db, pm.markers, now)
                mailer._safe_log(db, pm.email, None, False, err, pm.kind)
            except Exception:
                log.exception("scheduler: could not record the failed attempt")
                db.rollback()
                continue
            if rows is None:
                continue
        try:
            for row in rows:
                row.ok = ok
                row.attempts = (row.attempts or 0) + 1
                row.error = err
                row.sent_at = now
            db.commit()
        except Exception:
            log.exception("scheduler: could not update markers")
            db.rollback()
        results.append({"kind": pm.kind, "email": pm.email, "ok": ok, "error": err, "markers": pm.markers,
                        "subject": subject})
    return results


# --------------------------------------------------------------------------- loop

class Scheduler:
    """In-process loop: every minute (aligned to the minute) ``run_due(now)`` in a worker thread."""

    def __init__(self, sessionmaker, settings, translations, sender, clock: Callable[[], datetime] = utcnow,
                 student_label: Callable[[], str] = lambda: ""):
        self.sessionmaker = sessionmaker
        self.env = SchedEnv(settings, translations, sender, student_label)
        self.clock = clock
        self._task: asyncio.Task | None = None
        self._lock = threading.Lock()

    def run_once(self, now: datetime | None = None) -> list[dict]:
        """One pass (thread-safe; a pass still running makes this one a no-op)."""
        if not self._lock.acquire(blocking=False):
            return []
        try:
            with self.sessionmaker() as db:
                return run_due(db, now or self.clock(), self.env)
        except Exception:
            log.exception("scheduler pass failed")
            return []
        finally:
            self._lock.release()

    async def _loop(self) -> None:
        while True:
            await asyncio.to_thread(self.run_once)
            now = datetime.now()
            await asyncio.sleep(60 - now.second - now.microsecond / 1e6 + 0.5)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
