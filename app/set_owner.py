"""Server recovery command used by scripts/set-owner.sh."""
from __future__ import annotations

import sys

from baltcore_auth import Account, Auth
from sqlalchemy import select

from .config import Settings
from .db import make_sessionmaker, utcnow
from .migrate7b import set_owner_email


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1 or "@" not in argv[0]:
        print("usage: scripts/set-owner.sh <email>", file=sys.stderr)
        return 2
    email = argv[0].strip().lower()
    settings = Settings.from_env()
    sessionmaker = make_sessionmaker(settings.database_path)
    Auth.create_tables(sessionmaker.kw["bind"])
    with sessionmaker() as db:
        account = db.scalar(select(Account).where(Account.email == email))
        if account is None:
            domain = email.rpartition("@")[2]
            account = Account(email=email, name="", lang=settings.default_language,
                              status="invited",
                              domain_exempt=bool(settings.allowed_domain and
                                                 domain != settings.allowed_domain),
                              created_at=utcnow())
            db.add(account)
            db.flush()
        set_owner_email(db, email)
        db.commit()
    # Build the configured authentication service only after the owner setting
    # and account exist, then issue a fresh invitation/reset URL.
    from .main import create_app
    app = create_app(settings)
    with app.state.sessionmaker() as db:
        account = db.scalar(select(Account).where(Account.email == email))
        link = app.state.auth.new_link(db, account.id)
    print(f"owner set to {email}")
    print(f"password link: {link}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
