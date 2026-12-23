"""Shared state and alert sender for the ops checks.

Every finding is ok, bad or unknown ("could not tell"). Unknown is never
treated as ok. A finding is reported when it has been seen in `runs`
consecutive runs, once, and again when it clears.
"""
import datetime
import json
import os
import smtplib
import ssl
import subprocess
from email.message import EmailMessage
from pathlib import Path

STATE = Path(os.environ.get("CIRIS_OPS_STATE_DIR", Path.home() / ".cache/ciris-ops"))


# {"host": ..., "port": 587, "user": ..., "password": ..., "to": ...}; mode 600, never in git.
MAIL = Path.home() / ".ciris_bridge_keys/ops_smtp.json"


def mail(subject, body):
    """Send by email, a path that uses none of our own servers. True if handed over."""
    try:
        c = json.loads(MAIL.read_text())
        m = EmailMessage()
        m["From"], m["To"], m["Subject"] = c["user"], c["to"], subject
        m.set_content(body)
        with smtplib.SMTP(c["host"], c.get("port", 587), timeout=20) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(c["user"], c["password"])
            s.send_message(m)
        return True
    except (OSError, ValueError, KeyError, smtplib.SMTPException) as e:
        with open(STATE / "alerts.log", "a") as f:
            f.write(f"  email not sent: {type(e).__name__}\n")
        return False


def send(check, level, text):
    """The one place alerts leave this machine. CIRIS notifications plug in here."""
    line = f"{datetime.datetime.now(datetime.timezone.utc):%FT%TZ} [{level}] {check}: {text}"
    print(line)
    with open(STATE / "alerts.log", "a") as f:
        f.write(line + "\n")
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=f"unix:path=/run/user/{os.getuid()}/bus")
    for cmd in (["logger", "-t", "ciris-ops", "--", line],
                ["notify-send", "-u", "normal" if level == "CLEARED" else "critical", "--", f"CIRIS ops: {level}", f"{check}: {text}"]):
        try:
            subprocess.run(cmd, env=env, timeout=10, capture_output=True, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
    mail(f"CIRIS ops: {level}: {check}", line)


def report(check, findings):
    """findings: {key: (status, text, runs)}. Returns 0 ok, 1 bad, 2 could not tell."""
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / f"{check}.state.json"
    try:
        old = json.loads(path.read_text())["findings"]
    except (OSError, ValueError, KeyError):
        old = {}
    new = {}
    for key, (status, text, runs) in findings.items():
        was = old.get(key, {})
        count = was.get("count", 0) + 1 if was.get("status") == status else 1
        told = was.get("told")
        if status == "ok":
            if told:
                send(check, "CLEARED", f"{key}: {text}")
            told = None
        elif count >= runs and told != status:
            send(check, "BAD" if status == "bad" else "COULD NOT TELL", f"{key}: {text}")
            told = status
        new[key] = {"status": status, "text": text, "count": count, "told": told}
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%FT%TZ")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"at": now, "findings": new}, indent=1))
    tmp.replace(path)
    kinds = {f[0] for f in findings.values()}
    return 1 if "bad" in kinds else 2 if "unknown" in kinds or not findings else 0
