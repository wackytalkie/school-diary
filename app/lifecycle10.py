"""Round 10 — project lifecycle: questionnaire status words, delete a draft project, archive / restore.

Rules (docs: r10/briefs/admin-notes.md 04–09, DECISIONS.md):
- Delete: only a draft project without any submission; removes everything that belongs to the project in one
  transaction; pending invitations of people who have no other project stop working. Accounts, the student
  card and absences stay.
- Archive: only finished or cancelled projects; the status is kept, ``archived_at``/``archived_by`` are set.
  Archived projects are read-only (see :func:`archived_project_id_for_request` used by the write guard) and
  leave the project lists, the switcher and the respondents' home; admins and readers can still read them.
- Restore: clears the flag; the project returns to Active with its status unchanged.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from . import access, campaigns
from .db import (Setting, Campaign, CampaignReader, Entry, FillDraft, NoLesson, NotifyLog, ProjectChartAccess,
                 ProjectDomainRule, ProjectMember, ProjectNotifyRecipient, ProjectTeacherSubject, Question,
                 QuestionCategory, QuestionGroup, SavedChartView, ScheduleVersion, SentMail, Stage,
                 StageCategory, StageGroup, StageRespondent, utcnow)

DRAFT, SCHEDULED, IN_PROGRESS, FINISHED = "draft", "scheduled", "running", "finished"
# Status order of the questionnaire list and the hub summary: drafts first.
STATUS_ORDER = (DRAFT, IN_PROGRESS, SCHEDULED, FINISHED)


# --------------------------------------------------------------------------- questionnaire status

def questionnaire_status(db: Session, stage: Stage, today: date, *, live_ids: set[int] | None = None) -> str:
    """One status word per questionnaire, the same words as the project chips (r9a.status.*):
    draft (still being written) · scheduled (published, starts later) · running = "In progress" · finished
    (end passed, or the project finished / was cancelled)."""
    live = live_ids if live_ids is not None else campaigns.live_stage_ids(db, [stage])
    if stage.id not in live:
        return DRAFT
    project = stage.campaign
    if project.status in (campaigns.FINISHED, campaigns.CANCELLED):
        return FINISHED
    start = stage.start_date or project.start_date
    end = stage.end_date
    if end is not None and end < today:
        return FINISHED
    if project.status == campaigns.DRAFT or start is None or start > today:
        return SCHEDULED
    return IN_PROGRESS


def questionnaire_counts(db: Session, project: Campaign, today: date) -> dict[str, int]:
    stages = [stage for stage in project.stages if stage.archived_at is None]
    live = campaigns.live_stage_ids(db, stages)
    counts = {key: 0 for key in STATUS_ORDER}
    for stage in stages:
        counts[questionnaire_status(db, stage, today, live_ids=live)] += 1
    return counts


# --------------------------------------------------------------------------- delete

STAGE_MARKER_PREFIX = "r9q.stage."          # routes_q9: how a questionnaire was started (guided / manual)
REUSE_BATCH_PREFIX = "reuse10.batch."       # reuse10: copy batches (JSON with "stage": <id>) for Undo


def delete_stage_settings(db: Session, stage_ids) -> None:
    """Per-questionnaire Setting rows die with their questionnaire: SQLite reuses stage ids, and a new stage
    must not inherit (or collide with) a deleted one's marker / Undo batches."""
    import json
    ids = {int(sid) for sid in stage_ids}
    if not ids:
        return
    db.execute(delete(Setting).where(Setting.key.in_([f"{STAGE_MARKER_PREFIX}{sid}" for sid in ids])))
    for row in db.scalars(select(Setting).where(Setting.key.like(f"{REUSE_BATCH_PREFIX}%"))).all():
        try:
            stage = json.loads(row.value or "{}").get("stage")
        except (ValueError, AttributeError):
            continue
        if stage in ids:
            db.delete(row)
    db.flush()


def submission_count(db: Session, project_id: int) -> int:
    return db.scalar(select(func.count()).select_from(Entry).join(Stage, Entry.stage_id == Stage.id)
                     .where(Stage.campaign_id == project_id)) or 0


def can_delete(db: Session, project: Campaign) -> bool:
    return project.status == campaigns.DRAFT and project.archived_at is None and \
        submission_count(db, project.id) == 0


def pending_invitations(db: Session, project: Campaign, auth_service) -> list[dict]:
    """Members of the project whose invitation is still pending (no account in use yet)."""
    from baltcore_auth import Account
    out = []
    for member in access.memberships_for_project(db, project.id):
        account = db.scalar(select(Account).where(Account.email == member.email))
        if account is None:
            continue
        state = auth_service.status(account).status
        if str(getattr(state, "value", state)) in ("invited", "invite_expired"):
            out.append({"email": member.email, "name": account.name or member.email, "account": account})
    return out


def delete_summary(db: Session, project: Campaign, auth_service) -> dict:
    stages = list(project.stages)
    question_counts = {st.id: db.scalar(select(func.count()).select_from(Question).where(
        Question.stage_id == st.id)) or 0 for st in stages}
    pending = pending_invitations(db, project, auth_service)
    pending_emails = {p["email"] for p in pending}
    members = [m for m in access.memberships_for_project(db, project.id) if m.email not in pending_emails]
    return {"stages": stages, "question_counts": question_counts, "pending": pending, "members": members}


def _stop_invitations(db: Session, project_id: int, auth_service) -> None:
    """Pending invitation links of people who have no other project stop working (no email)."""
    from baltcore_auth.models import Token
    project = db.get(Campaign, project_id)
    for item in pending_invitations(db, project, auth_service):
        others = db.scalar(select(func.count()).select_from(ProjectMember).where(
            ProjectMember.email == item["email"], ProjectMember.project_id != project_id)) or 0
        if others or access.is_owner(db, item["email"]):
            continue
        db.execute(update(Token).where(Token.account_id == item["account"].id, Token.purpose == "invite",
                                       Token.used_at.is_(None)).values(used_at=utcnow()))


def delete_draft_project(db: Session, project: Campaign, auth_service) -> None:
    """Remove the draft project and everything that belongs to it. Caller re-checked :func:`can_delete`;
    the caller commits (one transaction)."""
    pid = project.id
    _stop_invitations(db, pid, auth_service)
    stage_ids = [st.id for st in project.stages]
    delete_stage_settings(db, stage_ids)
    if stage_ids:
        question_ids = list(db.scalars(select(Question.id).where(Question.stage_id.in_(stage_ids))).all())
        if question_ids:
            from . import links
            for question in db.scalars(select(Question).where(Question.id.in_(question_ids))).all():
                links.unlink(db, question)
            db.flush()
        for model in (FillDraft, StageRespondent, StageCategory, StageGroup, ScheduleVersion, NoLesson):
            db.execute(delete(model).where(model.stage_id.in_(stage_ids)))
        db.execute(delete(Question).where(Question.stage_id.in_(stage_ids)))
        db.execute(delete(SentMail).where(SentMail.stage_id.in_(stage_ids)))
    category_ids = list(db.scalars(select(QuestionCategory.id).where(QuestionCategory.project_id == pid)).all())
    if category_ids:
        db.execute(delete(QuestionGroup).where(QuestionGroup.category_id.in_(category_ids)))
        db.execute(delete(QuestionCategory).where(QuestionCategory.id.in_(category_ids)))
    for model, column in ((ProjectMember, ProjectMember.project_id),
                          (ProjectTeacherSubject, ProjectTeacherSubject.project_id),
                          (ProjectDomainRule, ProjectDomainRule.project_id),
                          (ProjectNotifyRecipient, ProjectNotifyRecipient.project_id),
                          (ProjectChartAccess, ProjectChartAccess.project_id),
                          (SavedChartView, SavedChartView.project_id),
                          (CampaignReader, CampaignReader.campaign_id),
                          (NotifyLog, NotifyLog.project_id)):
        db.execute(delete(model).where(column == pid))
    db.execute(delete(SentMail).where(SentMail.campaign_id == pid))
    db.execute(delete(Stage).where(Stage.campaign_id == pid))
    db.expunge(project)
    db.execute(delete(Campaign).where(Campaign.id == pid))
    db.flush()


# --------------------------------------------------------------------------- archive / restore

def can_archive(project: Campaign) -> bool:
    return project.archived_at is None and project.status in (campaigns.FINISHED, campaigns.CANCELLED)


def archive(db: Session, project: Campaign, by_email: str, now: datetime | None = None) -> None:
    if not can_archive(project):
        raise ValueError("not_archivable")
    project.archived_at = now or utcnow()
    project.archived_by = access.norm(by_email)
    db.flush()


def restore(db: Session, project: Campaign) -> None:
    project.archived_at = None
    project.archived_by = None
    db.flush()


def project_id_for_request(db: Session, path_params: dict, query_params, path: str = "") -> int | None:
    """The project a request is about. Route-aware: ``sid`` is a stage id only on questionnaire routes
    (/admin/stages/…, /fill/…) — elsewhere (e.g. /admin/settings/holidays/{sid}) it is something else;
    ``qid`` is a question id on /admin/questions/…; ``entry_id`` maps entry → questionnaire → project;
    ``cid`` / ``project_id`` or ``?project=`` / ``?campaign=`` name the project directly."""
    def as_int(raw):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        return value if 0 < value < 2 ** 62 else None

    for key in ("cid", "project_id"):
        pid = as_int(path_params.get(key))
        if pid is not None:
            return pid
    sid = as_int(path_params.get("sid"))
    if sid is not None and (path.startswith("/admin/stages/") or path.startswith("/fill/")):
        return db.scalar(select(Stage.campaign_id).where(Stage.id == sid))
    qid = as_int(path_params.get("qid"))
    if qid is not None and path.startswith("/admin/questions/"):
        return db.scalar(select(Stage.campaign_id).join(Question, Question.stage_id == Stage.id)
                         .where(Question.id == qid))
    entry_id = as_int(path_params.get("entry_id"))
    if entry_id is not None and path.startswith("/entries/"):
        return db.scalar(select(Stage.campaign_id).join(Entry, Entry.stage_id == Stage.id)
                         .where(Entry.id == entry_id))
    for key in ("project", "campaign"):
        pid = as_int(query_params.get(key))
        if pid is not None:
            return pid
    return None
