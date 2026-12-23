#!/usr/bin/env python3
"""Check the three ciris-server serve nodes. Read-only; one SSH connection per host.

  serve-node-check.py            run the check (cron)
  serve-node-check.py --accept   record the present version, start, identity and
                                 owner as expected (run it after a planned roll)
Exit: 0 ok, 1 bad, 2 could not tell. Only counts and hashes leave the hosts.
"""
import concurrent.futures as cf
import datetime
import json
import os
import socket
import ssl
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ops_alert  # noqa: E402

KEYS = Path.home() / ".ciris_bridge_keys"
BASE = ops_alert.STATE / "serve-node-check.expected.json"
NODES = {
    "canonical-1": ("108.61.242.236", "http://108.61.242.236:4243"),
    "registry-eu": ("91.99.150.121", "https://eu.registry.ciris-services-1.ai"),
    "registry-us": ("207.148.13.157", "https://us.registry.ciris-services-1.ai"),
}
ROW_PATH = "/v1/builds/ciris-agent/3.0.11?target=python-source-tree"
ROW = "e19b9e8a596b5bde44b76620b5930cad2d4d9957f0b895d315deb6a99e1bf76e"

REMOTE = r'''
import json,subprocess,hashlib,os,re,shutil
R=lambda *a:subprocess.run(a,capture_output=True,text=True,errors='replace',timeout=25)
i=json.loads(R('docker','inspect','ciris-server').stdout)[0]; s=i['State']; o={}
o.update(running=s['Running'],oom=s['OOMKilled'],started=s['StartedAt'],restarts=i['RestartCount'],image=i['Config']['Image'])
def g(p):
    r=R('nsenter','-t',str(s['Pid']),'-n','curl','-s','-m','15','http://127.0.0.1:4243'+p)
    try: d=json.loads(r.stdout); return d.get('data',d)
    except ValueError: return None
h=g('/health'); o['health']=(h or {}).get('status')
f=g('/v1/federation/identity'); o['identity']=hashlib.sha256(json.dumps([f.get('signer_key_id'),f.get('keys_in_use')],sort_keys=True).encode()).hexdigest() if f and f.get('keys_in_use') else None
t=g('/v1/trust-root'); o['owner']=t.get('owner') if t else None
o['root']=[t.get('held'),t.get('statements'),t.get('forks'),t.get('valid')] if t else None
L=R('docker','logs','--since','11m','ciris-server'); L=re.sub(r'\x1b\[[0-9;]*m','',L.stdout+L.stderr)
o['errors']=len(re.findall(r' ERROR ',L)); o['panics']=L.count('panicked')
o['pending']=[x for x in('reset_pending.json','reset_pending.json.tmp','released.json') if os.path.exists('/data/cirisserver/'+x)]
o['disk_gb']=shutil.disk_usage('/data/cirisserver').free/1e9
try: o['mem_mb']=int(open('/sys/fs/cgroup/system.slice/docker-%s.scope/memory.stat'%i['Id']).read().split('anon ')[1].split()[0])/1048576
except (OSError,IndexError): o['mem_mb']=None
print(json.dumps(o))
'''


def host(name):
    ip = NODES[name][0]
    cmd = ["ssh", "-4", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlgorithms=ssh-ed25519",
           "-o", f"UserKnownHostsFile={KEYS}/serve_known_hosts", "-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1",
           "-o", "IdentitiesOnly=yes", "-i", str(KEYS / "cirisbridge_ed25519"), f"root@{ip}", "nice python3 -I -"]
    try:
        r = subprocess.run(cmd, input=REMOTE, capture_output=True, text=True, timeout=75)
        return json.loads(r.stdout)
    except (subprocess.TimeoutExpired, ValueError) as e:
        return {"unreachable": type(e).__name__}


def public(name):
    url, out = NODES[name][1], {}
    try:
        with urllib.request.urlopen(url + ROW_PATH, timeout=25) as r:
            rows = json.load(r)["rows"]
        out["row"] = any(x.get("row_id") == ROW and x.get("stands") and x.get("blob_held") for x in rows)
    except Exception as e:  # any failure here means the public name did not answer usefully
        out["error"] = type(e).__name__
    if url.startswith("https://"):
        try:
            n = url[8:]
            with socket.create_connection((n, 443), 15) as c, ssl.create_default_context().wrap_socket(c, server_hostname=n) as t:
                out["cert_days"] = (ssl.cert_time_to_seconds(t.getpeercert()["notAfter"]) - datetime.datetime.now().timestamp()) / 86400
        except (OSError, ssl.SSLError) as e:
            out["cert_error"] = type(e).__name__
    return out


def main():
    ops_alert.STATE.mkdir(parents=True, exist_ok=True)
    with cf.ThreadPoolExecutor(6) as ex:
        h = {n: ex.submit(host, n) for n in NODES}
        p = {n: ex.submit(public, n) for n in NODES}
        h, p = {n: f.result() for n, f in h.items()}, {n: f.result() for n, f in p.items()}
    if "--accept" in sys.argv:
        new = {n: {k: h[n].get(k) for k in ("image", "started", "restarts", "identity", "owner")} for n in NODES}
        if any(v is None for d in new.values() for v in d.values()):
            sys.exit("not recorded: a value could not be read")
        BASE.write_text(json.dumps(new, indent=1))
        print("recorded", {n: d["image"] for n, d in new.items()})
        return 0
    try:
        exp = json.loads(BASE.read_text())
    except (OSError, ValueError):
        exp = {}
    F = {}
    if all("unreachable" in h[n] and "error" in p[n] for n in NODES):
        # Nothing answers at all: far more likely this machine's network than three nodes.
        # Keep what was known about the nodes, and report only this.
        return ops_alert.report("serve-node-check-network", {"network": ("unknown", "no node answers from this machine; is it offline?", 2)})
    ops_alert.report("serve-node-check-network", {"network": ("ok", "nodes answer", 2)})

    def put(key, value, good, text, runs=2):
        F[key] = ("unknown" if value is None else "ok" if good else "bad", text if value is not None else "no reading", runs)

    for n in NODES:
        d, q, e = h[n], p[n], exp.get(n, {})
        up = "unreachable" not in d
        F[f"{n} ssh"] = ("ok", "answers", 2) if up else ("unknown", f"host did not give a reading ({d['unreachable']})", 2)
        put(f"{n} public", True, q.get("row"), f"public address: {q.get('error') or ('build row stands' if q.get('row') else 'build row missing or not standing')}")
        if NODES[n][1].startswith("https://"):
            c = q.get("cert_days")
            put(f"{n} certificate", c, (c or 0) > 21, f"{c or 0:.0f} days left")
        if not up:
            continue  # the ssh finding above already reports this host
        put(f"{n} running", d["running"], d["running"] and not d["oom"], f"running={d['running']} oom={d['oom']}", 1)
        put(f"{n} panics", d["panics"], d["panics"] == 0, f"{d['panics']} panic lines in 11 min", 1)
        put(f"{n} reset", d["pending"], not d["pending"], f"waiting reset files: {d['pending'] or 'none'}", 1)
        for k in ("identity", "owner", "image", "started", "restarts"):
            v = d[k] if k in e else None
            show = "as expected" if v == e.get(k) else "CHANGED" if k in ("identity", "owner") else f"{e.get(k)} -> {d[k]}"
            put(f"{n} {k}", v, v == e.get(k), show, 2 if v is None else 1)
        put(f"{n} health", d["health"], d["health"] in ("ok", "healthy"), f"health={d['health']}")
        put(f"{n} errors", d["errors"], d["errors"] == 0, f"{d['errors']} ERROR lines in 11 min")
        put(f"{n} disk", d["disk_gb"], d["disk_gb"] > 20, f"{d['disk_gb']:.0f} GB free")
        m = d["mem_mb"]
        put(f"{n} memory", m, (m or 0) < 1434, f"{m or 0:.0f} MB of 2048", 3)
    roots = [h[n].get("root") for n in NODES]
    put("trust root same on all", None if None in roots else roots, all(r == roots[0] for r in roots), "same" if all(r == roots[0] for r in roots) else f"differs: {roots}")
    rc = ops_alert.report("serve-node-check", F)
    if sys.stdout.isatty() or "-v" in sys.argv:
        for k, v in F.items():
            print(f"{v[0]:8}{k}: {v[1]}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
