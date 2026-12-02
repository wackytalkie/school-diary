"""Shared round-7 navigation context for respondent and management layouts."""
from __future__ import annotations

from datetime import date

from sqlalchemy import select

from .db import Campaign, Question, Stage, StageRespondent, Student
from .fill import fill_overview
from .roles import PARENT, RESPONDENT_ROLES, norm

ADMIN_TABS = (
    ("projects", "nav.projects", "/admin/campaigns"),
    ("summary", "nav.summary", "/admin"),
    ("users", "nav.users", "/admin/teachers"),
    ("absences", "nav.absences", "/admin/absences"),
    ("settings", "nav.settings", "/admin/settings"),
)
READER_TABS = (
    ("entries", "nav.entries", "/reader/entries"),
    ("calendar", "nav.calendar", "/reader/calendar"),
    ("charts", "r7e.nav.dynamics", "/reader/charts"),
)


def project_id_for(db, *, project_id: int | None = None, sid: int | None = None,
                   qid: int | None = None) -> int | None:
    """Resolve the project carried by a project, questionnaire or question URL."""
    if project_id is not None:
        return project_id if db.get(Campaign, project_id) is not None else None
    stage = db.get(Stage, sid) if sid is not None else None
    if stage is None and qid is not None:
        question = db.get(Question, qid)
        stage = db.get(Stage, question.stage_id) if question and question.stage_id else None
    return stage.campaign_id if stage is not None else None


def nav_context(db, account=None, email: str | None = None, role: str = "teacher", is_admin: bool = False,
                is_reader: bool = False, today: date | None = None, tz=None,
                project_id: int | None = None, sid: int | None = None,
                qid: int | None = None) -> dict:
    """Return the complete nav model used by both phase-2 layouts.

    ``fill_count`` is None when zero so templates render plain “Remplir”. ``zone_split`` is true only when
    a respondent also has management/read access.
    """
    email = norm(email or getattr(account, "email", ""))
    project_id = project_id_for(db, project_id=project_id, sid=sid, qid=qid)
    has_place = bool(email and db.scalar(select(StageRespondent.stage_id)
                                         .where(StageRespondent.email == email).limit(1)))
    from . import access
    respondent_projects = set(db.scalars(select(Campaign.id).join(Campaign.stages).join(StageRespondent).where(
        StageRespondent.email == email)).all()) if email else set()
    legacy_context = any(not access.project_has_members(db, pid) for pid in respondent_projects)
    if is_admin and not legacy_context:
        legacy_context = any(not access.project_has_members(db, pid)
                             for pid in db.scalars(select(Campaign.id)).all())
    member_rows = access.memberships(db, email)
    has_respondent_role = any(m.role in RESPONDENT_ROLES for m in member_rows)
    show_fill = has_place and (has_respondent_role or legacy_context and
                               (role in RESPONDENT_ROLES or (is_admin and role == PARENT)))
    count = 0
    if show_fill and today is not None and tz is not None:
        overview = fill_overview(db, email, role, today, tz)
        count = (sum(group["open_count"] for group in overview["groups"]
                     if group["project"].id == project_id)
                 if project_id is not None else overview["open_count"])
    current = access.membership(db, project_id, email) if project_id is not None else None
    project_admin = access.is_owner(db, email) or bool(current and current.is_admin)
    project_reader = access.is_owner(db, email) or bool(current and
        (current.is_admin or current.read_access or current.role == "reader"))
    from .charts7 import has_chart_access
    chart_viewer = bool(project_id is not None and has_chart_access(db, project_id, email))
    if project_id is not None:
        if project_admin:
            tabs = (("overview", "nav.overview", f"/admin/campaigns/{project_id}"),
                    ("summary", "nav.summary", f"/admin?project={project_id}"),
                    ("members", "nav.members", f"/admin/campaigns/{project_id}/members"),
                    ("absences", "nav.absences", f"/admin/campaigns/{project_id}/absences"),
                    ("settings", "nav.settings", f"/admin/campaigns/{project_id}/settings"))
        elif project_reader:
            tabs = tuple((key, label, f"{url}?project={project_id}") for key, label, url in READER_TABS
                         if key != "charts" or chart_viewer)
        elif chart_viewer:
            # Chart access supplements a teacher's own project history; it
            # must not replace “Mes entrées”.
            tabs = (("entries", "nav.my_entries", f"/entries?project={project_id}"),
                    ("charts", "r7e.nav.dynamics", f"/reader/charts?project={project_id}"))
        else:
            tabs = ()
    else:
        tabs = (("projects", "nav.my_projects", "/projects"),)
        if has_respondent_role:
            tabs += (("entries", "nav.my_entries", "/entries"),)
        elif access.readable_project_ids(db, email):
            tabs = READER_TABS
        if (not member_rows or legacy_context) and (has_place or is_admin or is_reader):
            if is_admin:
                tabs = ADMIN_TABS
            elif is_reader:
                tabs = READER_TABS
            elif role == "teacher":
                tabs = (("entries", "nav.my_entries", "/entries"),)
            else:
                tabs = ()
        elif not member_rows:
            tabs = (("projects", "nav.my_projects", "/projects"),)
        if access.is_owner(db, email) and not legacy_context:
            tabs = (("projects", "nav.projects", "/admin/campaigns"),
                    ("students", "nav.students", "/admin/students"),
                    ("users", "nav.users", "/admin/users"),
                    ("settings", "nav.global_settings", "/admin/settings"))
    projects = []
    owner = access.is_owner(db, email)
    for pid in sorted(access.visible_project_ids(db, email)):
        project = db.get(Campaign, pid)
        if project is None:
            continue
        member = access.membership(db, pid, email)
        student = db.get(Student, project.student_id) if project.student_id else None
        projects.append({"id": pid, "project": project, "student": student,
                         "student_label": student.label if student else "",
                         "role": "owner" if owner else member.role if member else "owner",
                         "owner": owner,
                         "is_admin": owner or bool(member and member.is_admin),
                         "url": f"/admin/campaigns/{pid}" if access.can_manage_project(db, pid, email)
                                else f"/fill?project={pid}"})
    return {"show_fill": show_fill, "fill_count": count or None,
            # The “Gestion :” separator belongs only to a selected project.
            # Participant pages (/projects, /fill, /admin/students) have a
            # flat tab row in the approved catalog.
            "nav_separator": bool(project_id is not None and show_fill and
                                  (tabs or role == "teacher")),
            "zone_split": bool(project_id is not None and show_fill and project_admin),
            "management_tabs": [{"id": key, "label_key": label, "url": url} for key, label, url in tabs],
            "is_admin": bool(project_admin if project_id is not None else is_admin),
            "is_reader": bool(project_reader if project_id is not None else is_reader),
            "chart_viewer": chart_viewer,
            "owner": owner, "project_id": project_id,
            "projects": projects, "no_projects": not projects}
