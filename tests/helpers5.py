"""Round-5 test helpers: accounts with roles, campaigns with stages/questions/entries, all direct DB."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from baltcore_auth import Account

from app import campaigns as C
from app.db import Campaign, Entry, Question, Role, Stage, StageRespondent, User


def account(db, email, name=None, role="teacher", lang="fr", blocked=False, with_user=True):
    email = email.lower()
    acc = db.scalar(select(Account).where(Account.email == email))
    if acc is None:
        acc = Account(email=email, name=name or email.split("@")[0].title(), lang=lang, status="active",
                      blocked=blocked, created_at=datetime(2026, 9, 1))
        db.add(acc)
    else:
        acc.lang, acc.blocked, acc.status = lang, blocked, "active"
        if name:
            acc.name = name
    if role != "teacher":
        r = db.get(Role, email)
        if r is None:
            db.add(Role(email=email, role=role))
        else:
            r.role = role
    user = None
    if with_user:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email, name=name or email.split("@")[0].title(), first_seen=datetime(2026, 9, 1),
                        last_seen=datetime(2026, 9, 1))
            db.add(user)
    db.commit()
    return user


def campaign(db, name, start, stages, status="running", final_thanks=None):
    """stages: list of dicts {name, end, per, school (bool), reminders (bool), resp [emails], questions
    [dict(key, type, ...)]}. Returns (campaign, [Stage])."""
    c = Campaign(name={"fr": name, "lt": name + " LT", "en": ""}, start_date=start, status=status,
                 final_thanks=final_thanks if final_thanks is not None else {"fr": "Merci à tous.", "lt": "Ačiū visiems."})
    db.add(c)
    db.flush()
    out = []
    for i, s in enumerate(stages, start=1):
        st = Stage(position=i, name={"fr": s.get("name", f"Questionnaire {i}"), "lt": "", "en": ""},
                   start_date=s.get("start"),
                   end_date=s.get("end"), periodicity=s.get("per", "weekly"),
                   school_days_only=s.get("school", True), reminders_on=s.get("reminders", True),
                   late_days=s.get("late_days", 3), max_reminders=s.get("max_reminders", 2),
                   due_weekday=s.get("due", 4),
                   instruction={"fr": s.get("instruction", "Remplissez chaque semaine.\nMerci."),
                                "lt": "Pildykite kas savaitę.", "en": ""},
                   thanks={"fr": s.get("thanks", ""), "lt": "", "en": ""})
        c.stages.append(st)
        db.flush()
        for e in s.get("resp", []):
            st.respondents.append(StageRespondent(stage_id=st.id, email=e.lower(),
                                                  added_at=s.get("added_at", datetime(2026, 1, 1))))
        for j, q in enumerate(s.get("questions", []), start=1):
            db.add(Question(key=q["key"], type=q.get("type", "scale"), required=q.get("required", False),
                            position=j, hidden=q.get("hidden", False),
                            labels={"fr": q.get("label", q["key"]), "lt": "", "en": ""},
                            min=q.get("min", 1 if q.get("type", "scale") == "scale" else None),
                            max=q.get("max", 5 if q.get("type", "scale") == "scale" else None),
                            options=q.get("options"), stage_id=st.id, indicator_id=q.get("indicator"),
                            max_days_back=q.get("max_days_back")))
        out.append(st)
    db.commit()
    return c, out


def opts(*ids):
    return [{"id": i, "label": {"fr": i.capitalize(), "lt": "", "en": ""}, "hidden": False} for i in ids]


def entry(db, email, stage, period_key, answers, created=datetime(2026, 12, 2, 12, 0), observed=None,
          anonymous=False, subject_id=None):
    user = db.scalar(select(User).where(User.email == email.lower()))
    e = Entry(user_id=user.id, created_at=created, updated_at=created, answers=answers, stage_id=stage.id,
              period_key=period_key, observed_on=observed or created.date(), anonymous=anonymous,
              subject_id=subject_id)
    db.add(e)
    db.commit()
    return e


def sd(stage):
    return C.stage_dates(stage)


def copy_all_questions(db, src, dst, *, link_to_originals: bool = False) -> int:
    """Copy every question of ``src`` into ``dst`` through the live "Reuse questions" path (app.reuse10, the
    engine behind POST /admin/stages/{sid}/reuse). Returns the number of copies."""
    from app import qstore, reuse10
    record = reuse10.execute(db, dst, qstore.ordered(db, src.id), "fr", link_to_originals=link_to_originals)
    return len(record["copies"])


def link_questions(db, q, target) -> str | None:
    """Link ``q`` with ``target`` through the live link model (app.links.link, as the question editor does).
    Returns None, or the refusal code (other_project, same_questionnaire, other_type, ...)."""
    from app import links
    try:
        links.link(db, q, [target])
    except links.LinkError as exc:
        return exc.code
    return None
