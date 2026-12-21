#!/usr/bin/env python3
"""RATE-LIMIT-1 (K5): the rate limits of the product nginx, checked on a REAL nginx (not by regular expressions in Python).

What runs: a container `nginx:1.27-alpine` (the version of the server, asserted below) loads the three real files of `nginx/conf.d`
together; a second container of the same image stands in for every service (auth, exam, diagnostic, content, frontend, landing) and
answers 200 on all of their ports. Two runs:

  1. TAGGED copy of the three files (the copy lives in the work dir, the real files are never touched; its `limit_req` lines are removed, the block facts are read from the original): every `location` gets a
     request header (`proxy_set_header`) or, for locations that do not proxy, an answer header with the number of the block. The stub
     returns it, so the test knows WHICH `location` answered, what limit zone / burst it declares and whether it keeps the `crit`
     error log. This is the check «every path lands in exactly the expected block».
  2. The files AS THEY ARE (mounted directly). Bursts of requests from one address on one connection pool: how many pass before the
     503 starts, against the formula  burst + 1 + floor(rate * T)  (T = the measured span of the burst, tolerance +-RL1_TOL (default 2), and at least one
     refusal; N = expected + 50 so that a limit that does not work cannot pass). Also: the four security headers on a passed
     request and on the 503 and 404 answers; the zones of stage and prod are separate; a flood of the cabinet does not touch the login.

Run:  python3 tests/nginx_real/check.py [-v]      (needs Docker; ~2 minutes; work files go to $RL1_WORK or ./.rl1-work)
Python 3.9 compatible (the dev machine); stdlib only.
"""
import atexit
import http.client
import math
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path

IMAGE = os.environ.get("RL1_NGINX_IMAGE", "nginx:1.27-alpine")
REPO = Path(__file__).resolve().parents[2]
CONF_DIR = REPO / "nginx" / "conf.d"
CONF_FILES = ("preview.conf", "staging-apex-landing.conf", "staging.conf")
WORK = Path(os.environ.get("RL1_WORK", str(REPO / ".rl1-work")))
RUN = uuid.uuid4().hex[:8]
TOL = int(os.environ.get("RL1_TOL", "2"))              # tolerance of a burst probe (± requests); CI on shared machines sets 5; "refusals > 0" is always required
QUIET = float(os.environ.get("RL1_QUIET", "3"))      # seconds of silence before a probe: the 150-request bucket refills in 3 s at 50 r/s

HOST_APP, HOST_STAGE, HOST_APEX = "app.algolab.me", "stage.algolab.me", "algolab.me"
STUB_NAMES = [f"algo-{stack}-{svc}" for stack in ("staging", "preview") for svc in ("frontend", "auth", "diagnostic", "exam", "content", "landing")]
STUB_NAMES.append("algo-preview-frontend-uz")             # UZ-INFRA: the second container of the screens (stage); the stub answers for it too
STUB_PORTS = (8000, 8002, 8003, 8004, 3000, 5000)
STUB_CONF = """worker_processes 1;
events { worker_connections 4096; }
http {
    access_log off;
    server {
        %s
        location / {
            add_header X-RL-Upstream $server_port always;
            add_header X-RL-Block $http_x_rl_block always;
            add_header X-RL-Uri $request_uri always;           # test stub only: the path and the query string the service received
            return 200 "ok\\n";
        }
    }
}
""" % "\n        ".join("listen %d;" % p for p in STUB_PORTS)

SECURITY_HEADERS = ("strict-transport-security", "x-content-type-options", "x-frame-options", "referrer-policy")
# What each host sends TODAY at server level (the package must not lose any of it). stage.algolab.me sends only two of the four:
# HSTS, nosniff and X-Frame-Options are missing there (found by this test on the unchanged files, RATE-LIMIT-1; not changed in this package).
REQUIRED_HEADERS = {
    "app.algolab.me": SECURITY_HEADERS, "algolab.me": SECURITY_HEADERS,
    "stage.algolab.me": ("referrer-policy", "x-robots-tag"),
}


# ── Docker ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def docker(*args, check=True, timeout=120):
    r = subprocess.run(("docker",) + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError("docker %s failed:\n%s" % (" ".join(args[:3]), r.stdout[-1500:]))
    return r.stdout


class Rig:
    """One stub container + one nginx container on a private network; `conf_dir` is mounted as /etc/nginx/conf.d."""

    def __init__(self, tag, conf_dir):
        self.net, self.stub, self.nginx = "rl1-net-%s-%s" % (RUN, tag), "rl1-stub-%s-%s" % (RUN, tag), "rl1-nginx-%s-%s" % (RUN, tag)
        self.dir = WORK / ("rig-" + tag)
        self.conf_dir = Path(conf_dir)
        self.port = None
        atexit.register(self.stop)

    def start(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        (self.dir / "certs").mkdir(parents=True)
        (self.dir / "alias-log").mkdir()
        (self.dir / "stub.conf").write_text(STUB_CONF)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-keyout", str(self.dir / "certs" / "privkey.pem"),
                        "-out", str(self.dir / "certs" / "fullchain.pem"), "-subj", "/CN=algolab.me"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        docker("network", "create", self.net)
        aliases = [x for n in STUB_NAMES for x in ("--network-alias", n)]
        docker("run", "-d", "--name", self.stub, "--network", self.net, *aliases, "-v", "%s:/etc/nginx/nginx.conf:ro" % (self.dir / "stub.conf"), IMAGE)
        docker("run", "-d", "--name", self.nginx, "--network", self.net, "-p", "127.0.0.1::443",
               "-v", "%s:/etc/nginx/conf.d:ro" % self.conf_dir, "-v", "%s:/etc/letsencrypt/live/algolab.me:ro" % (self.dir / "certs"),
               "-v", "%s:/var/log/nginx-alias" % (self.dir / "alias-log"), IMAGE)
        out = docker("port", self.nginx, "443/tcp").strip().splitlines()[0]
        self.port = int(out.rsplit(":", 1)[1])
        deadline = time.time() + 40
        while time.time() < deadline:
            try:
                st, _, _ = Client(self.port).get(HOST_STAGE, "/")
                if st == 200:
                    return self
            except Exception:
                pass
            time.sleep(0.5)
        raise RuntimeError("nginx did not come up:\n" + docker("logs", self.nginx, check=False)[-1500:])

    def version(self):
        return docker("exec", self.nginx, "nginx", "-v").strip()

    def test_config(self):
        return docker("exec", self.nginx, "nginx", "-t")

    def stop(self):
        for c in (self.nginx, self.stub):
            subprocess.run(["docker", "rm", "-f", c], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "network", "rm", self.net], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ── HTTP client ────────────────────────────────────────────────────────────────────────────────────────────────────────
class Burst:
    def __init__(self, results, span):
        self.statuses = [s for s, _ in results]
        self.span = span
        self.first = {}
        for s, h in results:
            self.first.setdefault(s, h)

    def count(self, status):
        return sum(1 for s in self.statuses if s == status)


class Client:
    def __init__(self, port):
        self.port = port
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE

    def conn(self):
        return http.client.HTTPSConnection("127.0.0.1", self.port, context=self.ctx, timeout=30)

    @staticmethod
    def _do(conn, host, path, method="GET", cookie=None):
        conn.request(method, path, headers=dict({"Host": host}, **({"Cookie": cookie} if cookie else {})))
        r = conn.getresponse()
        r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}

    def get(self, host, path, method="GET", cookie=None):
        conn = self.conn()
        try:
            st, hd = self._do(conn, host, path, method, cookie)
            return st, hd, None
        finally:
            conn.close()

    def burst(self, host, path, n, threads=16):
        """n requests as fast as possible over `threads` already open connections; T = the span of the send times."""
        conns = [self.conn() for _ in range(threads)]
        for c in conns:
            self._do(c, host, "/")                                   # the TLS handshake is paid before the clock starts (`/` is the unlimited frontend)
        barrier, lock, out, sent = threading.Barrier(threads), threading.Lock(), [], []
        shares = [n // threads + (1 if i < n % threads else 0) for i in range(threads)]

        def work(i):
            barrier.wait()
            mine = []
            for _ in range(shares[i]):
                t = time.perf_counter()
                st, hd = self._do(conns[i], host, path)
                mine.append((t, st, hd))
            with lock:
                out.extend(mine)

        ts = [threading.Thread(target=work, args=(i,)) for i in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        for c in conns:
            c.close()
        sends = [t for t, _, _ in out]
        return Burst([(st, hd) for _, st, hd in out], max(sends) - min(sends))


# ── the tagged copy ────────────────────────────────────────────────────────────────────────────────────────────────────
LOCATION = re.compile(r"^(\s*)location\s+(?:(\^~|~\*|~|=)\s+)?(\S+)\s*\{\s*$")


def tag_conf(text, fname, registry):
    """Insert into every `location` an identifying header; `registry[id]` keeps what the block declares (read from the block itself)."""
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):
        if re.match(r"^\s*limit_req\s", lines[i]):
            i += 1                                      # the facts are read from the original block below; the tagged copy itself is not limited (the probe asks 150+ paths)
            continue
        out.append(lines[i])
        m = LOCATION.match(lines[i])
        if m:
            depth, j, body = 1, i + 1, []
            while depth > 0:
                code = lines[j].split("#")[0]
                depth += code.count("{") - code.count("}")
                body.append(code)
                j += 1
            blob = "\n".join(body)
            lim = re.search(r"limit_req\s+zone=(\w+)\s+burst=(\d+)", blob)
            body_limit = re.search(r"client_max_body_size\s+(\S+);", blob)
            registry.append({
                "file": fname, "modifier": m.group(2) or "", "pattern": m.group(3),
                "zone": lim.group(1) if lim else None, "burst": int(lim.group(2)) if lim else None,
                "crit": bool(re.search(r"error_log\s+\S+\s+crit\s*;", blob)),
                "body_limit": body_limit.group(1) if body_limit else None,
                "closed": bool(re.search(r"return\s+404\s*;", blob)),
            })
            ident = len(registry) - 1
            if "proxy_pass" in blob:
                out.append('%s    proxy_set_header X-RL-Block "%d";' % (m.group(1), ident))
            else:
                out.append('%s    add_header X-RL-Block "%d" always;' % (m.group(1), ident))
        i += 1
    return "\n".join(out)


def make_tagged_dir(path):
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    registry = []
    for name in CONF_FILES:
        (path / name).write_text(tag_conf((CONF_DIR / name).read_text(encoding="utf-8"), name, registry), encoding="utf-8")
    return registry


# ── what each path must meet (the semantics, not the text of the files) ────────────────────────────────────────────────
U = "6f1c2a3e-1111-4222-8333-944455556666"
A = "/api/v1/auth/"
STRICT_WORDS = ("/api/v1/auth/login", "/api/v1/auth/login/", "//api/v1/auth/login", "/api/v1/auth/password/forgot", "/api/v1/auth/apply")
HEAVY = (
    A + "org/payroll/months/2026-11/export.xlsx", A + "org/payroll/sheets/%s/export.xlsx" % U,
    A + "org/import/template", A + "org/import/preview", A + "org/import/commit",
    A + "org/opening-balances/batch", A + "org/opening-balances/batch/preview", A + "org/opening-balances/import/preview", A + "org/opening-balances/export",
    A + "org/payments/journal/export", A + "org/memberships/%s/statement/export" % U,
    A + "org/groups/%s/attendance/reconcile" % U, A + "org/groups/%s/attendance/reconcile/cancel" % U, A + "org/days-off/%s/apply" % U,
)
TOKENS = (A + "password-links/abc", A + "invite/abc", A + "invite/accept", A + "email-change/abc",
          A + "diagnostic/abc/x/y", A + "diagnostic/", A + "diagnostic/abc/confirm/x")          # R1-A I1: deeper or shorter than the two routes of the entrance stay on the strict token block
DIAG_ENTRY = (A + "diagnostic/abc", A + "diagnostic/abc/", A + "diagnostic/abc/confirm", A + "diagnostic/abc/confirm/")   # R1-A I1: the entrance of a diagnostic (view of a code, confirm)
CABINET = (
    A + "me", A + "refresh", A + "logout", A + "org", A + "org/stats", A + "org/members", A + "org/students", A + "org/students/%s/profile" % U,
    A + "org/groups", A + "org/groups/%s/attendance" % U, A + "org/schedule", A + "org/schedule/occurrences", A + "org/teacher/dashboard/summary",
    A + "org/invitations", A + "org/invitations/%s/resend" % U, A + "org/members/%s/email-change" % U, A + "org/members/%s/password-link" % U,
    A + "support/tickets", A + "support/tickets/%s/messages" % U, A + "support/unread", A + "org/payroll/months/2026-11", A + "org/payments/journal",
    A + "org/memberships/%s/statement" % U, A + "org/opening-balances/summary", A + "loginx", A + "login/x",
    A + "public",                                                        # without the slash it is NOT the closed prefix: the cabinet block passes it on (the service has no such route -> 404); pinned as it is
    A + "org/opening-balances", A + "org/days-off", A + "org/import",                      # the neighbours of the heavy paths stay in the cabinet class
)
CLOSED = (A + "public/groups/%s/verify-student" % U, A + "public/", "/api/v1/organizations/x", "/api/v1/groups/x", "/api/v1/students/x", "/api/v1/platform/orgs")
OPEN_PORTS = (  # no limit_req on the way (exams and diagnostics were never under the limit and stay outside)
    ("/api/v1/exams/x", 8003), ("/api/v1/exam", 8003), ("/api/v1/exams/by-code/ABC/start", 8003), ("/api/v1/textbooks", 8003), ("/api/v1/admin/x", 8003),
    ("/api/v1/students/%s/exam-history" % U, 8003), ("/api/v1/diagnostic/x", 8002), ("/api/v1/analytics/x", 8002),
)


class Facts:
    """Per host: the names of the zones that count as the strict class / the cabinet class."""
    def __init__(self, host, strict, cabinet, diag=None):
        self.host, self.strict, self.cabinet, self.diag = host, strict, cabinet, diag      # diag: the zone of the entrance (None on the apex alias: it stays on the strict token block)


HOSTS = (Facts(HOST_APP, "auth", "cabinet", "diag_entry"), Facts(HOST_STAGE, "preview_auth", "preview_cabinet", "preview_diag_entry"), Facts(HOST_APEX, "auth", "cabinet"))


class Identity(unittest.TestCase):
    """Every path of the inventory is answered by exactly the block the package intends (tagged copy, real nginx)."""

    @classmethod
    def setUpClass(cls):
        cls.registry = make_tagged_dir(WORK / "tagged-conf")
        cls.rig = Rig("tag", WORK / "tagged-conf").start()
        cls.client = Client(cls.rig.port)

    @classmethod
    def tearDownClass(cls):
        cls.rig.stop()
        print("IDENTITY %d (host, path) pairs matched against their expected block" % cls.checked, file=sys.stderr)

    def test_00_version_and_config(self):
        self.assertIn("nginx/1.27.", self.rig.version())
        self.assertIn("successful", self.rig.test_config())

    QUERY = "?q=1&s=%2Fa%20b"

    def ask(self, host, path):
        status, headers, _ = self.client.get(host, path + self.QUERY)
        block = headers.get("x-rl-block")
        self.assertIsNotNone(block, "%s %s: no block tag (status %s)" % (host, path, status))
        if "x-rl-upstream" in headers:                          # proxied: the service must get the same path and query string
            self.assertEqual(headers.get("x-rl-uri"), path + self.QUERY, "%s %s: the service received another path" % (host, path))
        return status, self.registry[int(block)], headers

    checked = 0

    def expect(self, f, path, kind):
        Identity.checked += 1
        status, b, h = self.ask(f.host, path)
        where = "%s %s -> block `%s %s` of %s (zone=%s burst=%s crit=%s)" % (f.host, path, b["modifier"], b["pattern"], b["file"], b["zone"], b["burst"], b["crit"])
        if kind == "closed":
            self.assertEqual(status, 404, where)
            self.assertTrue(b["closed"], where)
            return
        self.assertEqual(status, 200, where)
        self.assertFalse(b["closed"], where)
        if kind in ("strict", "strict_crit", "strict_attach"):
            self.assertEqual((b["zone"], b["burst"]), (f.strict, 20), where)
            self.assertEqual(b["crit"], kind == "strict_crit", where)              # the login block keeps the failures of the limit visible in error.log (R2-6)
            if kind == "strict_attach":
                self.assertEqual(b["body_limit"], "3m", where)
        elif kind == "diag":
            self.assertEqual((b["zone"], b["burst"]), (f.diag, 300), where)
            self.assertTrue(b["crit"], where)                                         # the code is in the path: no request line in error.log
            self.assertEqual(b["pattern"], r"^/api/v1/auth/diagnostic/[^/]+(/confirm)?/?$", where)
        elif kind == "cabinet":
            self.assertEqual((b["zone"], b["burst"]), (f.cabinet, 150), where)
            self.assertFalse(b["crit"], where)
        elif kind == "open":
            self.assertIsNone(b["zone"], where)
        else:
            self.fail(kind)

    def test_strict_class(self):
        for f in HOSTS:
            for p in STRICT_WORDS:
                with self.subTest(host=f.host, path=p):
                    self.expect(f, p, "strict")
            for p in HEAVY:
                with self.subTest(host=f.host, path=p):
                    self.expect(f, p, "strict")
            for p in TOKENS:
                with self.subTest(host=f.host, path=p):
                    self.expect(f, p, "strict_crit")
            for p in DIAG_ENTRY:
                with self.subTest(host=f.host, path=p):
                    self.expect(f, p, "diag" if f.diag else "strict_crit")
            with self.subTest(host=f.host, path="attachments"):
                self.expect(f, A + "support/tickets/%s/attachments" % U, "strict_attach")
            with self.subTest(host=f.host, path="public demo form"):
                self.expect(f, "/api/v1/public/demo-requests", "strict")

    def test_cabinet_class(self):
        for f in HOSTS:
            for p in CABINET:
                with self.subTest(host=f.host, path=p):
                    self.expect(f, p, "cabinet")

    def test_dead_prefixes_and_internal_paths_are_closed(self):
        for f in HOSTS:
            for p in CLOSED:
                with self.subTest(host=f.host, path=p):
                    self.expect(f, p, "closed")

    def test_exams_and_diagnostics_stay_outside_the_limit_and_go_to_their_service(self):
        for f in HOSTS:
            if f.host == HOST_APEX:
                continue                       # the apex carries the same API only as a transitional alias; its exam paths are checked below
            for p, port in OPEN_PORTS:
                with self.subTest(host=f.host, path=p):
                    status, b, h = self.ask(f.host, p)
                    self.assertEqual((status, h.get("x-rl-upstream")), (200, str(port)), "%s %s" % (f.host, p))
                    self.assertIsNone(b["zone"], "%s %s is limited by `%s`" % (f.host, p, b["pattern"]))

    def test_the_apex_alias_keeps_the_exam_paths_open(self):
        for p, port in OPEN_PORTS:
            with self.subTest(path=p):
                status, b, h = self.ask(HOST_APEX, p)
                self.assertEqual((status, h.get("x-rl-upstream")), (200, str(port)))
                self.assertIsNone(b["zone"])

    def test_auth_paths_go_to_the_auth_service(self):
        for f in HOSTS:
            for p in (A + "login", A + "me", A + "org/payroll/months/2026-11/export.xlsx", A + "invite/abc"):
                with self.subTest(host=f.host, path=p):
                    status, b, h = self.ask(f.host, p)
                    self.assertEqual(h.get("x-rl-upstream"), "8000", "%s %s" % (f.host, p))

    def test_the_exam_history_regex_wins_over_the_closed_students_prefix(self):
        for f in HOSTS:
            status, b, h = self.ask(f.host, "/api/v1/students/%s/exam-history" % U)
            self.assertEqual((status, h.get("x-rl-upstream"), b["modifier"]), (200, "8003", "~"))

    def test_the_cookie_of_the_language_changes_nothing_but_the_container_of_the_screens(self):
        """UZ-INFRA: with `algo_lang=uz` every path of the inventory lands in the SAME block as without it (the cookie is read only by the three blocks of the screens,
        and they proxy to the screens port); the host of production ignores the cookie."""
        paths = [(A + "me", 8000), (A + "login", 8000), (A + "diagnostic/abc", 8000), ("/api/v1/exams/x", 8003), ("/api/v1/diagnostic/x", 8002),
                 ("/", 3000), ("/e/ABC", 3000), ("/d/ABC", 3000), ("/_next/static/chunks/a.js", 3000), ("/login", 3000)]
        for host in (HOST_STAGE, HOST_APP):
            for path, port in paths:
                plain = self.client.get(host, path)
                uz = self.client.get(host, path, cookie="algo_lang=uz")
                self.assertEqual((plain[0], plain[1].get("x-rl-block"), plain[1].get("x-rl-upstream")), (uz[0], uz[1].get("x-rl-block"), uz[1].get("x-rl-upstream")), "%s %s" % (host, path))
                self.assertEqual(uz[1].get("x-rl-upstream"), str(port), "%s %s" % (host, path))
        for path in ("/", "/e/ABC", "/_next/static/chunks/a.js"):                  # the blocks that choose the container are the same three on stage
            self.assertEqual(self.registry[int(self.client.get(HOST_STAGE, path, cookie="algo_lang=uz")[1]["x-rl-block"])]["zone"], None)

    def test_the_support_attachment_block_is_not_taken_over_by_the_new_login_expression(self):
        for f in HOSTS:
            status, b, h = self.ask(f.host, A + "support/tickets/%s/attachments" % U)
            self.assertEqual(b["body_limit"], "3m", f.host)


class Limits(unittest.TestCase):
    """The real counts (files as they are): bursts from one address."""

    @classmethod
    def setUpClass(cls):
        cls.rig = Rig("plain", CONF_DIR).start()
        cls.client = Client(cls.rig.port)

    @classmethod
    def tearDownClass(cls):
        cls.rig.stop()

    def probe(self, host, path, rate, burst, n=None, headers=True, refused=503):
        """Quiet, then a burst; the number that passed must meet burst + 1 + floor(rate * T) within +-2, and there must be refusals."""
        time.sleep(QUIET)
        expected_at = lambda t: burst + 1 + int(math.floor(rate * t))
        n = n or expected_at(1.0) + 50 + (burst if burst > 100 else 0)
        b = self.client.burst(host, path, n)
        ok, bad = b.count(200), b.count(refused)
        expected = expected_at(b.span)
        where = "%s %s: %d sent in %.3f s, %d passed, %d refused (%d), expected %d +-%d (= %d + 1 + floor(%d * %.3f))" % (host, path, n, b.span, ok, bad, refused, expected, TOL, burst, rate, b.span)
        print("PROBE " + where, file=sys.stderr)
        self.assertEqual(ok + bad, n, "other statuses: " + where + " %r" % sorted(set(b.statuses)))
        self.assertGreater(bad, 0, where)
        self.assertLessEqual(abs(ok - expected), TOL, where)
        if headers:
            for status in (200, refused):
                got = b.first[status]
                for name in REQUIRED_HEADERS[host]:
                    self.assertIn(name, got, "%s: no %s on a %d answer" % (where, name, status))
        return b

    def test_01_login_strict_on_prod(self):
        self.probe(HOST_APP, A + "login", 10, 20)

    def test_02_login_strict_on_stage(self):
        self.probe(HOST_STAGE, A + "login", 10, 20)

    def test_03_cabinet_on_prod(self):
        self.probe(HOST_APP, A + "me", 50, 150)

    def test_04_cabinet_on_stage(self):
        self.probe(HOST_STAGE, A + "me", 50, 150)

    def test_05_cabinet_on_the_apex_alias(self):
        self.probe(HOST_APEX, A + "org/schedule", 50, 150)

    def test_06_a_heavy_export_stays_strict(self):
        self.probe(HOST_APP, A + "org/payroll/months/2026-11/export.xlsx", 10, 20)
        self.probe(HOST_STAGE, A + "org/payroll/months/2026-11/export.xlsx", 10, 20)

    def test_07_forgot_password_and_a_code_page_stay_strict(self):
        self.probe(HOST_APP, A + "password/forgot", 10, 20, headers=False)
        self.probe(HOST_APP, A + "invite/abc", 10, 20, headers=False)

    def test_07b_the_diagnostic_entrance_has_its_own_roomy_zone_and_a_429_with_retry_after(self):
        """R1-A I1: 50 r/s, reserve 300 (301 at once); the refusal is a 429 with `Retry-After: 2` and the security headers of the server; the strict zone is a different counter."""
        for host in (HOST_APP, HOST_STAGE):
            b = self.probe(host, A + "diagnostic/ABCDEFGH", 50, 300, refused=429)
            self.assertEqual(b.first[429].get("retry-after"), "2", host)
            self.assertNotIn("retry-after", b.first[200], host)
            self.assertEqual(self.client.get(host, A + "login")[0], 200, "%s: a flood of the entrance reached the strict zone of the sign-in" % host)

    def test_07c_the_apex_alias_keeps_the_diagnostic_paths_on_the_strict_zone(self):
        self.probe(HOST_APEX, A + "diagnostic/ABCDEFGH", 10, 20, headers=False)

    def test_08_exams_stay_outside_the_limit(self):
        time.sleep(QUIET)
        b = self.client.burst(HOST_APP, "/api/v1/exams/x", 300)
        self.assertEqual(b.count(200), 300, "exam path was limited: %r" % sorted(set(b.statuses)))

    def test_09_zones_are_separate_stage_prod_and_login_cabinet(self):
        time.sleep(QUIET)
        self.client.burst(HOST_STAGE, A + "me", 300)                      # stage cabinet is empty now
        self.assertEqual(self.client.get(HOST_APP, A + "me")[0], 200, "the prod cabinet shares a counter with the stage")
        self.assertEqual(self.client.get(HOST_STAGE, A + "login")[0], 200, "a flood of the cabinet reached the login of the same address")
        time.sleep(QUIET)
        self.client.burst(HOST_APP, A + "login", 80)                      # prod login is empty now
        self.assertEqual(self.client.get(HOST_APP, A + "me")[0], 200, "a flood of the login reached the cabinet")
        self.assertEqual(self.client.get(HOST_STAGE, A + "login")[0], 200, "the prod login shares a counter with the stage")

    def test_10_closed_paths_answer_404_with_the_security_headers(self):
        for host in (HOST_APP, HOST_STAGE):
            for p in ("/api/v1/organizations/x", "/api/v1/groups/x", "/api/v1/students/x", A + "public/groups/g/verify-student"):
                st, hd, _ = self.client.get(host, p)
                self.assertEqual(st, 404, "%s %s" % (host, p))
                for name in REQUIRED_HEADERS[host]:
                    self.assertIn(name, hd, "%s %s: no %s on the 404" % (host, p, name))

    def test_11_the_closed_prefixes_are_not_a_free_door_to_the_auth_service(self):
        time.sleep(QUIET)
        b = self.client.burst(HOST_APP, "/api/v1/organizations/x", 200)
        self.assertEqual(set(b.statuses), {404}, "a closed prefix reached something: %r" % sorted(set(b.statuses)))


if __name__ == "__main__":
    unittest.main(verbosity=2 if "-v" in sys.argv else 1, argv=[a for a in sys.argv if a != "-v"])
