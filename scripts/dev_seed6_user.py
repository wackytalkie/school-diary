"""Dev only (agent C, round 6): the round-6 sample of scripts/dev_seed5.py + the user-page extras of
dev_seed5_user.py, served with a dev sign-in that also works for password-only (any-domain) parents.

    python scripts/dev_seed6_user.py /tmp/r6user                 # seed (parent granted "Suivi 2e trimestre")
    NOGRANT=1 python scripts/dev_seed6_user.py /tmp/r6user-ng    # seed without the parent's reader grant
    ADMINPARENT=1 python scripts/dev_seed6_user.py /tmp/r6user-ap  # the parent is also an administrator
    DEV_TODAY=2027-01-14 python scripts/dev_seed6_user.py /tmp/r6user --serve 8772

``/__dev/login?email=…`` binds the session to that account directly (no Google mock). Never used in production.
"""
from __future__ import annotations

import os
import sys
from datetime import date, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import dev_seed5 as base_seed  # noqa: E402
import dev_seed5_user as user_seed  # noqa: E402
from fastapi import Request  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from app import periods as P  # noqa: E402
from app.db import CampaignReader  # noqa: E402
from app.main import create_app  # noqa: E402


def seed(target: Path) -> None:
    base_seed.seed(target)
    user_seed.extend(target)
    if os.environ.get("ADMINPARENT"):     # sheet 33: Taylor is an added administrator "Aussi parent"
        from app import admins as A
        app = create_app(base_seed.settings_for(target))
        with app.state.sessionmaker() as db:
            A.add_admin(db, base_seed.PARENT, base_seed.ADMIN, app.state.settings, also_parent_flag=True)
            db.commit()
        app.state.sessionmaker.kw["bind"].dispose()
    if os.environ.get("NOGRANT"):
        app = create_app(base_seed.settings_for(target))
        with app.state.sessionmaker() as db:
            db.execute(delete(CampaignReader).where(CampaignReader.email == base_seed.PARENT))
            db.commit()
        app.state.sessionmaker.kw["bind"].dispose()


def serve(target: Path, port: int) -> None:
    import uvicorn
    from baltcore_auth import Account
    from fastapi.responses import RedirectResponse
    today = date.fromisoformat(os.environ.get("DEV_TODAY", "2027-01-14"))
    st_ = base_seed.settings_for(target)
    app = create_app(st_)
    app.state.clock = lambda: P.at_local(today, time(12, 0), st_.tz)

    @app.get("/__dev/login")
    def dev_login(request: Request, email: str = base_seed.ADMIN):
        with app.state.sessionmaker() as db:
            acc = db.scalar(select(Account).where(Account.email == email.lower()))
            app.state.auth.start_session(request, db, acc)
        return RedirectResponse("/", status_code=303)
    app.router.routes.insert(0, app.router.routes.pop())
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/r6user")
    if "--serve" in sys.argv:
        serve(target, int(sys.argv[sys.argv.index("--serve") + 1]))
    else:
        seed(target)
