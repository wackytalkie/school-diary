"""SQLAlchemy models and session factory."""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (JSON, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer,
                        PrimaryKeyConstraint, String, Text, UniqueConstraint, create_engine, event, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker, validates


def utcnow() -> datetime:
    """Current time as a naive UTC datetime (the storage convention of this app)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    first_seen: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # Legacy columns (before round 4). Kept only so existing databases (NOT NULL, no server default) keep
    # accepting inserts; never read or written by the app: blocking and sessions live in the baltcore-auth
    # account (auth_accounts). ``blocked`` is read once by the startup migration (auth.migrate_users).
    blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    session_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    entries: Mapped[list["Entry"]] = relationship(back_populates="user")


class Entry(Base):
    __tablename__ = "entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False, index=True)
    # Naive UTC datetimes.
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    answers: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Round 5 (R5.2). Columns added by the startup migration on existing databases (all nullable / defaulted).
    stage_id: Mapped[int | None] = mapped_column(ForeignKey("stages.id"), nullable=True, index=True)
    # Ordinary keys plus custom ``YYYY-MM-DD#subject_id``; unique per (stage, user) except free (partial index).
    period_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Observation day (Vilnius date): the "Date d'observation" answer, else the local day of created_at.
    observed_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    anonymous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Subject snapshot for the anonymous label (list item id; labels follow renames — assumption 26).
    subject_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Role of the author when the entry was written (teacher | student): a later role change never relabels
    # past entries (review N1). Backfilled from the current role by the startup migration.
    author_role: Mapped[str | None] = mapped_column(String(16), nullable=True)

    user: Mapped[User] = relationship(back_populates="entries")
    stage: Mapped["Stage | None"] = relationship()


class Question(Base):
    """Questionnaire item. Key/type are immutable except for an unanswered choice/checks toggle."""
    __tablename__ = "questions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, index=True)
    hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # {"fr": str, "lt": str, "en": str}; lt/en may be "" (fall back to fr).
    labels: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Optional helper copy shown directly below the question to respondents.
    prompt_hint: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_label: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    max_label: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Optional wording for individual Scale / Matrix points. Keys are the
    # string form of the integer value; each value is a FR/LT/EN label map.
    scale_labels: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    max_length: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # [{"id": str, "label": {"fr","lt","en"}, "hidden": bool}] in display order.
    options: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # Round 5: questions belong to a stage; questions sharing indicator_id form one chart series.
    stage_id: Mapped[int | None] = mapped_column(ForeignKey("stages.id"), nullable=True, index=True)
    indicator_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # "date" questions: how many days back the observation date may be (default 14).
    max_days_back: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Round 6 (R6.2): "Qui répond" — roles answering this question: subset of ["teacher", "parent", "student"].
    roles: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Round 8: current hierarchy placement.  A group placement stores both
    # ids so the invariant is explicit and cheap to validate when rendering.
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("question_categories.id"), nullable=True, index=True)
    group_id: Mapped[int | None] = mapped_column(
        ForeignKey("question_groups.id"), nullable=True, index=True)
    allow_na: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # {"-2": {fr,lt,en}, ..., "2": {fr,lt,en}}; NULL uses translated defaults.
    change_labels: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Round 8 number questions. ``unit_key`` is the stable chart/export
    # identity; labels are presentation only and may be corrected without
    # reinterpreting historical values. Number bounds reuse ``min``/``max``.
    unit_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    unit_labels: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    decimals: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Round 9: explicit cross-role identity.  NULL retains the historical
    # code/key based linking rules.
    link_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Round 9b: a per-question override. NULL inherits the group/category
    # direction; ``none`` deliberately disables positive/negative semantics.
    chart_direction: Mapped[str | None] = mapped_column(
        String(8), CheckConstraint(
            "chart_direction IS NULL OR chart_direction IN ('higher','lower','none')",
            name="ck_question_chart_direction"), nullable=True)
    # {"yes": {"fr","lt","en"}, "no": {"fr","lt","en"}}.
    # NULL keeps the localized product Yes/No labels.
    yes_no_labels: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Round 10 types: stable matrix axes.  Labels and optional row codes are
    # presentation; ``id`` is the immutable answer-storage identity.
    matrix_rows: Mapped[list | None] = mapped_column(JSON, nullable=True)
    matrix_columns: Mapped[list | None] = mapped_column(JSON, nullable=True)

    stage: Mapped["Stage | None"] = relationship()

    @validates("chart_direction")
    def _valid_chart_direction(self, _key: str, value: str | None) -> str | None:
        if value not in (None, "higher", "lower", "none"):
            raise ValueError("invalid_chart_direction")
        return value


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")


class NotifyRecipient(Base):
    __tablename__ = "notify_recipients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    lang: Mapped[str] = mapped_column(String(2), nullable=False, default="fr")
    # Round 7b: legacy rows are copied to one row per existing project in
    # ``project_notify_recipients``.  This table remains migration-only.


class NotifyLog(Base):
    __tablename__ = "notify_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)  # naive UTC
    recipient: Mapped[str] = mapped_column(String(320), nullable=False)
    entry_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Round 5: kind of mail (None = new-entry notification / test mail; else scheduler kind, e.g. "invite").
    kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Project whose mail/send attempt produced this row. NULL is a legacy or
    # global/auth mail. Added by the idempotent round-7b migration.
    project_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id"), nullable=True, index=True)


class AuditEvent(Base):
    """Append-only activity record (naive UTC, as elsewhere in the app)."""
    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint("actor_kind IN ('user','system')", name="ck_audit_actor_kind"),
        CheckConstraint("result IN ('ok','denied','error')", name="ck_audit_result"),
        Index("ix_audit_occurred_id", "occurred_at", "id"),
        Index("ix_audit_project_occurred", "project_id", "occurred_at"),
        Index("ix_audit_action_occurred", "action", "occurred_at"),
        Index("ix_audit_actor_occurred", "actor_email", "occurred_at"),
        Index("ix_audit_result_occurred", "result", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    actor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    actor_kind: Mapped[str] = mapped_column(String(8), nullable=False, default="user")
    action: Mapped[str] = mapped_column(String(96), nullable=False)
    object_type: Mapped[str | None] = mapped_column(String(48), nullable=True)
    object_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    object_label: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Deliberately not a foreign key: an audit snapshot must survive deletion of a draft project.
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result: Mapped[str] = mapped_column(String(8), nullable=False, default="ok")
    ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    changes: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True)


# --------------------------------------------------------------------------- round 5 (R5.2)

class Campaign(Base):
    """Pipeline of stages. Status: draft | scheduled | running | finished | cancelled (see app/campaigns.py)."""
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)          # {fr, lt, en}
    # Round 9 drafts may be created before their calendar is known.
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)             # Vilnius date
    # An explicit inclusive Project end. NULL preserves the historical
    # questionnaire-schedule-derived end date.
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    final_thanks: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)  # {fr, lt, en}
    # The campaign created from the pre-round-5 diary ("Journal de suivi", one free open-ended stage).
    is_legacy: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # Round 6 (R6.5, R6.6): public holidays "lt" | "fr"; school-holiday series (None = none); cancellation.
    public_holidays: Mapped[str] = mapped_column(String(2), nullable=False, default="lt")
    holiday_series_id: Mapped[int | None] = mapped_column(ForeignKey("holiday_series.id"), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)       # naive UTC
    cancel_message: Mapped[dict | None] = mapped_column(JSON, nullable=True)             # {fr, lt, en}
    # Round 7b: a project observes exactly one student card. Nullable only for
    # startup compatibility; migrate7b backfills every production row.
    student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"), nullable=True, index=True)
    # Round 10: archived = finished/cancelled project moved out of the lists (read-only, restorable).
    # The status stays as it was; NULL = not archived.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)        # naive UTC
    archived_by: Mapped[str | None] = mapped_column(String(320), nullable=True)

    stages: Mapped[list["Stage"]] = relationship(back_populates="campaign", order_by="Stage.position",
                                                 cascade="all, delete-orphan")


class Stage(Base):
    __tablename__ = "stages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    name: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Round 7: explicit inclusive start. Existing rows are materialised by migrate7 before ORM use.
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Inclusive end (Vilnius date). None = open-ended (only the migrated free stage).
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    periodicity: Mapped[str] = mapped_column(String(8), nullable=False, default="weekly")  # + custom (round 7)
    school_days_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    reminders_on: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Local wall-clock HH:MM. NULL keeps the global reminder time.
    reminder_time: Mapped[str | None] = mapped_column(
        String(5), CheckConstraint(
            "reminder_time IS NULL OR (length(reminder_time) = 5 "
            "AND reminder_time GLOB '[0-2][0-9]:[0-5][0-9]' "
            "AND CAST(substr(reminder_time, 1, 2) AS INTEGER) BETWEEN 0 AND 23 "
            ")",
            name="ck_stage_reminder_time"), nullable=True)
    instruction: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    thanks: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    late_days: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    max_reminders: Mapped[int] = mapped_column(Integer, nullable=False, default=2)
    # Round 12 weekly questionnaire settings.  ``due_weekday`` is meaningful
    # only for weekly stages (Monday=0); keeping it nullable lets draft forms
    # distinguish an unset value.  The other two defaults are the product
    # defaults for newly-created questionnaires.
    due_weekday: Mapped[int | None] = mapped_column(Integer, nullable=True, default=4)
    period_mode: Mapped[str] = mapped_column(
        String(8), nullable=False, default="choice", server_default=text("'choice'"))
    max_days_back: Mapped[int] = mapped_column(
        Integer, nullable=False, default=14, server_default=text("14"))
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # Display-only switches: selection and question placement remain intact.
    show_categories: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    show_groups: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Guided authoring is resumable. Existing questionnaires are backfilled to
    # ready by migrate9; newly constructed questionnaires begin as drafts.
    # Default matches migrate9 (existing/legacy stages are live); the wizard creates drafts explicitly.
    setup_state: Mapped[str] = mapped_column(String(16), nullable=False, default="ready")
    wizard_step: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Round 11: archived questionnaires stop collecting but keep their questions and answers.
    # The project remains active; NULL means the questionnaire is active.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_by: Mapped[str | None] = mapped_column(String(320), nullable=True)

    campaign: Mapped[Campaign] = relationship(back_populates="stages")
    respondents: Mapped[list["StageRespondent"]] = relationship(cascade="all, delete-orphan")

    @validates("reminder_time")
    def _valid_reminder_time(self, _key: str, value: str | None) -> str | None:
        if value is not None:
            from datetime import time
            try:
                parsed = time.fromisoformat(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid_reminder_time") from exc
            if value != parsed.strftime("%H:%M"):
                raise ValueError("invalid_reminder_time")
        return value


# --------------------------------------------------------------------------- round 8 hierarchy

class QuestionCategory(Base):
    """Project-library category shared by all questionnaires in one project."""
    __tablename__ = "question_categories"
    __table_args__ = (
        CheckConstraint("direction IN ('better','worse')", name="ck_question_category_direction"),
        Index("ux_question_category_code", "project_id", "code", unique=True,
              sqlite_where=text("code IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True)
    code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    labels: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    description: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False, default="better")
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class QuestionGroup(Base):
    """Project-library group; its category is structural and mandatory."""
    __tablename__ = "question_groups"
    __table_args__ = (
        CheckConstraint("direction IN ('better','worse')", name="ck_question_group_direction"),
        Index("ux_question_group_code", "category_id", "code", unique=True,
              sqlite_where=text("code IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    category_id: Mapped[int] = mapped_column(
        ForeignKey("question_categories.id", ondelete="CASCADE"), nullable=False, index=True)
    code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    labels: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    description: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False, default="better")
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class StageCategory(Base):
    """Questionnaire-local selection and order of a shared category."""
    __tablename__ = "stage_categories"
    __table_args__ = (PrimaryKeyConstraint("stage_id", "category_id"),)

    stage_id: Mapped[int] = mapped_column(
        ForeignKey("stages.id", ondelete="CASCADE"), nullable=False)
    category_id: Mapped[int] = mapped_column(
        ForeignKey("question_categories.id", ondelete="CASCADE"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class StageGroup(Base):
    """Questionnaire-local selection and order of a shared group."""
    __tablename__ = "stage_groups"
    __table_args__ = (PrimaryKeyConstraint("stage_id", "group_id"),)

    stage_id: Mapped[int] = mapped_column(
        ForeignKey("stages.id", ondelete="CASCADE"), nullable=False)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("question_groups.id", ondelete="CASCADE"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class StageRespondent(Base):
    """Account (by lower-case e-mail) that must fill a stage."""
    __tablename__ = "stage_respondents"
    __table_args__ = (PrimaryKeyConstraint("stage_id", "email"),)

    stage_id: Mapped[int] = mapped_column(ForeignKey("stages.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class FillDraft(Base):
    """One server-side in-progress fill per account, questionnaire and slot."""
    __tablename__ = "fill_drafts"
    __table_args__ = (PrimaryKeyConstraint("account_email", "stage_id", "slot_key"),)

    account_email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    stage_id: Mapped[int] = mapped_column(
        ForeignKey("stages.id", ondelete="CASCADE"), nullable=False, index=True)
    slot_key: Mapped[str] = mapped_column(String(160), nullable=False)
    answers: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    review_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Role(Base):
    """Diary role of an account (lower-case e-mail): teacher (default when absent) | reader | student."""
    __tablename__ = "roles"

    email: Mapped[str] = mapped_column(String(320), primary_key=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="teacher")
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class CampaignReader(Base):
    __tablename__ = "campaign_readers"
    __table_args__ = (PrimaryKeyConstraint("campaign_id", "email"),)

    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class ListItem(Base):
    """School lists in Paramètres: kind "subject" (Matières) or "moment" (Moments de la journée)."""
    __tablename__ = "list_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    labels: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    hidden: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class AccountPref(Base):
    """Per-account preferences (Mon compte → Préférences)."""
    __tablename__ = "account_prefs"

    email: Mapped[str] = mapped_column(String(320), primary_key=True)
    default_subject_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    anonymous_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class AccountSubject(Base):
    """Subjects assigned to a teacher by an administrator (round 7)."""
    __tablename__ = "account_subjects"
    __table_args__ = (PrimaryKeyConstraint("email", "subject_id"),)

    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    subject_id: Mapped[int] = mapped_column(ForeignKey("list_items.id"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    subject: Mapped[ListItem] = relationship()


# --------------------------------------------------------------------------- round 7b multi-project service

class Student(Base):
    """A student card shared by one or more projects."""
    __tablename__ = "students"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    class_label: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    @property
    def label(self) -> str:
        parts = (self.name or "").strip().split()
        if len(parts) > 1:
            short = f"{parts[0]} {parts[-1][0]}."
        else:
            short = parts[0] if parts else ""
        return " · ".join(p for p in (short, (self.class_label or "").strip()) if p)


class ProjectMember(Base):
    """One role and project-local rights for one account."""
    __tablename__ = "project_members"
    __table_args__ = (
        PrimaryKeyConstraint("project_id", "email"),
        CheckConstraint("role IN ('teacher','parent','student','reader')", name="ck_project_member_role"),
        Index("ux_project_student", "project_id", unique=True, sqlite_where=text("role = 'student'")),
    )

    project_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    read_access: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # NULL inherits the role-wide ProjectChartAccess policy. A boolean is an
    # explicit per-person grant or denial.
    trends_access: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    added_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # Round 11: provenance for memberships created through a universal link.
    joined_link_id: Mapped[int | None] = mapped_column(
        ForeignKey("invitation_links.id", ondelete="SET NULL"), nullable=True, index=True)
    joined_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class InvitationLink(Base):
    """Project-scoped reusable invitation link (Round 11)."""
    __tablename__ = "invitation_links"
    __table_args__ = (
        CheckConstraint("role IN ('teacher','parent','student','reader')", name="ck_invitation_link_role"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    read_access: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    trends_access: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    token: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    created_by: Mapped[str] = mapped_column(String(320), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    valid_until: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    revoked_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class PendingJoin(Base):
    """Unapplied form data, bound to one link and one unverified address."""
    __tablename__ = "pending_joins"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    link_id: Mapped[int] = mapped_column(
        ForeignKey("invitation_links.id", ondelete="CASCADE"), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    subject_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    anonymous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    lang: Mapped[str] = mapped_column(String(8), nullable=False, default="fr")
    # Google proves the address in the callback and applies immediately on the
    # ensuing login. Existing password accounts still require the join-page
    # confirmation after signing in.
    apply_on_login: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Password sign-ups are bound to the exact verification e-mail created by
    # their form submissions.  The JSON list retains every issued token
    # identity across resubmissions.  ``verify_token_id`` is set only after
    # one of those identities is observed as the token consumed by the auth
    # package.  These deliberately are not ORM foreign keys because
    # auth_tokens belongs to baltcore-auth's separate SQLAlchemy metadata.
    verify_token_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    verify_token_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    submitted_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ProjectTeacherSubject(Base):
    """A teacher's ordered subjects inside one project."""
    __tablename__ = "project_teacher_subjects"
    __table_args__ = (PrimaryKeyConstraint("project_id", "email", "subject_id"),)

    project_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    subject_id: Mapped[int] = mapped_column(ForeignKey("list_items.id"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    subject: Mapped[ListItem] = relationship()


class GlobalDomainRule(Base):
    """Owner-wide exact-domain allow-list for one project role."""
    __tablename__ = "global_domain_rules"

    role: Mapped[str] = mapped_column(String(16), primary_key=True)
    domains: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class ProjectDomainRule(Base):
    """Project exact-domain allow-list. It may only narrow the global rule."""
    __tablename__ = "project_domain_rules"
    __table_args__ = (PrimaryKeyConstraint("project_id", "role"),)

    project_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    domains: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class ProjectNotifyRecipient(Base):
    __tablename__ = "project_notify_recipients"
    __table_args__ = (UniqueConstraint("project_id", "email", name="ux_project_notify_recipient"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False,
                                            index=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    lang: Mapped[str] = mapped_column(String(2), nullable=False, default="fr")


class ProjectChartAccess(Base):
    """Project-local access policy for the Dynamics page.

    Administrators are deliberately not represented by a flag: their access is
    unconditional.  A missing row has the product defaults (readers on, the
    three respondent roles off), which keeps existing projects compatible.
    """
    __tablename__ = "project_chart_access"

    project_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), primary_key=True)
    readers: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    teachers: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    parents: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    student: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class SavedChartView(Base):
    """A personal or project-shared server-rendered Dynamics view."""
    __tablename__ = "saved_chart_views"
    __table_args__ = (
        UniqueConstraint("project_id", "owner_email", "name", name="ux_saved_chart_view_name"),
        Index("ix_saved_chart_views_project", "project_id", "shared", "is_default"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=False, index=True)
    owner_email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    shared: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class ScheduleVersion(Base):
    """Append-only custom-schedule version for one participant row.

    ``subject_id`` is present for teachers and NULL for parents/students. ``row_key`` is the stable
    database key (``subject:<id>`` or ``person``), avoiding SQLite's NULL uniqueness semantics.
    """
    __tablename__ = "schedule_versions"
    __table_args__ = (UniqueConstraint("stage_id", "email", "row_key", "effective_from",
                                       name="ux_schedule_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stage_id: Mapped[int] = mapped_column(ForeignKey("stages.id", ondelete="CASCADE"), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    subject_id: Mapped[int | None] = mapped_column(ForeignKey("list_items.id"), nullable=True)
    row_key: Mapped[str] = mapped_column(String(32), nullable=False, default="person")
    effective_from: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    weekdays: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # 0..4, Monday..Friday
    time_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="morning")
    exact_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    reminder_delay: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    stage: Mapped[Stage] = relationship()
    subject: Mapped[ListItem | None] = relationship()


class NoLesson(Base):
    """Teacher marked an expected custom-schedule day as having no lesson."""
    __tablename__ = "no_lesson"
    __table_args__ = (UniqueConstraint("stage_id", "email", "day", "subject_id", name="ux_no_lesson"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stage_id: Mapped[int] = mapped_column(ForeignKey("stages.id", ondelete="CASCADE"), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    day: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    subject_id: Mapped[int] = mapped_column(ForeignKey("list_items.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class SentMail(Base):
    """Scheduler marker: one row per (kind, campaign, stage, account, period) → never sent twice."""
    __tablename__ = "sent_mails"
    __table_args__ = (UniqueConstraint("kind", "campaign_id", "stage_id", "email", "period_key",
                                       name="ux_sent_mails"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    campaign_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stage_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    period_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    sent_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")


# --------------------------------------------------------------------------- round 6 (R6.6)

class HolidaySeries(Base):
    """Named school-holiday series (Paramètres → Vacances scolaires); a campaign picks one or none."""
    __tablename__ = "holiday_series"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    periods: Mapped[list["HolidayPeriod"]] = relationship(back_populates="series", cascade="all, delete-orphan",
                                                          order_by="HolidayPeriod.start")


class HolidayPeriod(Base):
    __tablename__ = "holiday_periods"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("holiday_series.id", ondelete="CASCADE"), nullable=False,
                                           index=True)
    name: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)    # {fr, lt, en}
    start: Mapped[date] = mapped_column(Date, nullable=False)
    end: Mapped[date] = mapped_column(Date, nullable=False)                  # inclusive

    series: Mapped[HolidaySeries] = relationship(back_populates="periods")


class Absence(Base):
    """Student absence (student-wide, every campaign): recorded by a parent (future + 14 days back) or the admin."""
    __tablename__ = "absences"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    start: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    end: Mapped[date] = mapped_column(Date, nullable=False)                  # inclusive
    category: Mapped[str] = mapped_column(String(16), nullable=False)        # maladie | famille | autre
    # User-entered text is retained verbatim. NULL is the backward-compatible
    # value for existing rows.
    note: Mapped[str | None] = mapped_column(
        Text, CheckConstraint("note IS NULL OR length(note) <= 300", name="ck_absence_note_length"),
        nullable=True)
    created_by: Mapped[str] = mapped_column(String(320), nullable=False)     # account e-mail
    created_by_role: Mapped[str] = mapped_column(String(16), nullable=False)  # parent | admin
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # Round 7b: absence belongs to the student card and therefore affects all
    # projects observing that student.
    student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"), nullable=True, index=True)

    @validates("note")
    def _valid_note(self, _key: str, value: str | None) -> str | None:
        if value is not None and len(value) > 300:
            raise ValueError("absence_note_too_long")
        return value


class Administrator(Base):
    """Round 6 "Additional administrators": accounts the owner made administrators (``added_by`` = owner e-mail),
    plus the owner's own preference row (``added_by`` NULL: the owner is admin through ADMIN_EMAILS, the row only
    stores "Aussi parent"). Lower-case e-mail."""
    __tablename__ = "administrators"

    email: Mapped[str] = mapped_column(String(320), primary_key=True)
    added_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    also_parent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


def make_sessionmaker(database_path: str) -> sessionmaker:
    engine = create_engine(
        f"sqlite:///{database_path}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record):  # pragma: no cover - trivial
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    Base.metadata.create_all(engine)
    from .migrate5 import add_columns  # round 5: new columns of existing tables (before any ORM query)
    add_columns(engine)
    from .migrate7 import add_columns as add_round7_columns
    add_round7_columns(engine)
    from .migrate7b import add_columns as add_round7b_columns
    add_round7b_columns(engine)
    from .migrate7d import migrate as migrate_round7d
    migrate_round7d(engine)
    from .migrate8 import add_columns as add_round8_columns
    add_round8_columns(engine)
    from .migrate9 import add_columns as add_round9_columns
    add_round9_columns(engine)
    from .migrate_types import add_columns as add_types_columns
    add_types_columns(engine)
    from .migrate11 import migrate as migrate_round11
    migrate_round11(engine)
    from .migrate11_questionnaires import add_columns as add_round11_questionnaire_columns
    add_round11_questionnaire_columns(engine)
    from .migrate12 import migrate as migrate_round12
    migrate_round12(engine)
    from .migrate14 import migrate as migrate_round14
    migrate_round14(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)
