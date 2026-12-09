"""Shared round-7 navigation context for respondent and management layouts."""
from __future__ import annotations

from datetime import date

from sqlalchemy import select

from .db import Campaign, Question, Stage, StageRespondent, Student
from .fill import fill_overview
from .roles import PARENT, RESPONDENT_ROLES, norm

ADMIN_TABS = (
    ("projects", "nav.projects", "/admin/projects"),
    ("summary", "nav.summary", "/admin"),
    ("users", "nav.users", "/admin/teachers"),
    ("absences", "nav.absences", "/admin/absences"),
    ("settings", "nav.settings", "/admin/settings"),
)
READER_TABS = (
    ("submissions", "r9c.nav.submissions", "/reader/entries"),
    ("completion", "r9c.nav.completion", "/reader/calendar"),
    ("trends", "r9c.nav.trends", "/reader/charts"),
)


def active_tab(path: str, tab_id: str, project_id: int | None = None) -> bool:
    """One active-tab map for every legacy URL retained by Round 9."""
    path = (path or "/").rstrip("/") or "/"
    base = f"/admin/projects/{project_id}" if project_id is not None else ""
    if tab_id == "project":
        return bool(base and (path == base or path in {
            f"{base}/edit", f"{base}/copy", f"{base}/cancel", f"{base}/settings", f"{base}/delete"}))
    if tab_id == "questionnaire":
        return bool((base and (path in {f"{base}/stages/new", f"{base}/stages", f"{base}/questionnaires",
                                        f"{base}/questionnaires/new"} or
                               path.startswith(f"{base}/questionnaire-structure") or
                               path.startswith(f"{base}/questionnaires/structure"))) or
                    path.startswith("/admin/stages/") or path.startswith("/admin/questions/"))
    if tab_id == "members":
        return bool(base and (path == f"{base}/members" or path.startswith(f"{base}/members/")))
    if tab_id == "project_absences":
        return bool(base and (path == f"{base}/absences" or path.startswith(f"{base}/absences/")))
    if tab_id == "submissions":
        return path in ("/admin", "/reader", "/reader/entries") or path.startswith("/reader/entries/")
    if tab_id == "completion":
        return bool((base and path == f"{base}/fill") or path == "/reader/calendar" or
                    path.startswith("/reader/calendar/"))
    if tab_id == "trends":
        return bool((base and path == f"{base}/charts") or path == "/reader/charts" or
                    path.startswith("/reader/charts/"))
    if tab_id == "today":
        return path in ("/fill", "/student", "/parent", "/entries/new") or path.startswith("/fill/")
    if tab_id == "my_submissions":
        return path == "/entries" or (path.startswith("/entries/") and path != "/entries/new")
    if tab_id == "absences":
        return path == "/absences" or path.startswith("/absences/")
    # Global/compatibility tabs outside a selected project.
    if tab_id == "projects":
        return path == "/projects" or path == "/admin/projects"
    if tab_id == "students":
        return path.startswith("/admin/students")
    if tab_id == "users":
        return path.startswith("/admin/users") or path.startswith("/admin/teachers")
    if tab_id == "settings":
        return path.startswith("/admin/settings") or path.startswith("/admin/owner/")
    if tab_id == "activity":
        return path == "/admin/activity" or path.startswith("/admin/activity/")
    return False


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
    legacy_context = (project_id is None and
                      any(not access.project_has_members(db, pid) for pid in respondent_projects))
    if project_id is None and is_admin and not legacy_context:
        legacy_context = any(not access.project_has_members(db, pid)
                             for pid in db.scalars(select(Campaign.id)).all())
    member_rows = access.memberships(db, email)
    has_respondent_role = any(m.role in RESPONDENT_ROLES for m in member_rows)
    # ``answer_role`` remains authoritative for pre-membership and "also parent"
    # accounts.  A StageRespondent assignment is the existing show/hide gate.
    show_fill = has_place and (has_respondent_role or role in RESPONDENT_ROLES or
                               (is_admin and role == PARENT))
    count = 0
    if show_fill and today is not None and tz is not None:
        overview = fill_overview(db, email, role, today, tz)
        count = (sum(group["open_count"] for group in overview["groups"]
                     if group["project"].id == project_id)
                 if project_id is not None else overview["open_count"])
    current = access.membership(db, project_id, email) if project_id is not None else None
    owner = access.is_owner(db, email)
    legacy_project = bool(project_id is not None and not owner and current is None and
                          (is_admin or is_reader or role in RESPONDENT_ROLES) and
                          not access.project_has_members(db, project_id))
    project_admin = (owner or bool(current and current.is_admin) or
                     bool(is_admin and legacy_project))
    project_reader = (owner or bool(current and
        (current.is_admin or current.read_access or current.role == "reader")) or
        bool(is_reader and legacy_project))
    from .charts7 import has_chart_access
    chart_viewer = bool(project_id is not None and has_chart_access(db, project_id, email))

    def respondent_tabs(respondent_role: str, selected: int | None = None):
        suffix = f"?project={selected}" if selected is not None else ""
        result = (("today", "r9c.nav.today", f"/fill{suffix}"),
                  ("my_submissions", "r9c.nav.my_submissions", f"/entries{suffix}"))
        if respondent_role == PARENT:
            result += (("absences", "r9c.nav.absences", f"/absences{suffix}"),)
        return result

    def granted_tabs(capabilities, selected: int | None = None):
        suffix = f"?project={selected}" if selected is not None else ""
        return tuple((key, label, f"{url}{suffix}") for key, label, url in READER_TABS
                     if capabilities.get(key, False))

    if project_id is not None:
        if project_admin:
            base = f"/admin/projects/{project_id}"
            tabs = (("project", "r9c.nav.project", base),
                    ("questionnaire", "r9c.nav.questionnaires", f"{base}/questionnaires"),
                    ("members", "r9c.nav.members", f"{base}/members"),
                    ("project_absences", "r9c.nav.absences", f"{base}/absences"),
                    ("submissions", "r9c.nav.submissions", f"/admin?project={project_id}"),
                    ("completion", "r9c.nav.completion", f"{base}/fill"),
                    ("trends", "r9c.nav.trends", f"{base}/charts"))
            if show_fill:
                tabs = (("today", "r9c.nav.today", f"/fill?project={project_id}"),) + tabs
        elif legacy_project and role in RESPONDENT_ROLES and show_fill:
            tabs = respondent_tabs(role, project_id)
            if is_reader:
                tabs += tuple((key, label, f"{url}?project={project_id}")
                              for key, label, url in READER_TABS)
        elif current and current.role in RESPONDENT_ROLES:
            from .core9 import member_capabilities
            capabilities = member_capabilities(project_id, email, db)
            tabs = respondent_tabs(current.role, project_id) + granted_tabs(capabilities, project_id)
        elif project_reader:
            if legacy_project:
                tabs = tuple((key, label, f"{url}?project={project_id}")
                             for key, label, url in READER_TABS)
            else:
                from .core9 import member_capabilities
                tabs = granted_tabs(member_capabilities(project_id, email, db), project_id)
        else:
            tabs = ()
    else:
        tabs = (("projects", "r9c.nav.projects", "/projects"),)
        if has_respondent_role:
            respondent_role = next((m.role for m in member_rows if m.role in RESPONDENT_ROLES), role)
            tabs = respondent_tabs(respondent_role)
            from .core9 import member_capabilities
            combined = {key: False for key in ("submissions", "completion", "trends")}
            for member in member_rows:
                capabilities = member_capabilities(member.project_id, email, db)
                for key in combined:
                    combined[key] = combined[key] or capabilities[key]
            tabs += granted_tabs(combined)
        elif access.readable_project_ids(db, email):
            tabs = READER_TABS
        if (not member_rows or legacy_context) and (has_place or is_admin or is_reader):
            if is_admin:
                # Users (every account) and global settings belong to the owner and the owner-added global
                # administrators; a project admin manages people on the project's Members page instead.
                from . import admins
                global_admin = owner or admins.is_legacy_global_admin(db, email)
                tabs = tuple(tab for tab in ADMIN_TABS
                             if global_admin or tab[0] not in ("users", "settings"))
                if not owner:
                    tabs = tuple(tab for tab in tabs if tab[0] != "settings")
            elif role in RESPONDENT_ROLES:
                tabs = respondent_tabs(role)
                if is_reader:
                    tabs += READER_TABS
            elif is_reader:
                tabs = READER_TABS
            else:
                tabs = ()
        elif not member_rows:
            tabs = (("projects", "r9c.nav.projects", "/projects"),)
        if owner and not legacy_context:
            tabs = (("projects", "r9c.nav.projects", "/admin/projects"),
                    ("students", "nav.students", "/admin/students"),
                    ("users", "nav.users", "/admin/users"),
                    ("settings", "nav.global_settings", "/admin/settings"),
                    # Round 16: the owner's Activity log is the last global tab. A project admin gets the same
                    # tab in _nav7.html (after Students, the rule that already gives them Students).
                    ("activity", "r9r17j.nav.activity", "/admin/activity"))
        if show_fill and (is_admin or owner):
            tabs = (("today", "r9c.nav.today", "/fill"),) + tabs
    projects = []
    for pid in sorted(access.visible_project_ids(db, email)):
        project = db.get(Campaign, pid)
        if project is None:
            continue
        # Round 10: archived projects leave the switcher (the open archived project stays, for orientation).
        if project.archived_at is not None and pid != project_id:
            continue
        member = access.membership(db, pid, email)
        student = db.get(Student, project.student_id) if project.student_id else None
        projects.append({"id": pid, "project": project, "student": student,
                         "student_label": student.label if student else "",
                         "role": "owner" if owner else member.role if member else "owner",
                         "owner": owner,
                         "is_admin": owner or bool(member and member.is_admin),
                         "url": f"/admin/projects/{pid}" if access.can_manage_project(db, pid, email)
                                else f"/fill?project={pid}"})
    archived = None
    current_project = db.get(Campaign, project_id) if project_id is not None else None
    if current_project is not None and current_project.archived_at is not None:
        when = current_project.archived_at
        if tz is not None:
            from datetime import timezone as _tz
            when = when.replace(tzinfo=_tz.utc).astimezone(tz)
        archived = {"day": when.date(), "can_restore": bool(project_admin), "project_id": project_id}
    return {"show_fill": show_fill, "fill_count": count or None, "archived": archived,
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
