#!/usr/bin/env python3
"""Prove that ScoutDB replicates both ways between US and EU.

The queries are those of CIRISCore's scoutdb-replication-watch.py; this adds
strict SSH host keys, the shared alerts, and "could not tell". Each run writes
one heartbeat row per node: a row that crossed is the only proof accepted.
"""
import concurrent.futures as cf
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ops_alert  # noqa: E402
from ops_alert import finding, report, run  # noqa: E402

HOME = Path.home()
CORE = Path(os.environ.get("CORE_REPO", HOME / "CIRISCore")) / "scripts/scoutdb-replication-watch.py"
SOURCE = CORE if CORE.exists() else HOME / ".local/bin/scoutdb-replication-watch.py"


def queries():
    spec = importlib.util.spec_from_file_location("scoutdb_watch", SOURCE)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def sql(q, node, peer, since):
    """The shared query, counting exceptions since the last reading instead of for one hour."""
    text = q.facts_sql(node, peer)
    hour, start = "now() - interval '1 hour'", "select json_build_object("
    if text.count(hour) != 1 or start not in text:
        raise RuntimeError("the shared query has changed; adapt this check")
    if since and re.fullmatch(r"[0-9 :.+-]+", since):
        text = text.replace(hour, f"timestamptz '{since}'")
    return text.replace(start, start + "'now', now()::text,", 1)


def read(q, node, peer, since=None):
    cmd = ["ssh", "-4", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlgorithms=ssh-ed25519",
           "-o", f"UserKnownHostsFile={HOME}/.ciris_bridge_keys/ops_known_hosts", "-o", "ConnectTimeout=15", "-o", "ConnectionAttempts=1",
           "-o", "IdentitiesOnly=yes", "-i", str(q.SSH_KEY), f"root@{q.NODES[node]}", q.PSQL]
    try:
        r = subprocess.run(cmd, input=sql(q, node, peer, since), capture_output=True, text=True, timeout=75)
        if r.returncode == 0:
            return json.loads(r.stdout.strip().splitlines()[-1])
        if "Host key verification failed" in r.stderr:
            return {"error": "its SSH key is not the recorded one"}
        return {"error": "ssh could not connect"} if r.returncode == 255 else {"down": f"the host answers but its database does not (code {r.returncode})"}
    except (subprocess.TimeoutExpired, ValueError, IndexError) as e:
        return {"error": type(e).__name__}


def judge(facts, max_age=900, max_wal=2 * 1024**3, local=("cirislens.trace_events_factor_rollup_1h",)):
    F = {}
    for n, f in facts.items():
        if "error" in f:
            F[f"{n} reading"] = finding("unknown", f["error"])
            continue
        F[f"{n} reading"] = finding("ok", "host answers")
        if "down" in f:
            F[f"{n} database"] = finding("bad", f["down"])
            continue
        F[f"{n} database"] = finding("ok", "answers")

        def put(key, good, text, node=n):
            F[f"{node} {key}"] = finding("ok" if good else "bad", text)
        age = f["peer_beat_age_s"]
        put("inbound", age is not None and age <= max_age, "no row from the peer" if age is None else f"last row from the peer {age} s ago")
        put("outbound", f["senders"] >= 1, f"{f['senders']} peers pulling")
        slots = [s["name"] for s in f["slots"] if not s["active"] or s["wal_status"] == "lost" or (s["retained"] or 0) > max_wal]
        put("slots", f["slots"] and not slots, f"inactive, lost or over 2 GB: {', '.join(slots)}" if slots else f"{len(f['slots'])} slots")
        stray = sorted(set(f["not_in_repset"]) - set(local))
        put("tables", not stray, f"outside replication: {', '.join(stray[:6]) or 'none'}")
        put("columns", not f["column_list_gaps"], f"missing from the column lists: {', '.join(f['column_list_gaps'][:6]) or 'none'}")
    md5 = [f["schema_md5"] for f in facts.values() if "schema_md5" in f]
    if len(md5) == len(facts):
        F["schema"] = finding("ok" if len(set(md5)) == 1 else "bad", "same on both" if len(set(md5)) == 1 else "differs between US and EU")
    return F


def main():
    q = queries()
    a, b = q.NODES
    path = ops_alert.STATE / "scoutdb.since.json"
    log = ops_alert.read(path, {})  # {node: {"read": database time, "told": time, "waiting": exceptions}}
    with cf.ThreadPoolExecutor(2) as ex:
        facts = dict(zip((a, b), ex.map(lambda x: read(q, *x, log.get(x[0], {}).get("read")), ((a, b), (b, a)))))
    F = judge(facts, q.MAX_BEAT_AGE_S, q.MAX_SLOT_RETAINED_BYTES, q.NOT_REPLICATED)
    events = []
    for n, f in facts.items():
        if "now" in f:  # an event, never cleared: a discarded transaction stays missing on one side
            log[n] = {"read": f["now"], **ops_alert.hourly(f"{n}: {{}} replication exceptions; transactions may be missing on this side",
                                                            f["exceptions_1h"], log.get(n, {}), events)}
    code = report("scoutdb", F, events)
    ops_alert.write(path, log)
    if "-v" in sys.argv:
        for k, v in F.items():
            print(f"{v['status']:8}{k}: {v['text']}")
    return code


if __name__ == "__main__":
    run("scoutdb", main)
