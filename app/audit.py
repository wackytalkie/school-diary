"""Append-only activity-log recording, visibility and archive discovery."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
from contextvars import ContextVar
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs

from sqlalchemy import and_, event, func, inspect as sa_inspect, or_, select
from sqlalchemy.orm import Session

from .db import AuditEvent, Campaign, ProjectMember, User, utcnow

log = logging.getLogger(__name__)


ACTION_GROUPS: dict[str, str] = {
    # Authentication
    "auth.login": "authentication", "auth.login_failed": "authentication",
    "auth.logout": "authentication", "auth.password_reset_requested": "authentication",
    "auth.password_reset_done": "authentication", "auth.sessions_ended": "authentication",
    "auth.password_changed": "authentication",   # r16 w6: /auth/account and the owner's backup password
    # People and access
    "access.invitation_sent": "people", "access.invitation_joined": "people",
    "access.invitation_submitted": "people",
    "access.member_added": "people", "access.member_removed": "people",
    "access.role_changed": "people", "access.teacher_subjects_changed": "people",
    "access.account_blocked": "people", "access.account_unblocked": "people",
    "access.administrator_added": "people", "access.administrator_removed": "people",
    "access.owner_transferred": "people", "access.permissions_changed": "people",
    # Questionnaires
    "questionnaire.created": "questionnaires", "questionnaire.changed": "questionnaires",
    "questionnaire.launched": "questionnaires", "questionnaire.cancelled": "questionnaires",
    "questionnaire.archived": "questionnaires", "questionnaire.restored": "questionnaires",
    "questionnaire.copied": "questionnaires", "questionnaire.deleted": "questionnaires",
    # Answers / attendance
    "answer.submitted": "answers", "answer.edited": "answers", "answer.deleted": "answers",
    "answer.no_lesson": "answers", "answer.no_lesson_removed": "answers",
    "absence.recorded": "answers", "absence.changed": "answers", "absence.removed": "answers",
    # Projects and settings
    "project.created": "projects", "project.changed": "projects", "project.archived": "projects",
    "project.restored": "projects", "project.copied": "projects", "project.deleted": "projects",
    "settings.domain_rules_changed": "settings", "settings.notification_recipients_changed": "settings",
    "settings.chart_access_changed": "settings", "settings.global_changed": "settings",
    "settings.test_mail_sent": "settings",       # r16 w6: "Send test mail" (was logged as a recipients change)
    # Exports / system
    "data.export_csv": "exports", "data.export_xlsx": "exports",
    "data.export_archive": "exports",  # r16 w4: owner downloads one archived month from the Activity log
    "system.mail_run": "system", "system.startup": "system",
    # Remaining mutations in the existing product (kept visible in the closest screen group).
    "student.created": "people", "student.changed": "people",
    "invitation_link.created": "people", "invitation_link.revoked": "people",
    "holiday.changed": "settings", "list.changed": "settings",
    "analysis.saved": "settings", "analysis.changed": "settings", "analysis.deleted": "settings",
    "account.preferences_changed": "settings", "account.changed": "people",
}

_SIGN_IN_ACTIONS = {"auth.login", "auth.login_failed"}
_RESULTS = {"ok", "denied", "error"}
_KINDS = {"user", "system"}
_http_audit_context: ContextVar[dict[str, Any] | None] = ContextVar("http_audit_context", default=None)


def _immutable(_mapper, _connection, _target):
    raise ValueError("audit events are append-only")


event.listen(AuditEvent, "before_update", _immutable)
event.listen(AuditEvent, "before_delete", _immutable)


JSON_LIMIT = 8000


class AuditTooLarge(ValueError):
    """The JSON of one event field exceeds JSON_LIMIT; record() stores a shortened form instead."""


def _json_value(value: Any, *, limit: int = JSON_LIMIT) -> Any:
    """Return bounded JSON data and reject common answer-content containers."""
    if value is None:
        return None
    forbidden = {"answer", "answers", "answer_content", "content", "response", "responses"}

    def check(item: Any) -> None:
        if isinstance(item, Mapping):
            if any(str(key).strip().lower() in forbidden for key in item):
                raise ValueError("answer content is forbidden in audit events")
            for nested in item.values():
                check(nested)
        elif isinstance(item, (list, tuple)):
            for nested in item:
                check(nested)

    check(value)
    encoded = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    if len(encoded) > limit:
        raise AuditTooLarge("audit JSON is too large")
    return json.loads(encoded)


def _bounded(value: Mapping[str, Any], what: str, action: str) -> Any:
    """r16 w6 (review 12): an oversized diff or meta never fails the caller's transaction; the event keeps the
    field names only, marked as shortened (answer-like keys still raise: that is a programming error)."""
    try:
        return _json_value(dict(value))
    except AuditTooLarge:
        keys = sorted(str(key)[:64] for key in value)
        log.warning("audit: %s of %s too large (%d keys), stored shortened", what, action, len(keys))
        return _json_value({"_shortened": True, "keys": keys[:40]})


def _clean_ip(value: str | None) -> str | None:
    if not value:
        return None
    raw = value.strip()
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def record(
    db: Session,
    action: str,
    *,
    actor_email: str | None = None,
    actor_kind: str | None = None,
    object_type: str | None = None,
    object_id: Any = None,
    object_label: str | None = None,
    project_id: int | None = None,
    result: str = "ok",
    ip: str | None = None,
    changes: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> AuditEvent:
    """Append an event to *db* without committing; it joins the caller transaction."""
    action = str(action).strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+", action):
        raise ValueError("invalid audit action")
    kind = actor_kind or ("user" if actor_email else "system")
    if kind not in _KINDS or result not in _RESULTS:
        raise ValueError("invalid audit event enum")
    email = actor_email.strip().lower() if actor_email else None
    if kind == "system":
        email = None
    # IP addresses are deliberately impossible to persist on non-sign-in events.
    source_ip = _clean_ip(ip) if action in _SIGN_IN_ACTIONS else None
    event_row = AuditEvent(
        occurred_at=occurred_at or utcnow(), actor_email=email, actor_kind=kind, action=action,
        object_type=str(object_type)[:48] if object_type else None,
        object_id=str(object_id)[:96] if object_id is not None else None,
        object_label=str(object_label)[:300] if object_label else None,
        project_id=project_id, result=result, ip=source_ip,
        changes=_bounded(changes, "changes", action) if changes else None,
        meta=_bounded(meta, "meta", action) if meta else None,
    )
    db.add(event_row)
    return event_row


def record_independent(sessionmaker, action: str, **kwargs) -> AuditEvent:
    """Commit an event in its own transaction (failed sign-in / denied action paths)."""
    with sessionmaker() as db:
        row = record(db, action, **kwargs)
        db.commit()
        return row


def export_filter(params: Mapping[str, Any]) -> str:
    """The filter of an export as one readable line ("from: 2026-12-01 · stage: 4"); empty values left out."""
    parts = []
    for key in sorted(params):
        values = params[key] if isinstance(params[key], (list, tuple)) else [params[key]]
        shown = ", ".join(str(value) for value in values if value not in (None, ""))
        if shown:
            parts.append(f"{key}: {shown}")
    return " · ".join(parts)[:500]


def record_export(db: Session, action: str, *, actor_email: str, what: str, fmt: str, rows: int,
                  filter_text: str, project_id: int | None = None, label: str | None = None) -> AuditEvent:
    """r16 w6 (review 8): an export records itself from inside its route, after the route checked access, with the
    number of rows and the filter. ``project_id`` is only ever a project the route has already authorised."""
    return record(db, action, actor_email=actor_email, object_type="export", object_label=label,
                  project_id=project_id,
                  meta={"format": fmt, "what": what, "rows": int(rows), "filter": filter_text})


def visible_projects(db: Session, viewer_email: str, settings) -> set[int] | None:
    """None means owner/global visibility; otherwise project-admin ids only."""
    from . import admins
    email = (viewer_email or "").strip().lower()
    if admins.is_owner(email, settings, db):
        return None
    return set(db.scalars(select(ProjectMember.project_id).where(
        ProjectMember.email == email, ProjectMember.is_admin.is_(True))).all())


def _date_bound(value: Any, *, end: bool = False) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date):
        return datetime.combine(value, time.max if end else time.min)
    try:
        parsed = date.fromisoformat(str(value))
    except ValueError:
        return None
    return datetime.combine(parsed, time.max if end else time.min)


_PERSON_OBJECTS = ("member", "account")


def _many(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(item) for item in value]
    return [str(value)]


def visible_people(db: Session, viewer_email: str, settings) -> list[str]:
    """r16 w4: e-mails that appear in the events the viewer may see (actors, and members/accounts acted on)."""
    allowed = visible_projects(db, viewer_email, settings)
    if allowed is not None and not allowed:
        return []
    stmt = select(AuditEvent.actor_email, AuditEvent.object_type, AuditEvent.object_id, AuditEvent.object_label)
    if allowed is not None:
        stmt = stmt.where(AuditEvent.project_id.in_(allowed))
    found: set[str] = set()
    for actor, object_type, object_id, object_label in db.execute(stmt.distinct()).all():
        if actor:
            found.add(actor.strip().lower())
        if object_type in _PERSON_OBJECTS:
            for value in (object_id, object_label):
                if value and "@" in value:
                    found.add(value.strip().lower())
    return sorted(found)


def query(db: Session, viewer_email: str, settings, filters: Mapping[str, Any] | None = None,
          page: int = 1) -> tuple[list[dict[str, Any]], int]:
    """Return newest-first visible rows and total; accepts the screen's optional filters."""
    filters = filters or {}
    allowed = visible_projects(db, viewer_email, settings)
    stmt = select(AuditEvent)
    if allowed is not None:
        if not allowed:
            return [], 0
        stmt = stmt.where(AuditEvent.project_id.in_(allowed))
    if filters.get("project_id") not in (None, "", "all"):
        try:
            project_id = int(filters["project_id"])
        except (TypeError, ValueError):
            project_id = -1
        stmt = stmt.where(AuditEvent.project_id == project_id)
    if filters.get("without_project"):
        # r16 w4: "Without a project" (sign-ins, global settings, system). A project admin's visibility
        # clause above already excludes these rows, so for them this can only return nothing.
        stmt = stmt.where(AuditEvent.project_id.is_(None))
    if filters.get("action"):
        stmt = stmt.where(AuditEvent.action == str(filters["action"]))
    if filters.get("result"):
        # One value or several (r16 w4: "Failures only" = denied + error).
        stmt = stmt.where(AuditEvent.result.in_(_many(filters["result"])))
    if filters.get("actor"):
        stmt = stmt.where(AuditEvent.actor_email == str(filters["actor"]).strip().lower())
    if filters.get("actor_kind"):
        stmt = stmt.where(AuditEvent.actor_kind == str(filters["actor_kind"]))
    if filters.get("person"):
        # r16 w4: a person = who acted, or the member/account the event is about.
        person = str(filters["person"]).strip().lower()
        stmt = stmt.where(or_(AuditEvent.actor_email == person, and_(
            AuditEvent.object_type.in_(_PERSON_OBJECTS),
            or_(func.lower(AuditEvent.object_id) == person, func.lower(AuditEvent.object_label) == person))))
    if filters.get("group"):
        # One group or several (r16 w4: the screen's "Projects and settings" = projects + settings).
        groups = set(_many(filters["group"]))
        actions = [key for key, group in ACTION_GROUPS.items() if group in groups]
        stmt = stmt.where(AuditEvent.action.in_(actions or ["__none__"]))
    start, end = _date_bound(filters.get("from")), _date_bound(filters.get("to"), end=True)
    if start is not None:
        stmt = stmt.where(AuditEvent.occurred_at >= start)
    if end is not None:
        stmt = stmt.where(AuditEvent.occurred_at <= end)
    search = str(filters.get("q") or filters.get("search") or "").strip()
    if search:
        like = f"%{search}%"
        stmt = stmt.where(or_(AuditEvent.actor_email.ilike(like), AuditEvent.action.ilike(like),
                              AuditEvent.object_label.ilike(like)))
    total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    try:
        page_number = max(1, int(page))
    except (TypeError, ValueError):
        page_number = 1
    try:
        per_page = min(200, max(1, int(filters.get("per_page", 50))))
    except (TypeError, ValueError):
        per_page = 50
    events = list(db.scalars(stmt.order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
                             .offset((page_number - 1) * per_page).limit(per_page)).all())
    project_ids = {row.project_id for row in events if row.project_id is not None}
    projects = {row.id: row for row in db.scalars(select(Campaign).where(Campaign.id.in_(project_ids))).all()} \
        if project_ids else {}
    rows = []
    for row in events:
        project = projects.get(row.project_id)
        rows.append({
            "id": row.id, "occurred_at": row.occurred_at,
            "actor": row.actor_email, "actor_email": row.actor_email, "actor_kind": row.actor_kind,
            "action": row.action, "group": ACTION_GROUPS.get(row.action, row.action.split(".", 1)[0]),
            "object_type": row.object_type, "object_id": row.object_id, "object_label": row.object_label,
            "project": ({"id": project.id, "name": _label(project.name)} if project else None),
            "project_id": row.project_id, "result": row.result, "ip": row.ip,
            "changes": row.changes or {}, "meta": row.meta or {},
        })
    return rows, total


def archive_dir(settings) -> Path:
    return Path(settings.database_path).resolve().parent / "audit"


# r16 w6 (review 19): digest of each archive file, keyed by (path, mtime_ns, size); a rewritten file re-hashes.
_DIGESTS: dict[tuple[str, int, int], str] = {}


def _file_sha256(path: Path, mtime_ns: int, size: int) -> str:
    key = (str(path), mtime_ns, size)
    digest = _DIGESTS.get(key)
    if digest is None:
        hasher = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                hasher.update(chunk)
        digest = hasher.hexdigest()
        _DIGESTS[key] = digest
    return digest


def marker_digest(marker: Path) -> str | None:
    """First token of a ``.sent`` marker, or None when it is missing or cannot be read.

    r16 w6 (review 1): the marker is written by root's cron; a marker the app user cannot read means
    "not sent" (logged), never an error page."""
    try:
        text = marker.read_text(encoding="ascii", errors="ignore")
    except FileNotFoundError:
        return None
    except OSError as exc:
        log.warning("audit archive: cannot read marker %s (%s); treated as not sent", marker.name, exc)
        return None
    tokens = text.strip().split()
    return tokens[0] if tokens else None


def archives(settings) -> list[tuple[str, Path, int, bool]]:
    """List archive months newest first; sent is a matching SHA-256 marker."""
    root = archive_dir(settings)
    found = []
    for path in root.glob("audit-????-??.jsonl.gz") if root.is_dir() else ():
        month = path.name[6:13]
        try:
            info = path.stat()
        except OSError as exc:
            log.warning("audit archive: cannot stat %s (%s); left out", path.name, exc)
            continue
        expected = marker_digest(Path(str(path) + ".sent"))
        sent = False
        if expected is not None:
            try:
                sent = expected == _file_sha256(path, info.st_mtime_ns, info.st_size)
            except OSError as exc:
                log.warning("audit archive: cannot read %s (%s); treated as not sent", path.name, exc)
        found.append((month, path, info.st_size, sent))
    return sorted(found, key=lambda item: item[0], reverse=True)


# --------------------------------------------------------------------------- HTTP inventory

def _route_action(method: str, path: str, form: Mapping[str, list[str]]) -> tuple[str | None, str | None]:
    """Map every current mutating HTTP route to an audit action and object type.

    Exports are not mapped here: each export route records itself, after its own access check, with the row
    count and the filter (``record_export``)."""
    if method == "GET":
        if path == "/auth/callback":
            return "auth.login", "account"
        return None, None
    if method != "POST":
        return None, None

    exact = {
        "/auth/login": ("auth.login", "account"),
        "/auth/logout": ("auth.logout", "account"),
        "/auth/forgot": ("auth.password_reset_requested", "account"),
        "/auth/reset": ("auth.password_reset_done", "account"),
        "/auth/invite": ("auth.login", "account"),
        "/auth/account": ("auth.password_changed", "account"),
        "/account/preferences": ("account.preferences_changed", "account"),
        "/account/backup-password": ("auth.password_changed", "account"),
        "/admin/projects": ("project.created", "project"),
        "/admin/settings/domains": ("settings.domain_rules_changed", "settings"),
        "/admin/settings/login": ("settings.global_changed", "settings"),
        "/admin/settings/label": ("settings.global_changed", "settings"),
        "/admin/settings/recipients": ("settings.notification_recipients_changed", "settings"),
        "/admin/settings/test-mail": ("settings.test_mail_sent", "settings"),
        "/admin/settings/holidays": ("holiday.changed", "holiday"),
        "/admin/owner/transfer": ("access.owner_transferred", "account"),
        "/admin/teachers/invite": ("access.invitation_sent", "account"),
        "/admin/absences": ("absence.recorded", "absence"),
        "/absences": ("absence.recorded", "absence"),
    }
    if path in exact:
        return exact[path]
    patterns: tuple[tuple[str, str, str], ...] = (
        (r"/join/[^/]+(?:/google)?", "access.invitation_submitted", "member"),
        (r"/entries/\d+/delete", "answer.deleted", "answer"),
        (r"/entries/\d+", "answer.edited", "answer"),
        (r"/fill/\d+/no-lesson/undo", "answer.no_lesson_removed", "answer"),
        (r"/fill/\d+/no-lesson", "answer.no_lesson", "answer"),
        (r"/fill/\d+", "answer.submitted", "answer"),
        (r"/absences/\d+/delete", "absence.removed", "absence"),
        (r"/absences/\d+", "absence.changed", "absence"),
        (r"/admin/projects/\d+/absences/\d+/delete", "absence.removed", "absence"),
        (r"/admin/projects/\d+/absences/\d+/edit", "absence.changed", "absence"),
        (r"/admin/projects/\d+/absences", "absence.recorded", "absence"),
        (r"/admin/students/new", "student.created", "student"),
        (r"/admin/students/\d+", "student.changed", "student"),
        (r"/admin/projects/\d+/copy", "project.copied", "project"),
        (r"/admin/projects/\d+/delete", "project.deleted", "project"),
        (r"/admin/projects/\d+/archive", "project.archived", "project"),
        (r"/admin/projects/\d+/restore", "project.restored", "project"),
        (r"/admin/projects/\d+/cancel", "project.changed", "project"),
        (r"/admin/projects/\d+", "project.changed", "project"),
        (r"/admin/projects/\d+/settings", "project.changed", "project"),
        (r"/admin/projects/\d+/(?:schedule|final-thanks)", "project.changed", "project"),
        (r"/admin/projects/\d+/stages", "questionnaire.created", "questionnaire"),
        (r"/admin/projects/\d+/questionnaires(?:/new)?", "questionnaire.created", "questionnaire"),
        (r"/admin/stages/\d+/delete", "questionnaire.deleted", "questionnaire"),
        (r"/admin/stages/\d+/archive", "questionnaire.archived", "questionnaire"),
        (r"/admin/stages/\d+/restore", "questionnaire.restored", "questionnaire"),
        (r"/admin/stages/\d+/duplicate", "questionnaire.copied", "questionnaire"),
        (r"/admin/stages/\d+/launch", "questionnaire.launched", "questionnaire"),
        (r"/admin/stages/\d+(?:/.*)?", "questionnaire.changed", "questionnaire"),
        (r"/admin/questions(?:/\d+)?(?:/.*)?", "questionnaire.changed", "questionnaire"),
        (r"/admin/projects/\d+/questionnaire-structure/.*", "questionnaire.changed", "questionnaire"),
        (r"/admin/projects/\d+/members/invite", "access.invitation_sent", "account"),
        (r"/admin/projects/\d+/members/[^/]+/remove", "access.member_removed", "member"),
        (r"/admin/projects/\d+/members/[^/]+/role", "access.role_changed", "member"),
        (r"/admin/projects/\d+/members/[^/]+/subjects", "access.teacher_subjects_changed", "member"),
        (r"/admin/projects/\d+/members/[^/]+/(?:access|resend)", "access.permissions_changed", "member"),
        (r"/admin/projects/\d+/members/access", "access.permissions_changed", "member"),
        (r"/admin/projects/\d+/members/recipients(?:/\d+/delete)?",
         "settings.notification_recipients_changed", "recipient"),
        (r"/admin/projects/\d+/invitation-links", "invitation_link.created", "invitation_link"),
        (r"/admin/projects/\d+/invitation-links/\d+/revoke", "invitation_link.revoked", "invitation_link"),
        (r"/admin/projects/\d+/settings/test-mail", "settings.test_mail_sent", "settings"),
        (r"/admin/teachers/\d+/block", "access.account_blocked", "account"),
        (r"/admin/teachers/\d+/unblock", "access.account_unblocked", "account"),
        (r"/admin/teachers/\d+/(?:resend|link)", "access.invitation_sent", "account"),
        (r"/admin/users/\d+/block", "access.account_blocked", "account"),
        (r"/admin/users/\d+/unblock", "access.account_unblocked", "account"),
        (r"/admin/users/\d+/resend", "access.invitation_sent", "account"),
        (r"/admin/users/\d+", "account.changed", "account"),
        (r"/admin/teachers/\d+/admin", "access.administrator_added", "account"),
        (r"/admin/teachers/\d+/admin/remove", "access.administrator_removed", "account"),
        (r"/admin/teachers/\d+/role", "access.role_changed", "account"),
        (r"/admin/teachers/[^/]+/subjects", "access.teacher_subjects_changed", "account"),
        (r"/admin/settings/recipients/\d+/delete", "settings.notification_recipients_changed", "settings"),
        (r"/admin/settings/holidays/.*", "holiday.changed", "holiday"),
        (r"/admin/absences/\d+/delete", "absence.removed", "absence"),
        (r"/admin/settings/lists/.*", "list.changed", "list"),
        (r"/projects/\d+/dynamics/views", "analysis.saved", "analysis"),
        (r"/projects/\d+/dynamics/views/\d+/delete", "analysis.deleted", "analysis"),
        (r"/projects/\d+/dynamics/views/\d+/.*", "analysis.changed", "analysis"),
    )
    for pattern, action, kind in patterns:
        if re.fullmatch(pattern, path):
            if action == "questionnaire.launched" and (form.get("launch_choice") or ["launch"])[0] != "launch":
                return None, None
            # The invite page's "Invitation link" mode creates a link, it sends no invitation (review 18).
            if path.endswith("/members/invite") and (form.get("mode") or [""])[0] == "link":
                return "invitation_link.created", "invitation_link"
            # Draft navigation/autosave is not a submitted answer.
            if action == "answer.submitted":
                posted = (form.get("action") or [""])[0]
                if posted in {"autosave", "review", "save", "continue", "back"}:
                    return None, None
            return action, kind
    return None, None


def _ids(path: str) -> dict[str, int]:
    out = {}
    for name, pattern in (("cid", r"/admin/projects/(\d+)"), ("sid", r"/admin/stages/(\d+)"),
                          ("cid", r"/projects/(\d+)"),
                          ("sid", r"/fill/(\d+)"), ("entry", r"/entries/(\d+)"),
                          ("qid", r"/admin/questions/(\d+)"), ("aid", r"/absences/(\d+)"),
                          ("student", r"/admin/students/(\d+)"),
                          ("account", r"/admin/(?:users|teachers)/(\d+)")):
        match = re.match(pattern, path)
        if match:
            out[name] = int(match.group(1))
    return out


def _label(value: Any) -> str | None:
    if isinstance(value, dict):
        return next((str(value.get(code)).strip() for code in ("en", "fr", "lt") if value.get(code)), None)
    return str(value)[:300] if value else None


def _target_context(db: Session, path: str, object_type: str | None) -> dict[str, Any]:
    """Resolve visibility context and safe snapshots before/after a request."""
    from .db import (Entry, GlobalDomainRule, NotifyRecipient, ProjectChartAccess, ProjectDomainRule,
                     ProjectNotifyRecipient, Question, Setting, Stage)
    found = _ids(path)
    pid, oid, label = found.get("cid"), None, None
    if "sid" in found:
        stage = db.get(Stage, found["sid"])
        if stage is not None:
            pid, oid, label = stage.campaign_id, stage.id, _label(stage.name)
    elif "entry" in found:
        entry = db.get(Entry, found["entry"])
        stage = db.get(Stage, entry.stage_id) if entry and entry.stage_id else None
        pid, oid, label = (stage.campaign_id if stage else None), found["entry"], _label(stage.name) if stage else None
    elif "qid" in found:
        question = db.get(Question, found["qid"])
        stage = db.get(Stage, question.stage_id) if question and question.stage_id else None
        pid, oid, label = (stage.campaign_id if stage else None), found["qid"], _label(stage.name) if stage else None
    else:
        oid = next(iter(found.values()), None)
    if pid is not None and label is None:
        project = db.get(Campaign, pid)
        label = _label(project.name) if project else None
    state: dict[str, Any] = {}
    if object_type == "project" and pid is not None:
        project = db.get(Campaign, pid)
        if project:
            state = {"name": project.name, "start_date": project.start_date, "end_date": project.end_date,
                     "status": project.status, "archived": project.archived_at is not None,
                     "public_holidays": project.public_holidays,
                     "holiday_series_id": project.holiday_series_id}
    elif object_type == "questionnaire" and ("sid" in found or "qid" in found):
        stage = db.get(Stage, found["sid"]) if "sid" in found else (
            db.get(Stage, db.get(Question, found["qid"]).stage_id)
            if db.get(Question, found["qid"]) is not None else None)
        if stage:
            # r16 w6 (review 7): schedule fields, the respondents' addresses and the questions (id + label and a
            # digest of the definition; never answers) so an edit says what changed.
            state = {"name": stage.name, "start_date": stage.start_date, "end_date": stage.end_date,
                     "periodicity": stage.periodicity,
                     "respondents": sorted(row.email for row in stage.respondents),
                     "reminders_on": stage.reminders_on, "reminder_time": stage.reminder_time,
                     "max_reminders": stage.max_reminders, "late_days": stage.late_days,
                     "school_days_only": stage.school_days_only, "due_weekday": stage.due_weekday,
                     "period_mode": stage.period_mode, "max_days_back": stage.max_days_back,
                     "questions": _question_snapshot(db, stage.id),
                     "archived": stage.archived_at is not None, "setup_state": stage.setup_state}
    elif object_type in {"settings", "recipient"}:
        if pid is None:
            state = {f"setting.{row.key}": row.value for row in db.scalars(select(Setting)).all()}
            state.update({f"domains.{row.role}": row.domains
                          for row in db.scalars(select(GlobalDomainRule)).all()})
            state["notification_recipients"] = sorted(
                (row.email, row.lang) for row in db.scalars(select(NotifyRecipient)).all())
        else:
            state = {f"domains.{row.role}": row.domains for row in db.scalars(
                select(ProjectDomainRule).where(ProjectDomainRule.project_id == pid)).all()}
            state["notification_recipients"] = sorted(
                (row.email, row.lang) for row in db.scalars(select(ProjectNotifyRecipient).where(
                    ProjectNotifyRecipient.project_id == pid)).all())
            chart = db.get(ProjectChartAccess, pid)
            if chart:
                state["chart_access"] = {key: getattr(chart, key)
                                         for key in ("readers", "teachers", "parents", "student")}
    return {"project_id": pid, "object_id": oid, "object_label": label, "state": state}


def _question_snapshot(db: Session, stage_id: int) -> dict[str, list[str]]:
    """Question id -> [label, digest of the definition]. Labels are questionnaire design, not answers."""
    from .db import Question
    out: dict[str, list[str]] = {}
    columns = [column.key for column in Question.__table__.columns if column.key not in ("id", "created_at")]
    for question in db.scalars(select(Question).where(Question.stage_id == stage_id)).all():
        definition = json.dumps({key: getattr(question, key) for key in columns}, sort_keys=True, default=str)
        out[str(question.id)] = [_label(question.labels) or question.key,
                                 hashlib.sha256(definition.encode("utf-8")).hexdigest()[:12]]
    return out


def _question_changes(old: Mapping[str, list[str]], new: Mapping[str, list[str]]) -> list[list[str]] | None:
    """Only the questions added, removed or edited, each as "#id label"; the digest itself is never shown."""
    before, after = [], []
    for qid in sorted(set(old) | set(new), key=lambda value: int(value) if value.isdigit() else 0):
        if old.get(qid) == new.get(qid):
            continue
        if qid in old:
            before.append(f"#{qid} {old[qid][0]}")
        if qid in new:
            after.append(f"#{qid} {new[qid][0]}")
    return [before, after] if before or after else None


def _changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, list[Any]] | None:
    changed = {}
    for key in set(before) | set(after):
        old, new = before.get(key), after.get(key)
        if key == "questions":
            diff = _question_changes(old or {}, new or {})
            if diff:
                changed[key] = diff
        elif old != new:
            changed[key] = [old, new]
    return changed or None


# --------------------------------------------------------------------------- what a request really committed
#
# r16 w6 (review 3, 4, 6): the HTTP layer records a successful action only when the request committed a change.
# Each session that flushes inside a mapped request notes whether it carried rows other than audit events and other
# than the throttled ``User.last_seen`` touch; ``after_commit`` hands that to the request context. A commit of only
# ``last_seen`` (auth.current_user every 5 minutes) neither records nor consumes the event; a preview frame or an
# editor button that saves nothing records nothing.

_TRACK = "audit_tracking"


def _touched_project(obj: Any) -> int | None:
    if isinstance(obj, Campaign):
        return obj.id
    for name in ("project_id", "campaign_id"):
        value = getattr(obj, name, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _only_last_seen(obj: Any) -> bool:
    if not isinstance(obj, User):
        return False
    changed = {attr.key for attr in sa_inspect(obj).attrs if attr.history.has_changes()}
    return changed <= {"last_seen"}


def _tracking(session: Session) -> dict[str, Any] | None:
    context = _http_audit_context.get()
    if context is None:
        return None
    info = session.info.get(_TRACK)
    if info is None or info["context"] is not context:
        info = {"context": context, "real": False, "service": 0, "projects": set()}
        session.info[_TRACK] = info
    return info


@event.listens_for(Session, "before_flush")
def _note_flush(session: Session, _flush_context, _instances) -> None:
    info = _tracking(session)
    if info is None:
        return
    for obj in list(session.new) + list(session.deleted):
        if isinstance(obj, AuditEvent):
            info["service"] += obj in session.new
            continue
        info["real"] = True
        project = _touched_project(obj)
        if project is not None:
            info["projects"].add(project)
    for obj in session.dirty:
        if isinstance(obj, AuditEvent) or not session.is_modified(obj) or _only_last_seen(obj):
            continue
        info["real"] = True
        project = _touched_project(obj)
        if project is not None:
            info["projects"].add(project)


@event.listens_for(Session, "do_orm_execute")
def _note_bulk(state) -> None:
    if state.is_update or state.is_delete or getattr(state, "is_insert", False):
        info = _tracking(state.session)
        if info is not None:
            info["real"] = True


@event.listens_for(Session, "after_commit")
def _note_commit(session: Session) -> None:
    info = session.info.pop(_TRACK, None)
    if info is None:
        return
    context = info["context"]
    context["committed"] = context["committed"] or info["real"]
    context["service_events"] += info["service"]
    context["projects"] |= info["projects"]


@event.listens_for(Session, "after_soft_rollback")
def _note_rollback(session: Session, previous_transaction) -> None:
    if previous_transaction.parent is None:
        session.info.pop(_TRACK, None)


# --------------------------------------------------------------------------- HTTP middleware

_AUTH_PATHS = {"/auth/login", "/auth/logout", "/auth/forgot", "/auth/reset", "/auth/invite", "/auth/account",
               "/auth/callback"}
# A refusal of a signed-in person is recorded ("denied"); a refusal of an anonymous request never is.
_REFUSED = {400, 403, 404, 422}
_LOGIN_FAILED = {400, 401, 429}


def _state_value(scope, name: str):
    state = scope.get("state") or {}
    return state.get(name) if isinstance(state, dict) else getattr(state, name, None)


def _session_account(db: Session, session: Mapping[str, Any]) -> str | None:
    """E-mail of the account a session cookie really signs in (same rules as the package's current_account)."""
    uid = session.get("auth_uid")
    if not isinstance(uid, int) or isinstance(uid, bool):
        return None
    from baltcore_auth import Account
    account = db.get(Account, uid)
    if (account is None or account.blocked or account.status != "active"
            or session.get("auth_ver") != account.session_version):
        return None
    return account.email.strip().lower()


def _account_exists(db: Session, email: str) -> bool:
    from baltcore_auth import Account
    return db.scalar(select(Account.id).where(func.lower(Account.email) == email).limit(1)) is not None


def _member_of(db: Session, project_id: int | None, email: str | None) -> bool:
    if project_id is None or not email:
        return False
    return db.get(ProjectMember, (project_id, email.strip().lower())) is not None


class AuditHTTPMiddleware:
    """Records sign-ins, refusals of signed-in people and the changes requests really commit."""

    def __init__(self, app, *, sessionmaker):
        self.app, self.sessionmaker = app, sessionmaker

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        method, path = scope.get("method", "GET"), scope.get("path", "")
        if _route_action(method, path, {})[0] is None:
            # r16 w6 (review 11): unmapped requests pass through untouched (no buffering, original receive).
            return await self.app(scope, receive, send)
        form: dict[str, list[str]] = {}
        app_receive = receive
        if method == "POST":
            chunks, more, disconnect = [], True, None
            while more:
                message = await receive()
                if message["type"] == "http.disconnect":
                    disconnect = message
                    break
                if message["type"] != "http.request":
                    continue
                chunks.append(message.get("body", b""))
                more = message.get("more_body", False)
            body = b"".join(chunks)
            replayed = False

            async def replay():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    if disconnect is not None:
                        return disconnect
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()      # after the body: the server's own receive (disconnects pass)

            app_receive = replay
            content_type = dict(scope.get("headers") or []).get(b"content-type", b"").decode("latin-1")
            if body and content_type.startswith("application/x-www-form-urlencoded"):
                form = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
        action, object_type = _route_action(method, path, form)
        if action is None:
            return await self.app(scope, app_receive, send)

        before: dict[str, Any] = {"project_id": None, "object_id": None, "object_label": None, "state": {}}
        pre_actor = None
        try:
            with self.sessionmaker() as db:
                pre_actor = _session_account(db, scope.get("session") or {})
                before = _target_context(db, path, object_type)
        except Exception:  # noqa: BLE001 — the audit never stops the request
            log.exception("audit: snapshot before %s %s failed", method, path)
        context: dict[str, Any] = {"committed": False, "service_events": 0, "projects": set()}
        token = _http_audit_context.set(context)
        response: dict[str, Any] = {"status": 500, "location": ""}

        async def capture(message):
            if message["type"] == "http.response.start":
                response["status"] = int(message["status"])
                for key, value in message.get("headers") or []:
                    if key.lower() == b"location":
                        response["location"] = value.decode("latin-1")
            await send(message)

        try:
            await self.app(scope, app_receive, capture)
        finally:
            _http_audit_context.reset(token)
            try:
                self._record(scope, method, path, action, object_type, form, response, before, pre_actor, context)
            except Exception as exc:  # noqa: BLE001 — never break the user's action (review 12)
                log.exception("audit: recording %s %s failed", method, path)
                self._record_shortened(action, scope, pre_actor, response["status"], context, exc)

    # -- the decision, one log line per mapped request
    def _record(self, scope, method, path, action, object_type, form, response, before, pre_actor, context):
        status, location = response["status"], response["location"]
        user = _state_value(scope, "user")
        actor = (getattr(user, "email", None) or pre_actor or None)
        actor = actor.strip().lower() if actor else None
        outcome = "nothing"
        with self.sessionmaker() as db:
            if path in _AUTH_PATHS:
                outcome = self._auth_events(db, scope, path, action, form, status, location, pre_actor)
            elif context["service_events"]:
                outcome = "recorded by the route"
            elif context["committed"]:
                after = _target_context(db, path, object_type)
                target = after if after.get("object_id") is not None else before
                project = after.get("project_id") or before.get("project_id")
                touched = context["projects"]
                if project is None and len(touched) == 1:
                    project = next(iter(touched))
                if action.startswith("auth."):
                    project = None
                record(db, action, actor_email=actor, actor_kind="user", object_type=object_type,
                       object_id=target.get("object_id"), object_label=target.get("object_label"),
                       project_id=project, changes=_changes(before.get("state", {}), after.get("state", {})))
                if action == "access.account_blocked":
                    record(db, "auth.sessions_ended", actor_email=actor, object_type="account",
                           object_id=target.get("object_id"), meta={"reason": "account_blocked"})
                outcome = "ok"
            elif actor and (status in _REFUSED or status >= 500):
                result = "error" if status >= 500 else "denied"
                # The path's project only when the refused person belongs to it (no writing into other logs).
                project = before.get("project_id")
                project = project if _member_of(db, project, actor) and not action.startswith("auth.") else None
                record(db, action, actor_email=actor, actor_kind="user", object_type=object_type,
                       object_id=before.get("object_id"), object_label=before.get("object_label"),
                       project_id=project, result=result, meta={"status": status})
                outcome = result
            db.commit()
        log.info("audit http: %s %s action=%s status=%s actor=%s committed=%s route_events=%s recorded=%s",
                 method, path, action, status, "yes" if actor else "anonymous", context["committed"],
                 context["service_events"], outcome)

    def _auth_events(self, db, scope, path, action, form, status, location, pre_actor) -> str:
        """Sign-in events never carry a project. Failed sign-ins are the only refusals recorded without a
        signed-in actor (the typed address, or Google's verified claim)."""
        post_actor = _session_account(db, scope.get("session") or {})
        ip = (scope.get("client") or (None,))[0]
        typed = ((form.get("email") or [""])[0]).strip().lower()[:320] or None
        if path == "/auth/callback":
            claim = _state_value(scope, "audit_actor_email")
            if status < 400 and post_actor:
                record(db, "auth.login", actor_email=post_actor, object_type="account", ip=ip,
                       meta={"method": "google"})
                return "ok"
            if status >= 400 and claim:
                record(db, "auth.login_failed", actor_email=claim, object_type="account", ip=ip,
                       result="denied", meta={"method": "google"})
                return "denied"
        elif path == "/auth/login":
            if status < 400 and post_actor:
                record(db, "auth.login", actor_email=post_actor, object_type="account", ip=ip,
                       meta={"method": "password"})
                return "ok"
            if status in _LOGIN_FAILED and typed:
                meta = {"method": "password"}
                if status == 429:
                    meta["reason"] = "too_many_attempts"
                record(db, "auth.login_failed", actor_email=typed, object_type="account", ip=ip,
                       result="denied", meta=meta)
                return "denied"
        elif path == "/auth/invite":
            if status < 400 and post_actor:
                record(db, "auth.login", actor_email=post_actor, object_type="account", ip=ip,
                       meta={"method": "invite_link"})
                return "ok"
        elif path == "/auth/reset":
            if status < 400 and post_actor:
                record(db, "auth.password_reset_done", actor_email=post_actor, object_type="account",
                       object_label=post_actor)
                record(db, "auth.sessions_ended", actor_email=post_actor, object_type="account",
                       object_label=post_actor, meta={"reason": "password_reset"})
                return "ok"
        elif path == "/auth/forgot":
            if status == 200 and typed and _account_exists(db, typed):
                record(db, "auth.password_reset_requested", actor_email=typed, object_type="account",
                       object_label=typed)
                return "ok"
        elif path == "/auth/logout":
            if pre_actor:
                record(db, "auth.logout", actor_email=pre_actor, object_type="account", object_label=pre_actor)
                record(db, "auth.sessions_ended", actor_email=pre_actor, object_type="account",
                       object_label=pre_actor, meta={"reason": "sign_out"})
                return "ok"
        elif path == "/auth/account":
            if pre_actor and status == 303 and "saved=1" in location:
                record(db, "auth.password_changed", actor_email=pre_actor, object_type="account",
                       object_label=pre_actor, meta={"method": "account_page"})
                record(db, "auth.sessions_ended", actor_email=pre_actor, object_type="account",
                       object_label=pre_actor, meta={"reason": "password_changed"})
                return "ok"
            if pre_actor and status in (400, 429):
                record(db, "auth.password_changed", actor_email=pre_actor, object_type="account",
                       object_label=pre_actor, result="denied", meta={"status": status})
                return "denied"
        return "nothing"

    def _record_shortened(self, action, scope, pre_actor, status, context, exc) -> None:
        """Last resort after a failed recording: the action, who and the error type, nothing else (same rules:
        a committed change, or a refusal of a signed-in person)."""
        try:
            user = _state_value(scope, "user")
            actor = getattr(user, "email", None) or pre_actor
            if context["service_events"] and not action.startswith("auth."):
                return
            if context["committed"]:
                result = "ok"
            elif actor and (status in _REFUSED or status >= 500):
                result = "error" if status >= 500 else "denied"
            else:
                return
            with self.sessionmaker() as db:
                record(db, action, actor_email=actor, actor_kind="user", result=result,
                       meta={"audit_error": type(exc).__name__, "status": status})
                db.commit()
        except Exception:  # noqa: BLE001
            log.exception("audit: shortened event for %s not recorded either", action)


def install_http_audit(app) -> None:
    """Install before SessionMiddleware so the latter exposes its trusted client/session state to us."""
    app.add_middleware(AuditHTTPMiddleware, sessionmaker=app.state.sessionmaker)


def instrument_auth(auth_service) -> None:
    """Expose the verified Google claim to the HTTP audit layer without changing the auth package."""
    original = auth_service.google_login

    def google_login(db, claims, lang, request=None):
        if request is not None and isinstance(claims, dict):
            email = str(claims.get("email") or "").strip().lower()
            if email:
                request.state.audit_actor_email = email
        return original(db, claims, lang, request=request)

    auth_service.google_login = google_login
