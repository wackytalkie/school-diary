"""Round-7 project and ownership transactional mails using the shared layout."""
from __future__ import annotations

from email.message import EmailMessage
from markupsafe import escape

from .scheduler import MailModel, render_mail


def _model(settings, t, *, kind: str, lang: str, subject: str, kicker: str,
           title: str, reason: str) -> MailModel:
    return MailModel(kind=kind, lang=lang, subject=subject, kicker=kicker, title=title,
                     brand=t("app.title"), brand_footer=t("m5.brand_footer"),
                     address=t("m5.address", url=settings.base_url.rstrip("/")), reason=reason)


def project_member(settings, t, *, to: str, name: str, project: str, role: str,
                   student: str, dates: str, actor: str, url: str,
                   subjects: list[str] | None = None, lang: str = "fr",
                   admin_granted: bool = False, respondent: bool = True) -> EmailMessage:
    """An existing account was added to a project, or (admin_granted) made its administrator."""
    if admin_granted:
        subject = t("r12.mail.admin_granted_subject", project=project)
        title = subject
        reason = t("r12.mail.admin_granted_footer", project=project)
        body = t("r12.mail.admin_granted_body", actor=actor, project=project)
    else:
        subject = t("r7b.mail.project_member_subject", project=project, role=role)
        title = t("r7.mail.project_added_title", project=project)
        reason = t("r7.mail.project_added_footer", project=project)
        body = t("r7.mail.project_added_body", actor=actor, project=project)
    m = _model(settings, t, kind="project_member", lang=lang, subject=subject,
               kicker=t("r7b.role.project_admin") if admin_granted else t("r7.mail.project_added_kicker"),
               title=title, reason=reason)
    first = "" if "@" in name else name.split()[0]
    hello = t("m5.hello", name=first) if first else t("m5.hello_noname")
    m.p(escape(hello), hello)
    m.p(escape(body), body)
    role_value = role + ((" · " + ", ".join(subjects)) if subjects else "")
    facts = [(t("r7b.mail.student"), student)] if student else []
    facts += [(t("r7.mail.role"), role_value)]
    if dates:
        facts.append((t("r7.mail.dates"), dates))
    m.facts(facts)
    m.button(t("r7b.mail.open_project"), url)
    if respondent and not admin_granted:
        notice = t("r7.mail.project_added_notice")
        m.small(escape(notice), notice, gap=True)
    note = t("r7.mail.usual_login")
    m.small(escape(note), note, gap=True)
    return render_mail(m, settings, to)


def link_joined(settings, t, *, to: str, name: str, email: str, project: str,
                role: str, subjects: list[str], valid_until: str, url: str,
                lang: str = "fr") -> EmailMessage:
    """Notify one project administrator that a link produced a member."""
    subject = t("r11.mail.admin.subject", project=project, name=name)
    m = _model(settings, t, kind="link_joined", lang=lang, subject=subject,
               kicker=t("r11.mail.admin.kicker"), title=t("r11.mail.admin.title"),
               reason=t("r11.mail.admin.reason"))
    body = t("r11.mail.admin.body", name=name, email=email, project=project, role=role)
    m.p(escape(body), body)
    facts = []
    if subjects:
        facts.append((t("r11.mail.admin.subjects"), ", ".join(subjects)))
    facts.append((t("r11.mail.admin.link"), valid_until))
    m.facts(facts)
    m.button(t("r11.mail.admin.open"), url)
    return render_mail(m, settings, to)


def first_login_active(settings, t, *, to: str, name: str, email: str, project: str,
                       role: str, url: str, lang: str = "fr") -> EmailMessage:
    """An app e-mail invitation was accepted for the first time."""
    subject = t("r14m.first_login.subject", name=name, project=project)
    m = _model(settings, t, kind="first_login", lang=lang, subject=subject,
               kicker=t("r14m.first_login.kicker"), title=subject,
               reason=t("r14m.first_login.reason"))
    body = t("r14m.first_login.body", name=name, email=email, project=project)
    m.p(escape(body), body)
    m.facts([(t("r14m.first_login.role"), role)])
    m.button(t("r14m.first_login.open"), url)
    return render_mail(m, settings, to)


def owner_transfer(settings, t, *, to: str, name: str, other_name: str,
                   new_owner: bool, kept_admin: bool, actor: str, at: str,
                   url: str, lang: str = "fr", project_count: int | None = None) -> EmailMessage:
    subject = (t("r7b.mail.owner_new_subject") if new_owner else
               t("r7b.mail.owner_old_subject", email=other_name))
    m = _model(settings, t, kind="owner_transfer", lang=lang, subject=subject,
               kicker=t("r7.mail.owner_kicker"),
               title=t("r7.mail.owner_new_title") if new_owner else t("r7.mail.owner_old_title"),
               reason=t("r7.mail.owner_footer"))
    first = "" if "@" in name else name.split()[0]
    hello = t("m5.hello", name=first) if first else t("m5.hello_noname")
    m.p(escape(hello), hello)
    body = (t("r7.mail.owner_actor", actor=actor, at=at) if new_owner else
            t("r7.mail.owner_old_body", owner=other_name, at=at))
    m.p(escape(body), body)
    if new_owner:
        m.facts([(t("r7.mail.you_manage"), t("r7.mail.all_projects")),
                 (t("r7.mail.connection"), t("r7.mail.unchanged")),
                 (t("r7.mail.previous_owner"), other_name)])
        m.button(t("r7.mail.open_global_settings"), url)
    else:
        rights = (t("r7.mail.kept_admin_count", n=project_count) if kept_admin and project_count is not None else
                  t("r7.mail.kept_admin") if kept_admin else t("r7.mail.no_admin"))
        m.facts([(t("r7.mail.your_rights"), rights),
                 (t("r7.mail.no_longer_access"), t("r7.mail.owner_only_settings")),
                 (t("r7.mail.new_owner"), other_name)])
        m.button(t("r7.mail.open_my_projects"), url)
    return render_mail(m, settings, to)
