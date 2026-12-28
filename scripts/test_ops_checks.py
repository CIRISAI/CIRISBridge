"""Simulated faults for the ops checks. Run: python3 -m unittest scripts/test_ops_checks.py"""
import copy
import importlib.util
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ops_alert  # noqa: E402
from ops_alert import finding  # noqa: E402


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ops_alert.STATE = Path(tmp.name)
        ops_alert.MAIL = Path(tmp.name) / "smtp.json"
        ops_alert.MAIL.write_text("{}")
        self.mails, self.told, self.mail_works = [], [], True
        ops_alert._tell = self.told.extend

        def mail(_subject, body):
            if self.mail_works:
                self.mails.append(body)
            return self.mail_works
        ops_alert.mail = mail

    def go(self, *a, **k):
        self.told.clear()
        code = ops_alert.report("t", *a, **k)
        return code, [x.split("[", 1)[1] for x in self.told]


class Alerts(Base):
    def test_two_runs_once_and_cleared(self):
        bad = {"x": finding("bad", "b")}
        self.assertEqual([len(self.go(bad)[1]) for _ in range(4)], [0, 1, 0, 0])
        self.assertIn("CLEARED", self.go({"x": finding("ok", "o")})[1][0])

    def test_failed_mail_is_kept(self):
        self.mail_works = False
        self.go({"x": finding("bad", "b", 1)})
        for _ in range(3):
            self.go({"x": finding("ok", "o")})
        self.mail_works = True
        self.go({"x": finding("ok", "o")})
        self.assertEqual(len(self.mails), 1)
        self.assertIn("[BAD] t: x: b", self.mails[0])
        self.assertIn("CLEARED", self.mails[0])
        self.go({"x": finding("ok", "o")})
        self.assertEqual(len(self.mails), 1)

    def test_bad_and_unknown_in_turn(self):
        n = [len(self.go({"x": finding("bad" if i % 2 else "unknown", "t")})[1]) for i in range(12)]
        self.assertEqual((n[1], sum(n)), (1, 1))

    def test_unknown_then_bad_escalates(self):
        for _ in range(3):
            self.go({"x": finding("unknown", "u")})
        self.assertTrue(self.go({"x": finding("bad", "b")})[1][0].startswith("BAD]"))

    def test_new_value_alerts_again(self):
        n = [len(self.go({"x": finding("bad", "b", 1, m)})[1]) for m in ("1", "1", "2", "2", "3")]
        self.assertEqual(n, [1, 0, 1, 0, 1])

    def test_missing_key_keeps_its_state(self):
        self.go({"x": finding("bad", "b", 1)})
        self.go({"y": finding("ok", "o")})
        self.assertIn("CLEARED", self.go({"x": finding("ok", "o")})[1][0])

    def test_daily_reminder(self):
        self.go({"x": finding("bad", "b", 1)})
        real = time.time
        try:
            ops_alert.time.time = lambda: real() + 90000
            self.assertIn("STILL", self.go({"x": finding("bad", "b", 1)})[1][0])
        finally:
            ops_alert.time.time = real

    def test_event_once_without_cleared(self):
        self.assertEqual(self.go({"x": finding("ok", "o")}, ["boom"])[0], 1)
        self.assertEqual(self.go({"x": finding("ok", "o")}), (0, []))

    def test_crash_is_heard(self):
        def boom():
            raise RuntimeError
        sys.stderr, keep = open("/dev/null", "w"), sys.stderr
        try:
            for _ in range(2):
                with self.assertRaises(SystemExit) as e:
                    ops_alert.run("t", boom)
        finally:
            sys.stderr.close()
            sys.stderr = keep
        self.assertEqual(e.exception.code, 2)
        self.assertIn("crashed", self.told[-1])
        self.assertIn("CLEARED", self.go({"x": finding("ok", "o")})[1][0])


class Nodes(Base):
    D = {"now": 1000, "container": "present", "running": True, "exit": 0, "oom": False, "started": "t0", "restarts": 0, "image": "v", "health": "ok",
         "identity": "i", "trust": {"owner": "o", "roots": [["r", "b"]], "counts": [2, 14, 0], "valid": 2}, "errors": 0, "panics": 0, "pending": [],
         "disk_gb": 80, "mem_mb": 300, "build": True}
    P = {"build": True, "cert_days": 70, "open": []}

    def setUp(self):
        super().setUp()
        self.m = m = load("serve-node-check")
        m.BASE, m.SINCE = ops_alert.STATE / "e.json", ops_alert.STATE / "s.json"
        self.h, self.p = {n: copy.deepcopy(self.D) for n in m.NODES}, {n: dict(self.P) for n in m.NODES}
        self.p["canonical-1"]["name"] = True
        del self.p["canonical-1"]["build"]  # its port is closed: read on the host
        self.since = {}
        m.host = lambda n, since=None: (self.since.__setitem__(n, since), self.h[n])[1]
        m.public = lambda n: self.p[n]
        self.accept()
        self.assertEqual(self.run_(), (0, []))

    def accept(self, *extra):
        sys.argv, keep = ["x", "--accept", *extra], (sys.argv, sys.stdout)
        sys.stdout = open("/dev/null", "w")
        try:
            return self.m.main()
        finally:
            sys.stdout.close()
            sys.argv, sys.stdout = keep

    def run_(self):
        self.told.clear()
        sys.argv = ["x"]
        return self.m.main(), [x.split("[", 1)[1] for x in self.told]

    def case(self, level, first, node="registry-us", pub=None, drop=(), **change):
        keep = copy.deepcopy((self.h, self.p))
        self.h[node].update(change)
        self.p[node].update(pub or {})
        for k in drop:
            del self.h[node][k]
        runs = [self.run_()[1] for _ in range(4)]
        self.assertEqual([len(r) for r in runs], [int(i == first) for i in range(1, 5)], runs)
        self.assertTrue(runs[first - 1][0].startswith(level + "]"), runs)
        self.h, self.p = keep
        code, told = self.run_()
        self.assertEqual((code, len(told)), (0, 1), told)
        self.assertIn("CLEARED", told[0])

    def test_bad_at_once(self):
        self.case("BAD", 1, running=False, health=None, identity=None, trust=None)
        for c in ({"identity": "x"}, {"started": "t1"}, {"restarts": 1}, {"image": "w"}, {"pending": ["released.json"]},
                  {"trust": {**self.D["trust"], "owner": "x"}}):
            with self.subTest(c):
                self.case("BAD", 1, **c)

    def test_request_limit_is_not_an_outage(self):
        self.p["registry-us"]["build"] = "HTTP 429"
        runs = [self.run_()[1] for _ in range(300)]
        self.assertEqual([i for i, r in enumerate(runs, 1) if r], [300])
        self.assertNotIn("BAD", runs[-1][0])

    def test_bad_after_two(self):
        self.case("BAD", 2, health=None, identity=None, trust=None)  # API silent
        self.case("BAD", 2, health="degraded")
        self.case("BAD", 2, disk_gb=15)
        self.case("BAD", 3, mem_mb=1800)
        self.case("BAD", 2, trust={**self.D["trust"], "owner": None})
        self.case("BAD", 2, trust={**self.D["trust"], "roots": [["r", "other"]]})  # equal counts
        for pub in ({"build": False}, {"build": "HTTP 502"}, {"build": "URLError"}, {"cert_days": 15}, {"cert_bad": "certificate has expired"}):
            with self.subTest(pub):
                self.case("BAD", 2, pub=pub)
        self.case("BAD", 2, node="canonical-1", pub={"name": "HTTP 502"})
        self.case("BAD", 2, node="canonical-1", pub={"open": [4243]})
        self.case("BAD", 2, node="canonical-1", build=False)

    def test_could_not_tell(self):
        self.case("COULD NOT TELL", 2, drop=("errors", "panics"))
        self.case("COULD NOT TELL", 2, drop=("mem_mb",))
        self.case("COULD NOT TELL", 2, health=None)
        self.case("COULD NOT TELL", 2, identity=None)
        self.case("COULD NOT TELL", 2, node="canonical-1", drop=("build",))

    def swap(self, value, level, first):
        keep, self.h["registry-us"] = self.h["registry-us"], value
        runs = [self.run_()[1] for _ in range(3)]
        mine = [[x for x in r if "registry-us" in x] for r in runs]
        self.assertEqual([len(r) for r in mine], [int(i == first) for i in range(1, 4)], runs)
        self.assertTrue(mine[first - 1][0].startswith(level), runs)
        self.h["registry-us"] = keep
        self.assertEqual(self.run_()[0], 0)

    def test_no_reading(self):
        self.swap({"container": "missing", "now": 1}, "BAD", 1)
        self.swap({"container": "docker-error", "now": 1}, "COULD NOT TELL", 2)
        self.swap({"failed": "ssh could not connect", "net": True}, "COULD NOT TELL", 2)

    def test_bad_then_unreachable_then_cleared(self):
        self.h["registry-us"]["restarts"] = 1
        self.assertEqual(len(self.run_()[1]), 1)
        good, self.h["registry-us"] = {**self.h["registry-us"], "restarts": 0}, {"failed": "x"}
        self.run_()
        self.h["registry-us"] = good
        self.assertTrue(any("restarts" in x and "CLEARED" in x for x in self.run_()[1]))

    def test_every_restart_is_told(self):
        n = []
        for r in (1, 1, 2, 2, 3):
            self.h["registry-us"]["restarts"] = r
            n.append(len(self.run_()[1]))
        self.assertEqual(n, [1, 0, 1, 0, 1])

    def test_error_burst_told_once_since_last_reading(self):
        self.h["registry-us"].update(errors=40, panics=1)
        self.assertEqual(len(self.run_()[1]), 2)
        self.h["registry-us"].update(errors=0, panics=0)
        self.assertEqual(self.run_(), (0, []))
        self.assertEqual(self.since["registry-us"], 1000)

    def test_error_stream_is_summed_hourly(self):
        real, clock, mails = time.time, [time.time()], 0
        ops_alert.time.time = lambda: clock[0]
        try:
            for i in range(144):  # one day, one ERROR line in every run
                self.h["registry-us"]["errors"] = 1
                told = self.run_()[1]
                mails += len(told)
                self.assertTrue(i or told, "the first one is told at once")
                clock[0] += 600
        finally:
            ops_alert.time.time = real
        self.assertEqual(mails, 24)

    def test_cut_off_answer_is_not_a_crash(self):
        m = load("serve-node-check")

        def cut(_url):
            raise m.http.client.IncompleteRead(b"")
        m.fetch = cut

        def refuse(*_a):
            raise OSError
        m.socket = type("S", (), {"create_connection": staticmethod(refuse)})
        self.assertEqual(m.public("canonical-1"), {"net": True, "name": "IncompleteRead", "open": []})
        self.assertEqual(m.public("registry-us"), {"build": "IncompleteRead", "net": True, "open": []})

    def test_laptop_offline_is_one_alert(self):
        keep = self.h, self.p
        self.h = {n: {"failed": "ssh", "net": True} for n in self.h}
        self.p = {n: {"build": "URLError", "net": True} for n in self.p}
        self.assertEqual([len(self.run_()[1]) for _ in range(3)], [0, 1, 0])
        self.h, self.p = keep
        self.assertEqual((self.run_()[0], len(self.told)), (0, 1))

    def test_accept_refuses(self):
        self.h["registry-us"]["identity"] = "x"
        self.assertRaises(SystemExit, self.accept)
        self.accept("--accept-identity")
        self.h["registry-us"]["running"] = False
        self.assertRaises(SystemExit, self.accept, "--accept-identity")

    def test_nothing_recorded(self):
        self.m.BASE.unlink()
        self.run_()
        self.assertTrue(all("COULD NOT TELL" in x for x in self.run_()[1]))


class Scoutdb(Base):
    F = {"peer_beat_age_s": 60, "senders": 1, "slots": [{"name": "s", "active": True, "wal_status": "reserved", "retained": 0}],
         "schema_md5": "a", "not_in_repset": [], "column_list_gaps": [], "exceptions_1h": 0}

    def judge(self, us=None, eu=None):
        m = load("scoutdb-check")
        facts = {"scoutdb_us": {**self.F, **(us or {})}, "scoutdb_eu": {**self.F, **(eu or {})}}
        return {k: v["status"] for k, v in m.judge(facts).items() if v["status"] != "ok"}

    def test_faults(self):
        self.assertEqual(self.judge(), {})
        self.assertEqual(self.judge(us={"error": "x"}), {"scoutdb_us reading": "unknown"})
        m = load("scoutdb-check")
        down = m.judge({"scoutdb_us": {"down": "x"}, "scoutdb_eu": self.F})
        self.assertEqual({k: v["status"] for k, v in down.items() if v["status"] != "ok"}, {"scoutdb_us database": "bad"})
        for c in ({"peer_beat_age_s": 9999}, {"peer_beat_age_s": None}, {"senders": 0}, {"not_in_repset": ["t"]}, {"column_list_gaps": ["t.c"]},
                  {"slots": []}, {"slots": [{"name": "s", "active": False, "wal_status": "lost", "retained": None}]}):
            with self.subTest(c):
                self.assertEqual(list(self.judge(eu=c).values()), ["bad"])
        self.assertEqual(self.judge(eu={"schema_md5": "b"}), {"schema": "bad"})

    def test_exceptions_are_events_since_the_last_reading(self):
        m, asked = load("scoutdb-check"), []
        n = {"scoutdb_us": 0, "scoutdb_eu": 0}

        def read(_q, node, _peer, since=None):
            asked.append(since)
            return {**self.F, "now": "2026-12-23 20:00:00+00", "exceptions_1h": n[node]}
        m.read = read
        told = []
        for count in (0, 3, 6, 0):
            n["scoutdb_us"] = count
            self.told.clear()
            m.main()
            told.append([x.split("[", 1)[1] for x in self.told])
        self.assertEqual([len(t) for t in told], [0, 1, 0, 0])
        self.assertIn("EVENT", told[1][0])
        self.assertEqual((asked[0], asked[-1]), (None, "2026-12-23 20:00:00+00"))
        self.assertEqual(ops_alert.read(ops_alert.STATE / "scoutdb.since.json", {})["scoutdb_us"]["waiting"], 6)


class Vault(Base):
    PRE = "ok: [vault-us] => \n  msg: 'vault-us: initialized=True, sealed={}'\n"

    def judge(self, out):
        f, event = load("vault-unseal-check").judge("vault-us", out)
        return f["status"], f["runs"], bool(event)

    def test_playbook_words(self):
        pre = self.PRE.format
        self.assertEqual(self.judge(pre(False)), ("ok", 2, False))
        self.assertEqual(self.judge(pre(True) + "  msg: Vault on vault-us is STILL sealed after applying 3 keys."), ("bad", 1, False))
        self.assertEqual(self.judge(pre(True) + "  msg: 'Vault on vault-us is unsealed (HA mode: active, cluster: x)'"), ("ok", 2, True))
        self.assertEqual(self.judge(pre(True)), ("bad", 1, False))
        # The playbook says "already unsealed" here, although the Vault gave no answer.
        self.assertEqual(self.judge("msg: 'vault-us: initialized=?, sealed=?'\nmsg: Vault on vault-us was already unsealed; runbook ran as a status check."), ("bad", 2, False))
        self.assertEqual(self.judge("msg: 'vault-us: initialized=False, sealed=True'"), ("bad", 1, False))
        self.assertEqual(self.judge("vault_unseal_keys is missing or has fewer than 3 entries."), ("bad", 1, False))
        for out in ("UNREACHABLE! => msg: Host key verification failed.", "UNREACHABLE!", "", "TimeoutExpired"):
            self.assertEqual(self.judge(out), ("unknown", 2, False))


if __name__ == "__main__":
    unittest.main()
