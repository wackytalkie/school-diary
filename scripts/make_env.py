#!/usr/bin/env python3
"""Build the production .env from .env.example plus the secrets kept outside the repo.

Usage:
    python3 scripts/make_env.py [--google-json PATH] [--smtp-key-file PATH] [--smtp-user LOGIN] [--out PATH]

Defaults look in ~/.config/student-support-diary/: the newest client_secret*.json (Google OAuth download) and the newest
*brevo*/*smtp* text file (Brevo SMTP key). SECRET_KEY is generated. The result is written with mode 600 and
never printed; an existing output file is not overwritten (so SECRET_KEY stays stable).
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS_DIR = Path.home() / ".config" / "student-support-diary"


def newest(paths: list[Path]) -> Path | None:
    files = [p for p in paths if p.is_file()]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def fill(template: str, values: dict[str, str]) -> str:
    out = []
    for line in template.splitlines():
        key = line.split("=", 1)[0] if "=" in line and not line.lstrip().startswith("#") else None
        if key in values:
            line = f"{key}={values[key]}"
        out.append(line)
    return "\n".join(out) + "\n"


def build(google_json: Path, smtp_key_file: Path, smtp_user: str, template: str) -> str:
    data = json.loads(google_json.read_text())
    web = data.get("web") or data.get("installed") or {}
    client_id, client_secret = web.get("client_id", ""), web.get("client_secret", "")
    if not client_id or not client_secret:
        raise SystemExit(f"{google_json}: no client_id/client_secret in the JSON")
    smtp_key = smtp_key_file.read_text().strip()
    if not smtp_key or any(c.isspace() for c in smtp_key):
        raise SystemExit(f"{smtp_key_file}: expected exactly one SMTP key on one line")
    return fill(template, {
        "GOOGLE_CLIENT_ID": client_id,
        "GOOGLE_CLIENT_SECRET": client_secret,
        "SECRET_KEY": secrets.token_urlsafe(48),
        "SMTP_USER": smtp_user,
        "SMTP_PASSWORD": smtp_key,
    })


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--google-json", type=Path)
    ap.add_argument("--smtp-key-file", type=Path)
    ap.add_argument("--smtp-user", required=True)
    ap.add_argument("--out", type=Path, default=ROOT / ".env")
    args = ap.parse_args(argv)

    google_json = args.google_json or newest(list(SECRETS_DIR.glob("client_secret*.json")))
    smtp_key_file = args.smtp_key_file or newest(
        [p for p in SECRETS_DIR.glob("*") if p.suffix in ("", ".txt") and ("brevo" in p.name.lower() or "smtp" in p.name.lower())])
    if not google_json:
        print(f"Google JSON not found in {SECRETS_DIR} (use --google-json)", file=sys.stderr)
        return 2
    if not smtp_key_file:
        print(f"SMTP key file not found in {SECRETS_DIR} (use --smtp-key-file)", file=sys.stderr)
        return 2
    if args.out.exists():
        print(f"{args.out} already exists, not overwritten (delete it to regenerate).", file=sys.stderr)
        return 1

    content = build(google_json, smtp_key_file, args.smtp_user, (ROOT / ".env.example").read_text())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(content)
    print(f"Written {args.out} (mode 600) from {google_json.name} + {smtp_key_file.name}. Secrets not shown.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
