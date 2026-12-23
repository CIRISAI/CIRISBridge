"""Shared state and alert sender for the ops checks.

Every finding is ok, bad or unknown ("could not tell"). Unknown is never treated
as ok. A finding alerts once it has been not-ok for `runs` runs in a row (bad and
unknown count together), again when unknown turns to bad or its `mark` changes,
once a day while it lasts, and when it clears. Mail that cannot be sent is kept.
"""
import contextlib
import fcntl
import json
import os
import smtplib
import ssl
import subprocess
import sys
import time
import traceback
from email.message import EmailMessage
from pathlib import Path

STATE = Path(os.environ.get("CIRIS_OPS_STATE_DIR", Path.home() / ".cache/ciris-ops"))
# {"host": ..., "port": 587, "user": ..., "password": ..., "to": ...}; mode 600, never in git.
MAIL = Path.home() / ".ciris_bridge_keys/ops_smtp.json"
REMIND = 24 * 3600
WORDS = {"bad": "BAD", "unknown": "COULD NOT TELL"}


def finding(status, text, runs=2, mark=None):
    return {"status": status, "text": text, "runs": runs, "mark": mark}


def read(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=1))
    tmp.replace(path)


@contextlib.contextmanager
def _lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "ops.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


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
        with open(STATE / "mail-errors.log", "a") as f:
            f.write(f"{time.strftime('%FT%TZ', time.gmtime())} {type(e).__name__}\n")
        return False


def _tell(lines):
    """Log, show on the desktop and queue for mail. CIRIS notifications plug in here."""
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=f"unix:path=/run/user/{os.getuid()}/bus")
    for line in lines:
        print(line)
        with open(STATE / "alerts.log", "a") as f:
            f.write(line + "\n")
        for cmd in (["logger", "-t", "ciris-ops", "--", line], ["notify-send", "-u", "critical", "--", "CIRIS ops", line]):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(cmd, env=env, timeout=10, capture_output=True, check=False)


def _flush(lines):
    """One mail for everything unsent. Kept in outbox.json until it is handed over."""
    box = STATE / "outbox.json"
    queue = (read(box, []) + lines)[-200:]
    if queue and MAIL.exists():
        first = queue[0].split(" ", 1)[1]
        more = f" (+{len(queue) - 1} more)" if len(queue) > 1 else ""
        if mail(f"CIRIS ops: {first[:120]}{more}", "\n".join(queue) + "\n"):
            queue = []
    write(box, queue)


def hourly(text, count, log, events):
    """Events that can stream: the first is told at once, then one sum per hour.

    `text` has {} for the number; `log` is what the last call returned.
    """
    now, waiting = time.time(), log.get("waiting", 0) + count
    if waiting and now - log.get("told", 0) >= 3600:
        events.append(text.format(waiting) + (" since the last message" if log.get("waiting") else " since the last reading"))
        return {"told": now, "waiting": 0}
    return {"told": log.get("told", 0), "waiting": waiting}


def report(check, findings, events=()):
    """findings: {key: finding(...)}; events: texts told once, never cleared.

    Keys missing from `findings` keep their state. Returns 0 ok, 1 bad, 2 could not tell.
    """
    now, lines = time.time(), []
    stamp = time.strftime("%FT%TZ", time.gmtime(now))

    def tell(word, text):
        lines.append(f"{stamp} [{word}] {check}: {text}")

    with _lock():
        path = STATE / f"{check}.state.json"
        state = read(path, {}).get("findings", {})
        for key, f in {"check itself": finding("ok", "runs"), **findings}.items():
            was = state.get(key, {})
            told = was.get("told")
            if f["status"] == "ok":
                if told:
                    tell("CLEARED", f"{key}: {f['text']}")
                state[key] = {"status": "ok", "text": f["text"], "not_ok": 0, "told": None}
                continue
            count = was.get("not_ok", 0) + 1
            worse = told and told["status"] == "unknown" and f["status"] == "bad"
            moved = told and f["status"] == "bad" and f["mark"] is not None and f["mark"] != told.get("mark")
            due = told and now - told["at"] >= REMIND
            if (not told and count >= f["runs"]) or worse or moved or due:
                tell(WORDS[f["status"]] + (" STILL" if due and not (worse or moved) else ""), f"{key}: {f['text']}")
                mark = f["mark"] if f["status"] == "bad" else (told or {}).get("mark")
                told = {"status": f["status"], "at": now, "mark": mark}
            state[key] = {"status": f["status"], "text": f["text"], "not_ok": count, "told": told}
        for text in events:
            tell("EVENT", text)
        _tell(lines)
        _flush(lines)  # before the state is saved: a crash repeats an alert, never drops it
        write(path, {"at": stamp, "findings": state})
    kinds = {f["status"] for f in findings.values()}
    return 1 if "bad" in kinds or events else 2 if "unknown" in kinds or not findings else 0


def run(check, main):
    """Entry point for a check: a crash is itself a finding."""
    try:
        code = main()
    except Exception as e:  # anything unforeseen must be heard, not lost in cron
        traceback.print_exc()
        code = report(check, {"check itself": finding("unknown", f"the check crashed: {type(e).__name__}")})
    sys.exit(code)
