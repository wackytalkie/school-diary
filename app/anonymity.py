"""Anonymity display rules (R5.7 as changed by the owner 2026-11-30; supersedes assumptions 27 and 28).

* Anonymity is a property of the teacher's PROFILE only. Label: "Enseignant(e) · <entry subject>" (no subject:
  "Enseignant(e)"). The old per-entry anonymity flag is ignored; ``entries.subject_id`` is the subject snapshot
  used by custom questionnaires and by the anonymous label.
* The admin always sees the real author plus an "anonyme" badge (and the label shown to others); exports carry
  the author and an ``anonymous`` column (profile at export time).
* Student entries are shown to readers as "Auto-évaluation (élève)"; teachers never see them.
* Reader timeline / fill table / chart filter: an anonymous teacher appears only under his label (no name,
  e-mail, user id, exact time or name-based order).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from sqlalchemy.orm import Session

from . import lists
from .db import AccountPref, Entry, ListItem
from .roles import PARENT, READ_ROLES, STUDENT, TEACHER, norm

ADMIN_VIEW, READER_VIEW, OWNER_VIEW, MAIL_VIEW = "admin", "reader", "owner", "mail"


@dataclass(frozen=True)
class AuthorView:
    name: str                # what to print as the author
    email: str | None        # real e-mail (admin / owner views only)
    kind: str                # "person" | "anon" | "student" | "parent"
    anonymous: bool          # author's profile is anonymous (admin view shows the badge when True)
    shown_as: str            # label others see (for the admin badge "anonyme · affiché « … »")
    group_key: str           # grouping key for "group by author" lists (anonymous authors grouped by label)


@dataclass(frozen=True)
class AuthorDisplay:
    """Small chart/export-facing author model.

    ``label`` is safe to render for the supplied viewer and ``key`` is safe to
    expose in filters.  Admin viewers get the real name with an explicit
    anonymous mark; other viewers get the subject label and cannot filter an
    anonymous teacher by identity.
    """
    key: str
    label: str
    anonymous: bool
    kind: str
    email: str | None
    shown_as: str


def subject_item(db: Session, subject_id: int | None) -> ListItem | None:
    return lists.valid_item(db, lists.SUBJECT, subject_id, allow_hidden=True) if subject_id else None


def anon_label(t, subject: ListItem | None, lang: str) -> str:
    label = lists.label(subject, lang) if subject is not None else ""
    return t("anon.label", subject=label) if label else t("anon.label_plain")


def student_label(t) -> str:
    return t("anon.student")


class AnonCache:
    """Profile lookups for one render (e-mail → AccountPref or None)."""

    def __init__(self, db: Session):
        self.db = db
        self._prefs: dict[str, AccountPref | None] = {}

    def prefs(self, email: str) -> AccountPref | None:
        email = norm(email)
        if email not in self._prefs:
            self._prefs[email] = self.db.get(AccountPref, email) if email else None
        return self._prefs[email]

    def is_anonymous(self, email: str, role: str) -> bool:
        p = self.prefs(email)
        return role == TEACHER and p is not None and bool(p.anonymous_default)

    def label(self, email: str, t, lang: str, subject_id: int | None = None) -> str:
        return anon_label(t, subject_item(self.db, subject_id), lang)


def is_anonymous(db: Session, email: str, role: str) -> bool:
    return AnonCache(db).is_anonymous(email, role)


def opaque_key(email: str) -> str:
    """Stable tie-break for ordering rows that must not reveal who is behind a label."""
    return hashlib.sha256(("anon-order:" + norm(email)).encode()).hexdigest()


def author_display(db: Session, entry_or_user, viewer, *, role: str | None = None,
                   subject_id: int | None = None, subject_label: str | None = None,
                   t=None, lang: str = "fr", cache: AnonCache | None = None) -> AuthorDisplay:
    """Return the canonical author identity for charts, filters and exports.

    ``entry_or_user`` may be an Entry or any object carrying ``email`` and
    ``name``.  ``viewer`` accepts the existing view constants or a current-user
    object.  Optional ``subject_label`` lets callers reuse an already-localised
    chart subject without another lookup.
    """
    entry = entry_or_user if isinstance(entry_or_user, Entry) else None
    user = entry.user if entry is not None else entry_or_user
    email = norm(getattr(user, "email", ""))
    name = (getattr(user, "name", "") or email).strip()
    if role is None:
        role = getattr(entry, "author_role", None) if entry is not None else getattr(user, "role", None)
    role = role or TEACHER
    if subject_id is None and entry is not None:
        subject_id = entry.subject_id
    cache = cache or AnonCache(db)
    anonymous = cache.is_anonymous(email, role)
    if not anonymous:
        shown_as = name
    elif subject_label is not None:
        shown_as = (t("anon.label", subject=subject_label) if t and subject_label else
                    t("anon.label_plain") if t else
                    f"Teacher · {subject_label}" if subject_label else "Teacher")
    else:
        shown_as = cache.label(email, t, lang, subject_id) if t else ("Teacher" if anonymous else name)
    if role == STUDENT:
        shown_as = student_label(t) if t else "Student self-assessment"
    elif role == PARENT:
        shown_as = t("role.parent_row", name=name) if t else f"{name} · Parent"

    admin = viewer in (ADMIN_VIEW, OWNER_VIEW, "admin", "owner") or bool(
        getattr(viewer, "is_admin", False) or getattr(viewer, "is_owner", False))
    if admin:
        label = (t("r7e.anonymous_name", name=name) if anonymous and t else
                 f"{name} · anonymous" if anonymous else name)
        return AuthorDisplay(f"email:{email}", label, anonymous,
                             "student" if role == STUDENT else "parent" if role == PARENT else "person",
                             email, shown_as)
    if role == STUDENT:
        return AuthorDisplay("student", shown_as, False, "student", None, shown_as)
    if anonymous:
        # Two anonymous teachers may teach the same subject.  Keep their
        # series distinct without exposing an e-mail or account id.
        return AuthorDisplay(f"anonymous:{subject_id or 0}:{opaque_key(email)[:12]}",
                             shown_as, True, "anon", None, shown_as)
    return AuthorDisplay(f"email:{email}", shown_as, False,
                         "parent" if role == PARENT else "person", None, shown_as)


def author_view(db: Session, entry: Entry, author_role: str, view: str, t, lang: str,
                cache: AnonCache | None = None) -> AuthorView:
    """How the author of ``entry`` is shown in ``view`` (admin / reader / owner / mail)."""
    cache = cache or AnonCache(db)
    user = entry.user
    real_name = (user.name or user.email) if user is not None else ""
    email = user.email if user is not None else None
    anon = cache.is_anonymous(email or "", author_role)
    shown = cache.label(email or "", t, lang, entry.subject_id) if anon else real_name
    if author_role == STUDENT:
        shown = student_label(t)
    if author_role == PARENT:            # R6.3: parent entries are signed "Prénom Nom · Parent"
        signed = t("role.parent_row", name=real_name)
        if view in (ADMIN_VIEW, OWNER_VIEW):
            return AuthorView(real_name, email, "parent", False, signed, f"u{entry.user_id}")
        return AuthorView(signed, None, "parent", False, signed, f"u{entry.user_id}")
    if view in (ADMIN_VIEW, OWNER_VIEW):
        return AuthorView(real_name, email, "student" if author_role == STUDENT else "person", anon, shown,
                          f"u{entry.user_id}")
    if author_role == STUDENT:
        return AuthorView(shown, None, "student", False, shown, "student")
    if anon:
        return AuthorView(shown, None, "anon", True, shown, f"anon:{shown}")
    return AuthorView(real_name, None, "person", False, real_name, f"u{entry.user_id}")


def respondent_label(db: Session, name: str, email: str, role: str, viewer_role: str, t, lang: str,
                     cache: AnonCache | None = None, subject_id: int | None = None) -> tuple[str, str]:
    """(label, kind) of a respondent row in the timeline / fill table / chart filter. Parents: "Name · Parent"
    for everybody (assumption 65). Admin: real name. Reader (or parent with a grant): student → "Auto-évaluation
    (élève)"; anonymous teacher → "Enseignant(e)" unless a row-specific subject id is supplied."""
    if role == PARENT:
        return t("role.parent_row", name=name or email), "parent"
    if viewer_role not in READ_ROLES:
        return name or email, "student" if role == STUDENT else "person"
    if role == STUDENT:
        return student_label(t), "student"
    cache = cache or AnonCache(db)
    if cache.is_anonymous(email, role):
        return cache.label(email, t, lang, subject_id), "anon"
    return name or email, "person"
