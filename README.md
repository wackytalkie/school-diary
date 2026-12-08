# Student Support Diary

Student Support Diary is a server-rendered FastAPI application for coordinating student support across projects. Teachers, parents, students, readers, project administrators, and the service owner receive role-appropriate views of questionnaires, entries, absences, schedules, reminders, and analysis.

Features include multilingual FR/LT/EN interfaces, password and optional Google sign-in, project-level membership and exact-domain rules, customizable questionnaires and schedules, e-mail reminders, CSV/XLSX exports, accessible server-rendered charts, and SQLite migrations that run at startup. The UI contains no application JavaScript except the self-hosted ALTCHA client used by the authentication flow.

## Screenshots

No screenshots are published. Example screens can contain names, addresses, project labels, or questionnaire content and must be reviewed separately before sharing.

## Quick start with Docker

The authentication module [baltcore-auth](https://github.com/wackytalkie/baltcore-auth) (MIT) is installed by pip from its public release tag `v0.4.0` (see `requirements.txt`).

```sh
cp .env.example .env
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
# Put the printed value in SECRET_KEY and review the example domains and addresses.
docker compose up --build
```

Open the `BASE_URL` configured in `.env`. For local HTTP development, use `BASE_URL=http://localhost`, `SITE_DOMAIN=localhost`, and `COOKIE_SECURE=false`. The first address, in written order, in `ADMIN_EMAILS` bootstraps ownership of an empty database. Its invited account is created automatically: it can sign in with Google, or set a password through the one-time link printed in the server log. The example questionnaire is imported only when the questions table is empty.

## Configuration

| Key | Neutral default | Purpose |
| --- | --- | --- |
| `SITE_NAME` | localized catalog name | Optional name override for the UI, authentication pages, and mail |
| `SITE_COPYRIGHT` | localized catalog copyright | Optional footer copyright override |
| `BASE_URL` | `https://diary.example.org` | Canonical external application URL |
| `SITE_DOMAIN` | `diary.example.org` | Caddy host name |
| `ALLOWED_DOMAIN` | `school.example` | Legacy/bootstrap school domain; project rules are managed in the UI |
| `ADMIN_EMAILS` | `owner@example.org` | Bootstrap owner address list |
| `DEFAULT_LANGUAGE` | `fr` | Initial UI language (`fr`, `lt`, or `en`) |
| `STUDENT_LABEL` | `Alex Martin · Grade 8` | First-start legacy student label |
| `DATABASE_PATH` | `/data/diary.db` | SQLite database path |
| `QUESTIONS_PATH` | `questions.yaml` | First-start questionnaire seed |
| `COOKIE_SECURE` | `true` | Secure cookies and HSTS; disable only for local HTTP |
| `TIMEZONE` | `Europe/Vilnius` | Project scheduling timezone |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | empty | Optional Google OAuth credentials |
| `SMTP_HOST`, `SMTP_PORT` | `smtp-relay.brevo.com`, `587` | STARTTLS SMTP endpoint |
| `SMTP_USER`, `SMTP_PASSWORD` | empty | SMTP credentials; mail is disabled without both |
| `MAIL_FROM` | `diary@example.org` | Envelope/header sender address |
| `MAIL_FROM_NAME` | `Student Support Diary` | Sender display name |
| `CONTACT_EMAIL` | `contact@example.org` | Public privacy contact |
| `SCHEDULER_ENABLED` | `true` | In-process reminders and digests; run one app worker |

`SECRET_KEY` has no default in production and must be a long random value. `.env` and `data/` are intentionally ignored by Git.

## Security model

Authorization is checked per project and role on the server. Mutating forms use CSRF protection. Passwords are handled by the authentication package and stored as one-way hashes. The application uses a restrictive Content Security Policy (`default-src 'self'`) and does not expose OpenAPI endpoints. Caddy terminates TLS in the example deployment. Backups and SMTP/OAuth secrets remain outside the repository.

## Internationalization

The interface ships with French, Lithuanian, and English catalogs under `app/i18n/`. User-facing changes must update and test all three languages. `DEFAULT_LANGUAGE` selects the language used before a visitor chooses one.

## Tests

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

The private release pipeline also scans the assembled tree with the release owner's denylist before it can be copied into a public repository. The denylist and publishing machinery are intentionally not part of this public tree.

## Owner recovery

If the database owner must be recovered, run `scripts/set-owner.sh owner@example.org` in the configured application environment. The command creates a missing invited account and prints a fresh one-time password link.
