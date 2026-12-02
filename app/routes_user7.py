"""Round-7b multi-project participant pages and account helpers."""
from __future__ import annotations

from datetime import date
from typing import Any

from baltcore_auth import Account
from fastapi import Depends, FastAPI, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import access, campaigns as C, fill as F, projects
from .db import Campaign
from .i18n import request_lang
from .roles import TEACHER
from .webctx import RouteContext


def _dmy(value: date | None) -> str:
    return value.strftime("%d.%m.%Y") if value else ""


def register(app: FastAPI, ctx: RouteContext) -> None:
    """Register routes not present in the pre-multi-project user module."""

    def render(request: Request, name: str, context: dict | None = None, status: int = 200):
        return ctx.render(request, name, context or {}, status)

    def project_name(project, lang: str) -> str:
        return C.campaign_name(project, lang)

    @app.get("/projects")
    def my_projects(request: Request, user=Depends(ctx.require_user), db: Session = Depends(ctx.get_db)):
        lang = request_lang(request)
        t = ctx.t_for(request)
        cards = projects.project_cards(db, user.email, ctx.today())
        overview = F.fill_overview(db, user.email, user.answer_role, ctx.today(), ctx.settings.tz)
        counts = {g["project"].id: g["open_count"] for g in overview["groups"]}
        for card in cards:
            project = card["project"]
            role = card.get("role")
            card.update({
                "name": project_name(project, lang),
                "role_label": t(f"r7b.role.{role}") if role and role != "owner" and not card.get("owner") else "",
                "owner_label": t("r7b.role.owner") if card.get("owner") else "",
                "status_label": t(f"r7b.status.{project.status}"),
                "start_text": _dmy(project.start_date),
                "end_text": _dmy(C.campaign_end(project)),
                "open_count": counts.get(project.id, 0),
            })
            if card["action"] == "manage":
                card["url"] = f"/admin/campaigns/{project.id}"
            elif card["action"] == "read":
                card["url"] = f"/reader/entries?project={project.id}"
            else:
                card["url"] = f"/fill?project={project.id}"
        can_create = projects.can_create_project(db, user.email)
        return render(request, "user5/projects.html", {
            "cards": cards, "can_create": can_create, "open_count": overview["open_count"],
            "open_projects": sum(bool(n) for n in counts.values()), "nav_active": "projects",
        })

    def account_projects(user, lang: str) -> list[dict[str, Any]]:
        if user is None:
            return []
        with app.state.sessionmaker() as db:
            out = []
            for member in access.memberships(db, user.email):
                if member.role != TEACHER:
                    continue
                project = db.get(Campaign, member.project_id)
                if project is None:
                    continue
                subjects = access.teacher_subjects(db, project.id, user.email)
                out.append({
                    "name": project_name(project, lang),
                    "subjects": [((item.labels or {}).get(lang) or (item.labels or {}).get("fr") or "")
                                 for item in subjects],
                })
            return out

    def owner_password_missing(user) -> bool:
        if user is None:
            return False
        with app.state.sessionmaker() as db:
            if not access.is_owner(db, user.email):
                return False
            account = db.scalar(select(Account).where(Account.email == user.email))
            return bool(account is not None and not app.state.auth.has_password(db, account))

    app.state.templates.env.globals["r7b_account_projects"] = account_projects
    app.state.templates.env.globals["r7b_owner_password_missing"] = owner_password_missing

    @app.post("/account/backup-password")
    def set_backup_password(request: Request, user=Depends(ctx.require_user),
                            form: dict = Depends(ctx.csrf_form), db: Session = Depends(ctx.get_db)):
        if not access.is_owner(db, user.email):
            raise ctx.Denied("forbidden")
        account = db.scalar(select(Account).where(Account.email == user.email))
        if account is None or app.state.auth.has_password(db, account):
            return ctx.redirect("/auth/account")
        password = (form.get("password") or [""])[0]
        confirm = (form.get("confirm") or [""])[0]
        errors, confirm_error = app.state.auth.password_errors(password, confirm, account.email)
        if errors or confirm_error:
            return ctx.redirect("/auth/account?backup=invalid")
        app.state.auth.set_password(db, account, password)
        db.commit()
        return ctx.redirect("/auth/account?backup=saved")
