import importlib.util
import json
import stat
from pathlib import Path

from app.config import Settings

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("make_env", ROOT / "scripts" / "make_env.py")
make_env = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make_env)


def _inputs(tmp_path):
    g = tmp_path / "client_secret_123.json"
    g.write_text(json.dumps({"web": {"client_id": "cid.apps.googleusercontent.com", "client_secret": "GOCSPX-abc"}}))
    k = tmp_path / "brevo-smtp.txt"
    k.write_text("xsmtpsib-KEY123\n")
    return g, k


def test_make_env_writes_complete_env(tmp_path, monkeypatch, capsys):
    g, k = _inputs(tmp_path)
    out = tmp_path / "prod.env"
    assert make_env.main(["--google-json", str(g), "--smtp-key-file", str(k),
                          "--smtp-user", "smtp-user@example.org", "--out", str(out)]) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    env = dict(l.split("=", 1) for l in out.read_text().splitlines() if l and not l.startswith("#"))
    assert env["GOOGLE_CLIENT_ID"] == "cid.apps.googleusercontent.com"
    assert env["GOOGLE_CLIENT_SECRET"] == "GOCSPX-abc"
    assert len(env["SECRET_KEY"]) >= 40
    assert env["SMTP_USER"] == "smtp-user@example.org" and env["SMTP_PASSWORD"] == "xsmtpsib-KEY123"
    assert env["MAIL_FROM"] == "diary@example.org" and env["COOKIE_SECURE"] == "true"
    printed = capsys.readouterr().out
    assert "GOCSPX-abc" not in printed and "KEY123" not in printed
    # The app reads it: SMTP configured, secrets loaded.
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    s = Settings.from_env()
    assert s.smtp_configured and s.google_client_secret == "GOCSPX-abc"


def test_make_env_never_overwrites(tmp_path):
    g, k = _inputs(tmp_path)
    out = tmp_path / "prod.env"
    out.write_text("SECRET_KEY=keep\n")
    assert make_env.main(["--google-json", str(g), "--smtp-key-file", str(k),
                          "--smtp-user", "smtp-user@example.org", "--out", str(out)]) == 1
    assert out.read_text() == "SECRET_KEY=keep\n"


def test_make_env_rejects_bad_inputs(tmp_path):
    g, k = _inputs(tmp_path)
    g.write_text(json.dumps({"web": {}}))
    try:
        make_env.main(["--google-json", str(g), "--smtp-key-file", str(k),
                       "--smtp-user", "smtp-user@example.org", "--out", str(tmp_path / "x.env")])
    except SystemExit as e:
        assert "client_secret" in str(e)
    else:
        raise AssertionError("expected SystemExit")
    assert not (tmp_path / "x.env").exists()
