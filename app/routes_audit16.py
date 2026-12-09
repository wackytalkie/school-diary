"""Round 16: the Activity log screen (owner: everything + Archive; project admin: their projects only).

Built on w1's core in :mod:`app.audit` (``visible_projects``, ``query``, ``ACTION_GROUPS``, ``archives``);
the approved mockup is docs/round16/mock (journal*.html). Every string comes from the r9r17j overlay.

Routes:
  GET /admin/activity                   the screen (filters, day groups, expandable rows, paging by 20, Archive)
  GET /admin/activity.csv               every event of the current filter, itself recorded as ``data.export_csv``
  GET /admin/activity/archive?month=YYYY-MM   owner only: one file listed by ``audit.archives`` (never a path
                                              taken from the request)
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from baltcore_auth import Account
from baltcore_auth.mail import plural_form
from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, Response
from markupsafe import Markup, escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, campaigns, datefmt
from .db import Absence, Campaign, InvitationLink, ProjectMember, Stage, User
from .export import _safe
from .i18n import request_lang
from .routes_admin9 import get_db, render, require_user

log = logging.getLogger(__name__)
router = APIRouter()

P = "r9r17j."
PAGE_SIZE = 20
EXPORT_BATCH = 200                       # audit.query caps per_page at 200
PERIODS = ("today", "last7", "last30", "last365", "custom")
DEFAULT_PERIOD = "last30"
# Screen group -> w1 groups (audit.ACTION_GROUPS values). The mockup's "Projects and settings" is one filter.
SCREEN_GROUPS: dict[str, tuple[str, ...]] = {
    "authentication": ("authentication",),
    "people": ("people",),
    "questionnaires": ("questionnaires",),
    "answers": ("answers",),
    "projects": ("projects", "settings"),
    "exports": ("exports",),
    "system": ("system",),
}
# Sign-ins and system events never carry a project, so a project admin could only ever get nothing.
OWNER_ONLY_GROUPS = ("authentication", "system")
FAILURES = ("denied", "error")
BADGES = {"ok": "ok", "denied": "rouge", "error": "warn"}
_MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_ISO_WEEK = re.compile(r"(\d{4})-W(\d{2})")
# Order of "What changed" lines (w1 stores changes from a set: no stable order of its own).
FIELD_ORDER = ("name", "periodicity", "schedule", "start_date", "end_date", "status", "role", "is_admin",
               "read_access", "administrator", "owner", "school_holidays", "public_holidays",
               "holiday_series_id", "respondents", "questions", "reminders_on", "reminder_time", "max_reminders",
               "late_days", "school_days_only", "due_weekday", "period_mode", "max_days_back",
               "setup_state", "archived", "subject_ids", "notification_recipients", "chart_access")
KNOWN_FIELDS = set(FIELD_ORDER)
PERIODICITIES = ("once", "daily", "weekly", "free", "custom")
ROLES = ("teacher", "parent", "student", "reader")
MAIL_KINDS = ("reminder", "missed_period", "thanks")
EXPORT_WHAT = ("submissions", "trends", "activity_log")
SIGN_IN_METHODS = ("password", "google", "invite_link")
REASONS = ("wrong_password", "unknown_account", "account_blocked", "not_invited", "too_many_attempts",
           "not_project_admin", "forbidden", "password_reset", "sign_out", "password_changed")
PERIOD_MODES = ("choice", "day", "week")


# --------------------------------------------------------------------------- small helpers

def _plural(t, lang: str, key: str, n: int, **kw) -> str:
    return t(f"{key}_{plural_form(lang, n)}", n=n, **kw)


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _low(text: str) -> str:
    return text[:1].lower() + text[1:] if text else text


def _initials(name: str, email: str) -> str:
    parts = (name or "").split()
    if parts and name != email:
        return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()
    return (email or "?")[0].upper()


def _parse_day(raw) -> date | None:
    try:
        return date.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


def _int(raw) -> int | None:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _minus_year(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:                       # 29 February
        return day.replace(year=day.year - 1, day=28)


def _email_html(value: str) -> Markup:
    """An address never breaks inside (mockup flaw on 390 px: "example." / "org"); it is truncated instead,
    with the full value in the title."""
    return Markup('<span class="r16-email" title="{0}">{0}</span>').format(value)


def _text_html(value: str) -> Markup:
    return _email_html(value) if "@" in (value or "") else escape(value)


def _link(href: str | None, inner) -> Markup:
    if href:
        return Markup('<a href="{}">{}</a>').format(href, inner)
    return Markup("{}").format(inner)


# --------------------------------------------------------------------------- viewer and filters

@dataclass
class Viewer:
    email: str
    allowed: set[int] | None          # None = owner (everything)

    @property
    def owner(self) -> bool:
        return self.allowed is None


def _viewer(request: Request, db: Session, user) -> Viewer:
    allowed = audit.visible_projects(db, user.email, request.app.state.settings)
    if allowed is not None and not allowed:
        raise request.app.state.ctx.Denied("forbidden")
    return Viewer(email=user.email, allowed=allowed)


@dataclass
class Filters:
    period: str
    start: date
    end: date
    date_from: str
    date_to: str
    person: str
    project: str
    group: str
    failures: bool
    page: int
    open_id: int | None

    def params(self, **extra) -> dict:
        out = {}
        if self.period != DEFAULT_PERIOD:
            out["range"] = self.period
        if self.period == "custom":
            out["date_from"], out["date_to"] = self.start.isoformat(), self.end.isoformat()
        for key in ("person", "project", "group"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        if self.failures:
            out["failures"] = "1"
        out.update({key: value for key, value in extra.items() if value is not None})
        return out

    def url(self, path: str = "/admin/activity", **extra) -> str:
        params = self.params(**extra)
        return path + ("?" + urlencode(params) if params else "")


def _period_bounds(period: str, today: date, raw_from, raw_to) -> tuple[date, date]:
    if period == "today":
        return today, today
    if period == "last7":
        return today - timedelta(days=6), today
    if period == "last365":
        return _minus_year(today) + timedelta(days=1), today
    if period == "custom":
        end = _parse_day(raw_to) or today
        start = _parse_day(raw_from) or end - timedelta(days=29)
        return (start, end) if start <= end else (end, start)
    return today - timedelta(days=29), today


def _utc_bound(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)


def _names(db: Session, emails) -> dict[str, str]:
    emails = {e for e in emails if e}
    if not emails:
        return {}
    names = {row.email: row.name for row in db.scalars(select(User).where(User.email.in_(emails))) if row.name}
    names.update({row.email: row.name for row in db.scalars(select(Account).where(Account.email.in_(emails)))
                  if row.name})
    return names


def _options(db: Session, viewer: Viewer, settings, lang: str) -> dict:
    people = audit.visible_people(db, viewer.email, settings)
    names = _names(db, people)
    people = sorted(people, key=lambda email: ((names.get(email) or email).casefold(), email))
    stmt = select(Campaign).order_by(Campaign.id)
    if not viewer.owner:
        stmt = stmt.where(Campaign.id.in_(viewer.allowed))
    projects = [{"id": str(c.id), "name": campaigns.campaign_name(c, lang)} for c in db.scalars(stmt)]
    groups = [key for key in SCREEN_GROUPS if viewer.owner or key not in OWNER_ONLY_GROUPS]
    return {"people": [{"email": email, "name": names.get(email) or email} for email in people],
            "projects": projects, "groups": groups}


def _filters(request: Request, options: dict, viewer: Viewer) -> Filters:
    q = request.query_params
    period = q.get("range") or q.get("period") or DEFAULT_PERIOD
    period = period if period in PERIODS else DEFAULT_PERIOD
    start, end = _period_bounds(period, request.app.state.ctx.today(), q.get("date_from"), q.get("date_to"))
    person = (q.get("person") or "").strip().lower()
    if not ((person == "system" and viewer.owner) or person in {p["email"] for p in options["people"]}):
        person = ""
    project = (q.get("project") or "").strip()
    if not ((project == "none" and viewer.owner) or project in {p["id"] for p in options["projects"]}):
        project = ""
    group = q.get("group") or ""
    group = group if group in options["groups"] else ""
    page = max(1, _int(q.get("page")) or 1)
    return Filters(period=period, start=start, end=end, date_from=start.isoformat(), date_to=end.isoformat(),
                   person=person, project=project, group=group, failures=q.get("failures") == "1",
                   page=page, open_id=_int(q.get("open")))


def _audit_filters(f: Filters, tz: ZoneInfo, per_page: int) -> dict:
    out = {"from": _utc_bound(f.start, tz),
           "to": _utc_bound(f.end + timedelta(days=1), tz) - timedelta(microseconds=1),
           "per_page": per_page}
    if f.person == "system":
        out["actor_kind"] = "system"
    elif f.person:
        out["person"] = f.person
    if f.project == "none":
        out["without_project"] = True
    elif f.project:
        out["project_id"] = int(f.project)
    if f.group:
        out["group"] = list(SCREEN_GROUPS[f.group])
    if f.failures:
        out["result"] = list(FAILURES)
    return out


def _summary(t, f: Filters, options: dict, viewer: Viewer, settings) -> list[str]:
    parts = [t(P + "period_range", period=t(P + "period." + f.period), range=datefmt.range_(f.start, f.end, t))]
    if f.person == "system":
        parts.append(t(P + "person.system"))
    elif f.person:
        parts.append(next((p["name"] for p in options["people"] if p["email"] == f.person), f.person))
    else:
        parts.append(t(P + "person.all"))
    if f.project == "none":
        parts.append(t(P + "project.none"))
    elif f.project:
        parts.append(next(p["name"] for p in options["projects"] if p["id"] == f.project))
    elif viewer.owner:
        parts.append(t(P + "project.all"))
    else:
        parts.append(", ".join(p["name"] for p in options["projects"]))
    parts.append(t(P + "group." + f.group) if f.group else t(P + "group.all"))
    if f.failures:
        parts.append(t(P + "failures"))
    zone = getattr(settings, "timezone", "") or "UTC"
    parts.append(t(P + "tz.vilnius") if zone == "Europe/Vilnius" else t(P + "tz.other", zone=zone))
    return parts


# --------------------------------------------------------------------------- presenting one event

class Present:
    """Turns w1's row dicts into what the template shows. One instance per request."""

    def __init__(self, request: Request, db: Session, viewer: Viewer, rows: list[dict]):
        self.t = request.app.state.ctx.t_for(request)
        self.lang = request_lang(request)
        self.tz = ZoneInfo(request.app.state.settings.timezone)
        self.today = request.app.state.ctx.today()
        self.viewer = viewer
        self.db = db
        self.names = _names(db, [row["actor_email"] for row in rows])
        pids = {row["project_id"] for row in rows if row["project_id"] is not None}
        self.projects = {c.id: c for c in db.scalars(select(Campaign).where(Campaign.id.in_(pids)))} if pids else {}

    # -- words
    def role(self, value) -> str:
        return self.t(f"r9a.role.{value}") if value in ROLES else str(value)

    def reason(self, value) -> str:
        return self.t(P + "reason." + value) if value in REASONS else str(value)

    def mail_result(self, meta: dict) -> str:
        """A scheduler run: "3 sent", "2 sent, 1 failed", "0 sent, 1 skipped (test address)". The sent count is
        always shown, failed and skipped only when non-zero (v9.16.1). Events before v9.16.1 have no "skipped"."""
        def count(key: str) -> int:
            try:
                return max(int(meta.get(key) or 0), 0)
            except (TypeError, ValueError):
                return 0
        parts = [_plural(self.t, self.lang, P + "mail.sent", count("sent"))]
        for key in ("failed", "skipped"):
            if count(key):
                parts.append(_plural(self.t, self.lang, P + "mail." + key, count(key)))
        return ", ".join(parts)

    def period_label(self, key) -> str | None:
        key = str(key or "")
        if _ISO_DAY.fullmatch(key):
            return datefmt.weekday(date.fromisoformat(key), self.t)
        match = _ISO_WEEK.fullmatch(key)
        if match:
            return self.t(P + "week", n=int(match.group(2)))
        return None

    def short_range(self, start: date, end: date) -> str:
        t = self.t
        if start == end:
            return datefmt.day(start, t)
        if start.year != end.year:
            return datefmt.range_(start, end, t)
        if start.month == end.month:
            return t(P + "fmt.range_short_month", d1=start.day, d2=end.day, mon=t(f"r9a.fmt.mon.{start.month}"))
        return t(P + "fmt.range_short", d1=start.day, mon1=t(f"r9a.fmt.mon.{start.month}"), d2=end.day,
                 mon2=t(f"r9a.fmt.mon.{end.month}"))

    def field(self, key: str) -> str:
        if key in KNOWN_FIELDS:
            return self.t(P + "field." + key)
        return _cap(re.sub(r"[._]+", " ", key).strip())

    def value(self, key: str, value) -> str:
        if value is None or value == "" or value == []:
            return "—"
        if isinstance(value, bool):
            return self.t(P + ("value.yes" if value else "value.no"))
        if key == "periodicity" and value in PERIODICITIES:
            return self.t(P + "periodicity." + value)
        if key == "role" and value in ROLES:
            return self.role(value)
        if key == "due_weekday" and isinstance(value, int) and 0 <= value <= 6:
            return self.t(P + f"wd.{value}")
        if key == "period_mode" and value in PERIOD_MODES:
            return self.t("wk.admin.covers." + value)
        if isinstance(value, str) and _ISO_DAY.fullmatch(value):
            return datefmt.day(date.fromisoformat(value), self.t, year=True)
        if isinstance(value, dict):
            return campaigns.tr(value, self.lang) if set(value) <= {"fr", "lt", "en"} else \
                json.dumps(value, ensure_ascii=False)
        if isinstance(value, (list, tuple)):
            return ", ".join(self.value(key, item) for item in value)
        return str(value)

    def changes(self, row) -> list[tuple[str, list]]:
        changes = row["changes"] or {}
        keys = sorted(changes, key=lambda k: (FIELD_ORDER.index(k) if k in KNOWN_FIELDS else len(FIELD_ORDER), k))
        return [(key, changes[key]) for key in keys
                if isinstance(changes[key], (list, tuple)) and len(changes[key]) == 2]

    def local(self, moment: datetime) -> datetime:
        return moment.replace(tzinfo=timezone.utc).astimezone(self.tz)

    # -- the phrase and its second line
    def title(self, row) -> str:
        action, t = row["action"], self.t
        if action in ("data.export_csv", "data.export_xlsx"):
            what = (row["meta"] or {}).get("what")
            key = what if what in EXPORT_WHAT else "data"
            return t(P + ("i.export" if row["result"] == "denied" else "export.title." + key))
        if action == "access.permissions_changed":
            admin = (row["changes"] or {}).get("is_admin")
            if isinstance(admin, list) and len(admin) == 2 and admin[0] != admin[1]:
                key = "access.admin_granted" if admin[1] else "access.admin_removed"
                return t(P + ("i." if row["result"] == "denied" else "a.") + key)
        prefix = "i." if row["result"] == "denied" else "a."
        text = t(P + prefix + action)
        if text == P + prefix + action:          # an action this screen does not know yet: show its code
            text = t(P + "a." + action)
            return action if text == P + "a." + action else text
        return text

    def subtitle(self, row) -> str | None:
        action, meta, t = row["action"], row["meta"] or {}, self.t
        changes = row["changes"] or {}
        if row["result"] == "denied" and meta.get("reason"):
            return self.reason(meta["reason"])
        if action == "auth.login_failed":
            if meta.get("reason"):
                return self.reason(meta["reason"])
        if action in ("auth.login", "auth.login_failed"):
            method = meta.get("method")
            return t(P + "method." + method) if method in SIGN_IN_METHODS else None
        if action == "auth.sessions_ended" and meta.get("reason"):
            return self.reason(meta["reason"])
        if action == "system.mail_run":
            return self.mail_result(meta)
        if action == "system.startup":
            parts = [str(meta["version"])] if meta.get("version") else []
            count = self.migrations(meta)
            if count:
                parts.append(_plural(t, self.lang, P + "startup.migrations", count))
            return ", ".join(parts) or None
        if action in ("data.export_csv", "data.export_xlsx"):
            return self.export_short(row)
        if action == "data.export_archive" and meta.get("month"):
            return self.month(meta["month"])
        if action.startswith("answer."):
            return self.period_label(meta.get("period_key"))
        if action.startswith("absence."):
            start, end = _parse_day(meta.get("start")), _parse_day(meta.get("end"))
            return self.short_range(start, end or start) if start else None
        if action == "questionnaire.created":
            return t(P + "draft")
        if action == "access.role_changed" and "role" in changes:
            old, new = changes["role"]
            return f"{self.value('role', old)} → {self.value('role', new)}"
        if action == "access.invitation_joined":
            role = self.event_role(row)
            return t(P + "as_role", role=self.role(role)) if role else None
        if action in ("access.invitation_sent", "access.member_added", "access.member_removed"):
            role = self.event_role(row)
            return self.role(role) if role else None
        if action == "access.permissions_changed" and "is_admin" in changes:
            return None
        fields = [key for key, _ in self.changes(row)]
        if fields:
            labels = [self.field(key) for key in fields]
            return ", ".join([labels[0]] + [_low(label) for label in labels[1:]])
        return None

    @staticmethod
    def migrations(meta) -> int:
        applied = meta.get("migrations_applied")
        if isinstance(applied, dict):
            def done(value) -> bool:
                if isinstance(value, dict):
                    return any(done(v) for k, v in value.items() if k != "marker")
                if isinstance(value, bool):
                    return value
                if isinstance(value, (int, float)):
                    return value > 0
                return bool(value)
            return sum(1 for value in applied.values() if done(value))
        return 0

    def event_role(self, row) -> str | None:
        meta, changes = row["meta"] or {}, row["changes"] or {}
        if meta.get("role"):
            return meta["role"]
        role = changes.get("role")
        if isinstance(role, list) and len(role) == 2:
            return role[1] or role[0]
        return None

    def export_parts(self, row) -> tuple[str, str | None]:
        meta = row["meta"] or {}
        fmt = str(meta.get("format") or ("XLSX" if row["action"] == "data.export_xlsx" else "CSV"))
        rows = meta.get("rows")
        return fmt, (_plural(self.t, self.lang, P + "rows", int(rows)) if isinstance(rows, int) else None)

    def export_short(self, row) -> str:
        fmt, rows = self.export_parts(row)
        return self.t(P + "export.short", format=fmt, rows=rows) if rows else fmt

    def month(self, value: str) -> str:
        year, month = (int(x) for x in value.split("-"))
        return _cap(self.t(P + "fmt.month_year", mon=self.t(P + f"month.{month}"), y=year))

    # -- object, project and links
    def object_href(self, row) -> str | None:
        kind, oid, pid, db = row["object_type"], row["object_id"], row["project_id"], self.db
        if kind == "questionnaire" or (kind == "answer" and (row["meta"] or {}).get("questionnaire_id")):
            sid = _int((row["meta"] or {}).get("questionnaire_id")) if kind == "answer" else _int(oid)
            stage = db.get(Stage, sid) if sid else None
            return f"/admin/stages/{stage.id}" if stage is not None and stage.campaign_id == pid else None
        if kind == "member" and pid is not None and oid:
            return f"/admin/projects/{pid}/members" if db.get(ProjectMember, (pid, str(oid).lower())) else None
        if kind == "invitation_link" and pid is not None:
            link = db.get(InvitationLink, _int(oid)) if _int(oid) else None
            return f"/admin/projects/{pid}/members" if link is not None and link.project_id == pid else None
        if kind == "absence" and pid is not None:
            return f"/admin/projects/{pid}/absences" if _int(oid) and db.get(Absence, _int(oid)) else None
        if kind == "project" and pid is not None:
            return f"/admin/projects/{pid}" if pid in self.projects else None
        if kind == "settings" and pid is None and self.viewer.owner:
            return "/admin/settings"
        if kind == "settings" and pid is not None and pid in self.projects:
            return f"/admin/projects/{pid}/settings"
        return None

    def object_text(self, row) -> str | None:
        if row["object_type"] == "settings" and row["project_id"] is None:
            return self.t(P + "global_settings")
        if row["object_type"] in ("application", "scheduler") or row["action"].startswith("auth."):
            return None
        return row["object_label"] or None

    def project_text(self, row) -> str | None:
        pid = row["project_id"]
        if pid is None:
            return None
        project = self.projects.get(pid)
        return campaigns.campaign_name(project, self.lang) if project else self.t(P + "project_gone", id=pid)

    # -- the open detail
    def facts(self, row, object_text, object_href, project_text) -> list[tuple[str, Markup]]:
        t, meta, action = self.t, row["meta"] or {}, row["action"]
        out: list[tuple[str, Markup]] = []
        changes = self.changes(row)
        if changes and action not in ("access.invitation_joined",):
            items = Markup("").join(
                Markup('<li><span class="r16-field">{}</span><span class="r16-old">{}</span>'
                       '<span class="r16-arrow" aria-label="{}">→</span><span class="r16-new">{}</span></li>')
                .format(self.field(key), self.value(key, old), t(P + "changed_to"), self.value(key, new))
                for key, (old, new) in changes)
            out.append((t(P + "d.changes"), Markup('<ul class="r16-changes">{}</ul>').format(items)))
        kind = row["object_type"]
        obj = _link(object_href, _text_html(object_text)) if object_text else None
        period = self.period_label(meta.get("period_key"))
        if action.startswith("auth."):
            if action in ("auth.login", "auth.login_failed") and meta.get("method") in SIGN_IN_METHODS:
                out.append((t(P + "d.method"), escape(t(P + "method." + meta["method"]))))
            if meta.get("reason"):
                out.append((t(P + "d.reason"), escape(self.reason(meta["reason"]))))
            if row["ip"]:
                out.append((t(P + "d.ip"), Markup('<span class="r16-mono">{}</span>').format(row["ip"])))
            if action == "auth.login_failed" and row["actor_email"]:
                out.append((t(P + "d.account"), _email_html(row["actor_email"])))
        elif action == "system.mail_run":
            kinds = meta.get("by_kind") or {}
            if isinstance(kinds, dict) and kinds:
                words = [_plural(t, self.lang, P + "mail.kind." + k, int(n)) if k in MAIL_KINDS
                         else t(P + "mail.kind.other", n=int(n), kind=k) for k, n in kinds.items()]
                out.append((t(P + "d.mails"), escape(", ".join(words))))
            out.append((t(P + "d.result"), escape(self.subtitle(row) or "")))
        elif action in ("data.export_csv", "data.export_xlsx"):
            what = meta.get("what")
            fmt, rows = self.export_parts(row)
            label = t(P + "export.what." + (what if what in EXPORT_WHAT else "data"))
            out.append((t(P + "d.export"), escape(" · ".join(x for x in (label, fmt, rows) if x))))
            if meta.get("filter"):
                out.append((t(P + "d.filter"), escape(str(meta["filter"]))))
        elif action == "data.export_archive" and meta.get("month"):
            out.append((t(P + "d.month"), escape(self.month(meta["month"]))))
        elif kind == "answer" and obj is not None:
            inner = escape(" · ".join(x for x in (object_text, period) if x))
            out.append((t(P + "d.submission"), _link(object_href, inner)))
        elif kind == "questionnaire" and obj is not None:
            suffix = period or project_text
            out.append((t(P + "d.questionnaire"), obj + (Markup(" · {}").format(suffix) if suffix else "")))
        elif kind == "invitation_link" and obj is not None:
            out.append((t(P + "d.link"), obj + (Markup(" · {}").format(project_text) if project_text else "")))
            role = self.event_role(row)
            if role:
                out.append((t(P + "d.role"), escape(self.role(role))))
        elif kind == "member" and obj is not None:
            if action == "access.invitation_sent":
                role = self.event_role(row)
                out.append((t(P + "d.invited"), obj + (Markup(" · {}").format(self.role(role)) if role else "")))
            else:
                email = str(row["object_id"] or "")
                extra = Markup(" · {}").format(_email_html(email)) if "@" in email and email != object_text else ""
                out.append((t(P + "d.member"), obj + extra))
                if action == "access.invitation_joined" and self.event_role(row):
                    out.append((t(P + "d.role"), escape(self.role(self.event_role(row)))))
        elif kind == "absence" and obj is not None:
            start, end = _parse_day(meta.get("start")), _parse_day(meta.get("end"))
            days = datefmt.range_(start, end or start, t) if start else None
            out.append((t(P + "d.absence"), obj + (Markup(" · {}").format(days) if days else "")))
        elif kind == "account" and obj is not None:
            out.append((t(P + "d.account"), obj))
        if row["result"] == "denied" and meta.get("reason") and not action.startswith("auth."):
            out.append((t(P + "d.reason"), escape(self.reason(meta["reason"]))))
        local = self.local(row["occurred_at"])
        when = t(P + "fmt.when", wd=t(f"r9a.fmt.wd.{local.weekday()}"), d=local.day,
                 mon=t(f"r9a.fmt.mon.{local.month}"), y=local.year, time=local.strftime("%H:%M:%S"))
        utc = t(P + "fmt.utc", time=row["occurred_at"].strftime("%H:%M:%S"))
        out.append((t(P + "d.when"), Markup('{} <span class="r16-ref">{}</span>').format(when, utc)))
        # Mockup (journal.html): the reference is small, muted and monospace (.r16-ref.r16-mono)
        out.append((t(P + "d.reference"),
                    Markup('<span class="r16-ref r16-mono">{} · #{}</span>').format(row["action"], row["id"])))
        return out

    @staticmethod
    def object_cell(text: str | None, href: str | None) -> Markup:
        if not text:
            return Markup('<span class="r16-obj r16-none">—</span>')
        if href:
            return Markup('<a class="r16-obj" href="{}">{}</a>').format(href, _text_html(text))
        return Markup('<span class="r16-obj">{}</span>').format(_text_html(text))

    def who(self, row) -> dict:
        if row["actor_kind"] == "system":
            scheduler = row["action"] == "system.mail_run" or row["object_type"] == "scheduler"
            return {"system": True, "name": self.t(P + "who.system"),
                    "sub": self.t(P + ("who.scheduler" if scheduler else "who.app"))}
        email = row["actor_email"] or ""
        name = self.names.get(email) or email or "—"
        return {"system": False, "name": name, "email": email if name != email else None,
                "initials": _initials(name, email)}

    def event(self, row, open_id: int | None) -> dict:
        object_text = self.object_text(row)
        object_href = self.object_href(row) if object_text and row["object_type"] != "export" else None
        project_text = self.project_text(row)
        local = self.local(row["occurred_at"])
        return {"id": row["id"], "open": row["id"] == open_id, "local": local,
                "time": local.strftime("%H:%M"), "utc_iso": row["occurred_at"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                "who": self.who(row), "title": self.title(row), "sub": self.subtitle(row),
                "object": self.object_cell(object_text, object_href), "project": project_text,
                "badge": BADGES.get(row["result"], "warn"),
                "result": self.t(P + "result." + row["result"]) if row["result"] in BADGES else row["result"],
                "facts": self.facts(row, object_text, object_href, project_text)}

    def heading(self, day: date) -> str:
        t = self.t
        key = "fmt.dayhead" if day.year == self.today.year else "fmt.dayhead_year"
        text = t(P + key, wd=t(P + f"wd.{day.weekday()}"), d=day.day, mon=t(P + f"mon.{day.month}"), y=day.year)
        if day == self.today:
            return t(P + "day.today", day=text)
        if day == self.today - timedelta(days=1):
            return t(P + "day.yesterday", day=text)
        return _cap(text)

    def days(self, rows, open_id) -> list[dict]:
        out: list[dict] = []
        for row in rows:
            event = self.event(row, open_id)
            day = event["local"].date()
            if not out or out[-1]["day"] != day:
                out.append({"day": day, "heading": self.heading(day), "events": []})
            out[-1]["events"].append(event)
        return out


# --------------------------------------------------------------------------- archive

def _size(t, size: int) -> str:
    kb = size / 1024
    if kb < 1024:
        return t(P + "size.kb", n=max(1, round(kb)))
    return t(P + "size.mb", n=f"{kb / 1024:.1f}")


def _archive_rows(request: Request, present: Present) -> list[dict]:
    return [{"month": present.month(month), "key": month, "file": path.name, "size": _size(present.t, size),
             "sent": sent} for month, path, size, sent in audit.archives(request.app.state.settings)]


# --------------------------------------------------------------------------- routes

@router.get("/admin/activity")
def activity_log(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
    settings = request.app.state.settings
    viewer = _viewer(request, db, user)
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    options = _options(db, viewer, settings, lang)
    f = _filters(request, options, viewer)
    tz = ZoneInfo(settings.timezone)
    query = _audit_filters(f, tz, PAGE_SIZE)
    rows, total = audit.query(db, viewer.email, settings, query, f.page)
    pages = max(1, -(-total // PAGE_SIZE))
    if f.page > pages:                       # a stale "Older" link after the log changed: show the last page
        f.page = pages
        rows, total = audit.query(db, viewer.email, settings, query, f.page)
    present = Present(request, db, viewer, rows)
    first = (f.page - 1) * PAGE_SIZE + 1 if total else 0
    last = min(total, f.page * PAGE_SIZE)
    log.info("activity log: viewer=%s scope=%s filters=%s page=%s shown=%s total=%s", viewer.email,
             "all" if viewer.owner else sorted(viewer.allowed), f.params(), f.page, len(rows), total)
    return render(request, "admin9/activity_log.html", {
        "v": {"owner": viewer.owner, "filters": f, "options": options, "total": total, "pages": pages,
              "days": present.days(rows, f.open_id),
              "count": _plural(t, lang, P + "count", total) if total else t(P + "count.none"),
              "summary": " · ".join(_summary(t, f, options, viewer, settings)),
              "export_url": f.url("/admin/activity.csv") if total else None,
              "clear_url": "/admin/activity",
              "newer_url": f.url(page=f.page - 1 if f.page > 2 else None) if f.page > 1 else None,
              "older_url": f.url(page=f.page + 1) if f.page < pages else None,
              "page_info": t(P + "pager.info", p=f.page, n=pages, a=first, b=last, total=total),
              "all_shown": _plural(t, lang, P + "pager.all", total) if total else "",
              "archives": _archive_rows(request, present) if viewer.owner else None},
    })


CSV_COLUMNS = ("id", "occurred_at_utc", "local_time", "actor_email", "actor_kind", "action", "group", "event",
               "details", "object_type", "object_id", "object_label", "project_id", "project", "result", "ip",
               "changes", "meta")


@router.get("/admin/activity.csv")
def activity_csv(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
    settings = request.app.state.settings
    viewer = _viewer(request, db, user)
    t, lang = request.app.state.ctx.t_for(request), request_lang(request)
    options = _options(db, viewer, settings, lang)
    f = _filters(request, options, viewer)
    tz = ZoneInfo(settings.timezone)
    query = _audit_filters(f, tz, EXPORT_BATCH)
    rows: list[dict] = []
    page, total = 1, None
    while total is None or len(rows) < total:
        batch, total = audit.query(db, viewer.email, settings, query, page)
        if not batch:
            break
        rows.extend(batch)
        page += 1
    present = Present(request, db, viewer, rows)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        local = present.local(row["occurred_at"])
        writer.writerow([_safe(value) for value in (
            row["id"], row["occurred_at"].strftime("%Y-%m-%d %H:%M:%S"), local.strftime("%Y-%m-%d %H:%M:%S"),
            row["actor_email"] or "", row["actor_kind"], row["action"], row["group"], present.title(row),
            present.subtitle(row) or "", row["object_type"] or "", row["object_id"] or "",
            row["object_label"] or "", row["project_id"] if row["project_id"] is not None else "",
            present.project_text(row) or "", row["result"], row["ip"] or "",
            json.dumps(row["changes"], ensure_ascii=False) if row["changes"] else "",
            json.dumps(row["meta"], ensure_ascii=False, default=str) if row["meta"] else "")])
    # The export is itself an audited event (w1's data.export_csv), committed before the file leaves.
    t_en = request.app.state.ctx.translations.translator("en")
    period = datefmt.range_(f.start, f.end, t_en)
    audit.record(db, "data.export_csv", actor_email=viewer.email, object_type="export",
                 object_label=f"{t_en(P + 'export.what.activity_log')}, {period}",
                 project_id=int(f.project) if f.project not in ("", "none") else None,
                 meta={"format": "CSV", "what": "activity_log", "rows": len(rows),
                       "filter": " · ".join(_summary(t_en, f, options, viewer, settings))},
                 occurred_at=request.app.state.ctx.now())
    db.commit()
    log.info("activity log export: viewer=%s filters=%s rows=%s", viewer.email, f.params(), len(rows))
    name = f"activity-log-{request.app.state.ctx.today().isoformat()}.csv"
    return Response(("﻿" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/admin/activity/archive")
def activity_archive(request: Request, user=Depends(require_user), db: Session = Depends(get_db)):
    settings = request.app.state.settings
    viewer = _viewer(request, db, user)
    if not viewer.owner:
        raise request.app.state.ctx.Denied("forbidden")
    month = request.query_params.get("month") or ""
    if not _MONTH.fullmatch(month):
        raise request.app.state.ctx.NotFound()
    # Only a file the archive listing itself returns is ever served; the request supplies the month alone.
    found = next(((path, size, sent) for key, path, size, sent in audit.archives(settings) if key == month), None)
    if found is None:
        raise request.app.state.ctx.NotFound()
    path, size, _sent = found
    audit.record(db, "data.export_archive", actor_email=viewer.email, object_type="export",
                 object_label=path.name, meta={"format": "JSONL.GZ", "month": month, "size": size},
                 occurred_at=request.app.state.ctx.now())
    db.commit()
    log.info("activity log archive download: viewer=%s month=%s size=%s", viewer.email, month, size)
    return FileResponse(path, media_type="application/gzip", filename=path.name)
