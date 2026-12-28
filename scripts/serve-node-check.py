#!/usr/bin/env python3
"""Check the three ciris-server serve nodes. Read-only; one SSH connection per host.

  serve-node-check.py [-v]      run the check (cron)
  serve-node-check.py --accept  record the present version, start, identity and owner
                                as expected (run it after a planned roll). A changed
                                identity or owner also needs --accept-identity.
Exit: 0 ok, 1 bad, 2 could not tell. Only counts and hashes leave the hosts.
"""
import concurrent.futures as cf
import http.client
import json
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ops_alert  # noqa: E402
from ops_alert import finding  # noqa: E402

KEYS = Path.home() / ".ciris_bridge_keys"
BASE = ops_alert.STATE / "serve-node-check.expected.json"
SINCE = ops_alert.STATE / "serve-node-check.since.json"
BUILD = "/v1/builds/ciris-agent/3.0.11?target=python-source-tree"
ROW = "e19b9e8a596b5bde44b76620b5930cad2d4d9957f0b895d315deb6a99e1bf76e"
# ssh address, where the build rows are public (None: read on the host), public name behind Caddy
NODES = {
    "canonical-1": ("108.61.242.236", None, "lens.ciris-services-1.ai"),
    "registry-eu": ("91.99.150.121", "https://eu.registry.ciris-services-1.ai", "eu.registry.ciris-services-1.ai"),
    "registry-us": ("207.148.13.157", "https://us.registry.ciris-services-1.ai", "us.registry.ciris-services-1.ai"),
}
# Closed to the internet on purpose since 2026-12-25 (ciris_server_read_api_closed, ciris_status_port_closed).
CLOSED = {"canonical-1": (4243, 4253)}

REMOTE = r'''
import json,subprocess,hashlib,os,re,shutil,time
from concurrent.futures import ThreadPoolExecutor
def R(*a,t=25):
    try: return subprocess.run(a,capture_output=True,text=True,errors='replace',timeout=t)
    except subprocess.TimeoutExpired: return subprocess.CompletedProcess(a,-1,'','timeout')
o={'now':int(time.time())}
r=R('docker','inspect','ciris-server')
if r.returncode:
    o['container']='missing' if 'no such' in r.stderr.lower() else 'docker-error'; print(json.dumps(o)); raise SystemExit
i=json.loads(r.stdout)[0]; s=i['State']; o['container']='present'
o.update(running=s['Running'],exit=s['ExitCode'],oom=s['OOMKilled'],started=s['StartedAt'],restarts=i['RestartCount'],image=i['Config']['Image'])
def g(p):
    r=R('nsenter','-t',str(s['Pid']),'-n','curl','-s','-m','12','http://127.0.0.1:4243'+p,t=15)
    try: d=json.loads(r.stdout); return d.get('data',d)
    except (ValueError,AttributeError): return None
if s['Running']:
    with ThreadPoolExecutor(3) as ex: h,f,t=ex.map(g,('/health','/v1/federation/identity','/v1/trust-root'))
    o['health']=(h or {}).get('status')
    b=g(BUILD) if BUILD else None
    if isinstance((b or {}).get('rows'),list): o['build']=any(x.get('row_id')==ROW and x.get('stands') and x.get('blob_held') for x in b['rows'])
    o['identity']=hashlib.sha256(json.dumps([f.get('signer_key_id'),f.get('keys_in_use')],sort_keys=True).encode()).hexdigest() if f and f.get('keys_in_use') else None
    o['trust']=None if t is None else {'owner':t.get('owner'),'roots':sorted([x.get('root'),x.get('bundle')] for x in t.get('roots') or []),'counts':[t.get('held'),t.get('statements'),t.get('forks')],'valid':t.get('valid')}
L=R('docker','logs','--since',str(SINCE or o['now']-660),'ciris-server')
if L.returncode==0:
    x=re.sub(r'\x1b\[[0-9;]*m','',L.stdout+L.stderr); o['errors']=x.count(' ERROR '); o['panics']=x.count('panicked')
o['pending']=[x for x in('reset_pending.json','reset_pending.json.tmp','released.json') if os.path.exists('/data/cirisserver/'+x)]
o['disk_gb']=shutil.disk_usage('/data/cirisserver').free/1e9
try: o['mem_mb']=int(open('/sys/fs/cgroup/system.slice/docker-%s.scope/memory.stat'%i['Id']).read().split('anon ')[1].split()[0])/1048576
except (OSError,IndexError,ValueError): pass
print(json.dumps(o))
'''


def host(name, since=None):
    """The reading, or {"failed": why} when there is none."""
    cmd = ["ssh", "-4", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlgorithms=ssh-ed25519",
           "-o", f"UserKnownHostsFile={KEYS}/serve_known_hosts", "-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1",
           "-o", "IdentitiesOnly=yes", "-i", str(KEYS / "cirisbridge_ed25519"), f"root@{NODES[name][0]}", "nice python3 -I -"]
    try:
        r = subprocess.run(cmd, input=f"SINCE={since!r}\nBUILD={None if NODES[name][1] else BUILD!r}\nROW={ROW!r}\n{REMOTE}", capture_output=True, text=True, timeout=110)
    except subprocess.TimeoutExpired:
        return {"failed": "no answer within 110 s"}
    if "Host key verification failed" in r.stderr:
        return {"failed": "its SSH key is not the recorded one"}
    if r.returncode == 255:
        return {"failed": "ssh could not connect", "net": True}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"failed": "the reading script failed on the host"}


def fetch(url):
    # Cloudflare refuses urllib's default agent name.
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "ops-check"}), timeout=25)


def public(name):
    """What the outside sees. build: True, False or the failure; cert: days, or the failure."""
    _, url, dns = NODES[name]
    out = {}
    if url:
        try:
            with fetch(url + BUILD) as r:
                out["build"] = any(x.get("row_id") == ROW and x.get("stands") and x.get("blob_held") for x in json.load(r)["rows"])
        except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
            out["build"] = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__
            out["net"] = not isinstance(e, urllib.error.HTTPError)
    else:
        try:
            with fetch(f"https://{dns}/v1/identity") as r:
                out["name"] = r.status == 200
        except (OSError, http.client.HTTPException) as e:
            out["name"] = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__
            out["net"] = not isinstance(e, urllib.error.HTTPError)
    out["open"] = []
    for port in CLOSED.get(name, ()):
        try:
            socket.create_connection((NODES[name][0], port), 5).close()
            out["open"].append(port)
        except OSError:
            pass
    try:
        with socket.create_connection((dns, 443), 15) as c, ssl.create_default_context().wrap_socket(c, server_hostname=dns) as t:
            out["cert_days"] = (ssl.cert_time_to_seconds(t.getpeercert()["notAfter"]) - time.time()) / 86400
    except ssl.SSLCertVerificationError as e:
        out["cert_bad"] = e.verify_message
    except OSError:
        pass
    return out


def judge(n, d, q, e, F, events):
    def put(key, good, text, runs=2, mark=None):
        F[f"{n} {key}"] = finding("unknown" if good is None else "ok" if good else "bad", text, runs, mark)

    b = q.get("build", d.get("build"))
    if n in CLOSED:
        put("closed ports", not q["open"], f"open to the internet: {', '.join(map(str, q['open'])) or 'none'}")
        if d.get("running"):
            put("build row", b, "no reading" if b is None else "stands" if b else "missing or not standing")
    elif b == "HTTP 429":  # up, but our own address has used up its allowance (CIRISServer#1133): told only after two days
        put("public", None, "answers, but refuses this address for asking too often, so the build row can't be read from here", runs=300)
    else:
        put("public", b is True, "public address answers, build row stands" if b is True else
            "build row missing or not standing" if b is False else f"public address does not answer usefully: {b}")
    if "name" in q:
        put("public name", q["name"] is True, f"https name: {'answers' if q['name'] is True else q['name']}")
    if "cert_bad" in q:
        put("certificate", False, f"not valid: {q['cert_bad']}")
    else:
        c = q.get("cert_days")
        put("certificate", None if c is None else c > 21, "no reading" if c is None else f"{c:.0f} days left", mark=None if c is None or c > 7 else "last week")
    if "failed" in d:
        put("reading", None, d["failed"])
        return
    put("reading", True, "host answers")
    if d["container"] == "docker-error":
        put("container", None, "docker did not answer")
        return
    if d["container"] == "missing" or not d["running"]:
        put("container", False, "the container does not exist" if d["container"] == "missing" else f"stopped, exit code {d['exit']}, out of memory: {d['oom']}", 1)
        if d["container"] == "missing":
            return
    else:
        put("container", True, "running")
        silent = d["health"] is None and d["identity"] is None and d["trust"] is None
        put("API", not silent, "does not answer, though the container runs" if silent else "answers")
        if not silent:
            put("health", None if d["health"] is None else d["health"] in ("ok", "healthy"), f"health: {d['health'] or 'no reading'}")
            put("identity", None if None in (d["identity"], e.get("identity")) else d["identity"] == e["identity"],
                "no reading" if d["identity"] is None else "nothing recorded to compare with" if "identity" not in e else
                "as expected" if d["identity"] == e["identity"] else "CHANGED: this is not the recorded node identity", 1 if d["identity"] and "identity" in e else 2, d["identity"])
            t = d["trust"]
            if t is None:
                put("trust root", None, "no reading")
            else:
                own = t["owner"]
                put("owner", None if "owner" not in e else own == e["owner"], "nothing recorded to compare with" if "owner" not in e else
                    "as expected" if own == e["owner"] else "no owner, or the node could not read it" if own is None else "CHANGED: another owner", 1 if own and "owner" in e else 2, own)
                put("trust root", bool(t["roots"]) and bool(t["valid"]), f"{len(t['roots'])} roots, {t['valid']} valid")
        for k in ("image", "started", "restarts"):
            put(k, None if k not in e else d[k] == e[k], f"{d[k]}" if d[k] == e.get(k) else f"{e.get(k, 'nothing recorded')} -> {d[k]}", 1 if k in e else 2, str(d[k]))
        m = d.get("mem_mb")
        put("memory", None if m is None else m < 1434, "no reading" if m is None else f"{m:.0f} MB of 2048", 2 if m is None else 3)
    put("log", None if "errors" not in d else True, "docker logs failed" if "errors" not in d else "readable")
    if d.get("panics"):
        events.append(f"{n}: {d['panics']} panic lines since the last reading")
    put("waiting reset", not d["pending"], f"files: {', '.join(d['pending']) or 'none'}", 1)
    put("disk", d["disk_gb"] > 20, f"{d['disk_gb']:.0f} GB free", mark="very low" if d["disk_gb"] < 10 else None)


def accept(h):
    old = ops_alert.read(BASE, {})
    new = {}
    for n, d in h.items():
        if "failed" in d or d.get("container") != "present" or not d["running"]:
            sys.exit(f"not recorded: {n} gives no reading or is not running")
        new[n] = {k: d[k] for k in ("image", "started", "restarts", "identity")} | {"owner": (d["trust"] or {}).get("owner")}
        if None in new[n].values():
            sys.exit(f"not recorded: a value of {n} could not be read")
        for k in ("identity", "owner"):
            if old.get(n, {}).get(k, new[n][k]) != new[n][k] and "--accept-identity" not in sys.argv:
                sys.exit(f"not recorded: the {k} of {n} CHANGED. Find out why; --accept-identity records it.")
    ops_alert.write(BASE, new)
    print("recorded", {n: d["image"] for n, d in new.items()})
    return 0


def main():
    ops_alert.STATE.mkdir(parents=True, exist_ok=True)
    log = ops_alert.read(SINCE, {})  # {node: {"read": host time, "told": time, "waiting": ERROR lines}}
    with cf.ThreadPoolExecutor(6) as ex:
        h = {n: ex.submit(host, n, log.get(n, {}).get("read")) for n in NODES}
        p = {n: ex.submit(public, n) for n in NODES}
        h, p = {n: f.result() for n, f in h.items()}, {n: f.result() for n, f in p.items()}
    if "--accept" in sys.argv:
        return accept(h)
    F, events = {}, []
    # Nothing answers at all: far more likely this machine's network than three nodes.
    offline = all(h[n].get("net") and p[n].get("net") for n in NODES)
    F["network"] = finding("unknown", "no node answers from this machine; is it offline?") if offline else finding("ok", "nodes answer")
    if not offline:
        exp = ops_alert.read(BASE, {})
        for n in NODES:
            judge(n, h[n], p[n], exp.get(n, {}), F, events)
        t = {n: (h[n]["trust"]["roots"], h[n]["trust"]["counts"]) for n in NODES if h[n].get("trust")}
        same = all(v == next(iter(t.values())) for v in t.values())
        if not same:
            F["trust root alike"] = finding("bad", f"the nodes differ: {json.dumps(t)}")
        elif len(t) == len(NODES):  # a node without a reading has its own finding
            F["trust root alike"] = finding("ok", "same root, bundle and statements")
    for n, d in h.items():
        if "errors" in d:
            log[n] = {"read": d["now"], **ops_alert.hourly(f"{n}: {{}} ERROR lines", d["errors"], log.get(n, {}), events)}
    code = ops_alert.report("serve-node-check", F, events)
    # Only after the report: log lines count as seen once they have been reported.
    ops_alert.write(SINCE, log)
    if "-v" in sys.argv:
        for k, v in F.items():
            print(f"{v['status']:8}{k}: {v['text']}")
    return code


if __name__ == "__main__":
    ops_alert.run("serve-node-check", main)
