#!/usr/bin/env python3
"""R1-A (ALGO-74) part И: the probe of nginx/conf.d on a real nginx 1.27 with stubs instead of the services. See nginx_probe.sh for the use.
Python 3.9, standard library only. Every check prints «expectation -> fact»; exit code 1 if any check fails."""
import gzip
import http.client
import json
import math
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
IMAGE = os.environ.get("PROBE_IMAGE", "nginx:1.27-alpine")
TOL = int(os.environ.get("PROBE_TOL", "2"))
BASE_REF = os.environ.get("PROBE_BASE_REF", "origin/CEO")
CONF_DIR = Path(os.environ.get("PROBE_CONF_DIR", str(REPO / "nginx" / "conf.d")))
WORK = Path(os.environ.get("PROBE_WORK", str(REPO.parent / "artifacts" / "money1-stage" / ".cache" / "r1-infra" / "probe")))
NGINX, STUB, NET = "r1i-nginx", "r1i-stub", "r1i-net"
STUB_UZ, DEAD_UZ, FILLER = "r1i-stub-uz", "r1i-uzdead", "r1i-filler"          # UZ-INFRA: the Uzbek container of the screens, a «present but not listening» one, an IP holder
UZ_NAME = "algo-preview-frontend-uz"
FILES = ("preview.conf", "staging-apex-landing.conf", "staging.conf")

APP, STAGE, APEX, CONSOLE, CONSOLE_STAGE = "app.algolab.me", "stage.algolab.me", "algolab.me", "console.algolab.me", "console.stage.algolab.me"
SEC4 = ("strict-transport-security", "x-content-type-options", "x-frame-options", "referrer-policy")
# what each host sends at the server level TODAY (the package must not lose any of it, in ANY answer); stage sends only two of the four (known, not changed here)
SEC = {APP: SEC4, APEX: SEC4, STAGE: ("referrer-policy", "x-robots-tag")}
CODE, CODE2 = "ABCDEFGH", "XXXXXXXX"          # test codes; they must never reach a log

results = []


def say(ok, label, expect, fact):
    results.append(ok)
    print("[%s] %s\n      ожидание: %s\n      факт:     %s" % ("да " if ok else "НЕТ", label, expect, fact), flush=True)


def check(label, expect, fact, ok):
    say(bool(ok), label, expect, fact)
    return bool(ok)


# ── Docker ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def docker(*args, check_rc=True, timeout=180):
    r = subprocess.run(("docker",) + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=timeout)
    if check_rc and r.returncode != 0:
        raise RuntimeError("docker %s failed:\n%s" % (" ".join(args[:3]), r.stdout[-2000:]))
    return r.stdout


def cleanup():
    for c in (NGINX, STUB, STUB_UZ, DEAD_UZ, FILLER):
        subprocess.run(["docker", "rm", "-f", c], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["docker", "network", "rm", NET], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ── the stub of all services ───────────────────────────────────────────────────────────────────────────────────────────
PORTS = (8000, 8002, 8003, 8004, 3000, 5000)
NAMES = ["algo-%s-%s" % (s, v) for s in ("staging", "preview") for v in ("frontend", "auth", "diagnostic", "exam", "content", "landing")]
H = ('add_header X-Stub-Who ru always; add_header X-Seen-Request-ID $http_x_request_id always; add_header X-Stub-Rid $request_id always; '
     'add_header X-Stub-Port $server_port always; add_header X-Stub-Uri $request_uri always;')


def stub_conf():
    listens = "\n        ".join("listen %d;" % p for p in PORTS)
    return """worker_processes 2;
events { worker_connections 4096; }
http {
    access_log off;
    client_max_body_size 10m;
    default_type text/plain;
    server {
        %s
        root /stub;
        location = /api/v1/auth/org/schedule { default_type application/json; add_header Set-Cookie "sid=probe; Path=/; HttpOnly" always; %s try_files /big.json =404; }
        location = /api/v1/auth/org/small    { default_type application/json; %s try_files /small.json =404; }
        location = /api/v1/auth/org/report.pdf { default_type application/pdf; %s try_files /big.pdf =404; }
        location = /pre-gz.js { default_type application/javascript; add_header Content-Encoding gzip always; %s try_files /pre.bin =404; }
        location ~ /diagnostic/LONGWAIT { add_header Retry-After 60 always; %s return 429 "slow down\\n"; }
        location = /_next/static/chunks/uzonly.js { %s return 404 "ru has no such file\\n"; }
        location = /app500 { %s return 500 "app 500 ru\\n"; }
        location = /app502 { %s return 502 "app 502 ru\\n"; }
        location ^~ /_next/static/missing/ { %s return 404 "no such file\\n"; }
        location ^~ /_next/static/ { add_header Cache-Control "public, max-age=31536000, immutable" always; %s return 200 "static host=$host uri=$uri\\n"; }
        location ^~ /_next/ { add_header Cache-Control "public, max-age=31536000, immutable" always; %s return 200 "next host=$host uri=$uri\\n"; }
        location / { %s return 200 "ok host=$host method=$request_method\\n"; }
    }
}
""" % (listens, H, H, H, H, H, H, H, H, H, H, H, H)


def stub_uz_conf():
    """UZ-INFRA: the Uzbek container of the screens: answers on 3000 only and says `uz` in every answer."""
    hh = H.replace("X-Stub-Who ru", "X-Stub-Who uz")
    return """worker_processes 1;
events { worker_connections 1024; }
http {
    access_log off;
    default_type text/plain;
    client_max_body_size 10m;
    server {
        listen 3000;
        location = /_next/static/chunks/ruonly.js { %s return 404 "uz has no such file\\n"; }
        location = /app500 { %s return 500 "app 500 uz\\n"; }
        location = /app502 { %s return 502 "app 502 uz\\n"; }
        location ^~ /_next/static/missing/ { %s return 404 "no such file\\n"; }
        location ^~ /_next/static/ { add_header Cache-Control "public, max-age=31536000, immutable" always; %s return 200 "uz-static host=$host uri=$uri\\n"; }
        location / { %s return 200 "uz-ok host=$host method=$request_method\\n"; }
    }
}
""" % (hh, hh, hh, hh, hh, hh)


# ── HTTP client ────────────────────────────────────────────────────────────────────────────────────────────────────────
class Resp:
    def __init__(self, status, headers, body):
        self.status, self.raw, self.body = status, headers, body
        self.h = {}
        for k, v in headers:
            self.h.setdefault(k.lower(), []).append(v)

    def one(self, name):
        v = self.h.get(name.lower())
        return v[0] if v else None

    def count(self, name):
        return len(self.h.get(name.lower(), []))


class Client:
    def __init__(self, port, verify=False):
        self.port = port
        self.ctx = ssl.create_default_context()
        if not verify:
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    def conn(self):
        return http.client.HTTPSConnection(self.addr or "127.0.0.1", self.port, context=self.ctx, timeout=30)

    addr = None

    @staticmethod
    def _do(conn, host, path, method="GET", headers=None):
        hd = {"Host": host}
        hd.update(headers or {})
        conn.request(method, path, headers=hd, body=(b"{}" if method == "POST" else None))
        r = conn.getresponse()
        body = r.read()
        return Resp(r.status, r.getheaders(), body)

    def req(self, host, path, method="GET", headers=None):
        c = self.conn()
        try:
            return self._do(c, host, path, method, headers)
        finally:
            c.close()

    def burst(self, host, path, n, method="GET", threads=16):
        """n requests as fast as possible over `threads` open TLS connections; returns (list of Resp, span of the send times)."""
        conns = [self.conn() for _ in range(threads)]
        for c in conns:
            self._do(c, host, "/")                                 # TLS handshake paid before the clock starts (`/` is unlimited)
        barrier, lock, out = threading.Barrier(threads), threading.Lock(), []
        shares = [n // threads + (1 if i < n % threads else 0) for i in range(threads)]

        def work(i):
            barrier.wait()
            mine = []
            for _ in range(shares[i]):
                t = time.perf_counter()
                r = self._do(conns[i], host, path, method)
                mine.append((t, r))
            with lock:
                out.extend(mine)

        ts = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(120)
        for c in conns:
            c.close()
        sends = [t for t, _ in out]
        return [r for _, r in out], (max(sends) - min(sends))


def quiet(sec):
    time.sleep(sec)


def tally(resps):
    d = {}
    for r in resps:
        d[r.status] = d.get(r.status, 0) + 1
    return d


def has_headers(resp, names):
    return [n for n in names if n not in resp.h]


# ── rig ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def git_show_base(dest):
    """the three files of BASE_REF (the version on the server now) into `dest`; False when git or the ref is not available."""
    if BASE_REF.lower() == "none":
        return False
    dest.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        r = subprocess.run(["git", "-C", str(REPO), "show", "%s:nginx/conf.d/%s" % (BASE_REF, f)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if r.returncode != 0:
            return False
        (dest / f).write_bytes(r.stdout)
    return True


def copy_files(src, dst, names=FILES):
    dst.mkdir(parents=True, exist_ok=True)
    for f in FILES:                                           # remove what is not wanted (a directory is reused between steps)
        if f not in names and (dst / f).exists():
            (dst / f).unlink()
    for f in names:
        shutil.copyfile(str(src / f), str(dst / f))


def start_rig():
    shutil.rmtree(str(WORK), ignore_errors=True)
    (WORK / "certs").mkdir(parents=True)
    (WORK / "stub").mkdir()
    (WORK / "alias-log").mkdir()
    (WORK / "stub.conf").write_text(stub_conf())
    (WORK / "stub-uz.conf").write_text(stub_uz_conf())
    big = json.dumps({"items": [{"id": i, "name": "row-%d" % i, "note": "x" * 20} for i in range(200)]})
    (WORK / "stub" / "big.json").write_text(big)
    (WORK / "stub" / "small.json").write_text('{"ok":true}')
    (WORK / "stub" / "big.pdf").write_bytes(b"%PDF-1.4\n" + b"A" * 5000)
    (WORK / "stub" / "pre.bin").write_bytes(b"B" * 3000)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-keyout", str(WORK / "certs" / "privkey.pem"),
                    "-out", str(WORK / "certs" / "fullchain.pem"), "-subj", "/CN=algolab.me"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cleanup()
    docker("network", "create", NET)
    aliases = [x for n in NAMES for x in ("--network-alias", n)]
    docker("run", "-d", "--name", STUB, "--network", NET, *aliases, "-v", "%s:/etc/nginx/nginx.conf:ro" % (WORK / "stub.conf"),
           "-v", "%s:/stub:ro" % (WORK / "stub"), IMAGE)
    start_uz()


def start_uz():
    docker("run", "-d", "--name", STUB_UZ, "--network", NET, "--network-alias", UZ_NAME, "-v", "%s:/etc/nginx/nginx.conf:ro" % (WORK / "stub-uz.conf"), IMAGE)


def stop_uz():
    for c in (STUB_UZ, DEAD_UZ):
        docker("rm", "-f", c, check_rc=False)


def nginx_t(conf_dir, label):
    """`nginx -t` of a set of files in a one-shot container on the same network (the upstream names of staging.conf must resolve)."""
    r = subprocess.run(["docker", "run", "--rm", "--name", NGINX + "-t", "--network", NET, "-v", "%s:/etc/nginx/conf.d:ro" % conf_dir,
                        "-v", "%s:/etc/letsencrypt/live/algolab.me:ro" % (WORK / "certs"),
                        "-v", "%s:/var/log/nginx-alias" % (WORK / "alias-log"), IMAGE, "nginx", "-t"],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=120)
    out = r.stdout.strip().replace("\n", " | ")
    return check("nginx -t: " + label, "«syntax is ok» и «test is successful», код 0", "код %d: %s" % (r.returncode, out[-170:]),
                 r.returncode == 0 and "test is successful" in out and "[emerg]" not in out)


def start_nginx(conf_dir):
    docker("run", "-d", "--name", NGINX, "--network", NET, "-p", "127.0.0.1::443", "-v", "%s:/etc/nginx/conf.d:ro" % conf_dir,
           "-v", "%s:/etc/letsencrypt/live/algolab.me:ro" % (WORK / "certs"), "-v", "%s:/var/log/nginx-alias" % (WORK / "alias-log"), IMAGE)
    port = int(docker("port", NGINX, "443/tcp").strip().splitlines()[0].rsplit(":", 1)[1])
    cl = Client(port)
    deadline = time.time() + 40
    while time.time() < deadline:
        try:
            if cl.req(STAGE, "/").status == 200:
                return cl
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("nginx did not come up:\n" + docker("logs", NGINX, check_rc=False)[-1500:])


def logs():
    return docker("logs", NGINX, check_rc=False, timeout=60)


# ── checks ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def strict_burst(cl, host, path, label, n=30):
    quiet(3.5)
    rs, span = cl.burst(host, path, n)
    t = tally(rs)
    ok_n, bad = t.get(200, 0), t.get(503, 0)
    upper = 21 + int(math.floor(10 * span)) + TOL
    check("строгая зона цела: " + label, "из %d разом пропущено 21..%d (21 + 10·T, T=%.3f с), остальные 503 без Retry-After" % (n, upper, span),
          "пропущено %d, 503: %d, прочее: %s, Retry-After у отказов: %s" % (ok_n, bad, {k: v for k, v in t.items() if k not in (200, 503)},
                                                                            sorted({r.one("retry-after") for r in rs if r.status == 503}, key=str)),
          21 <= ok_n <= upper and ok_n + bad == n and bad >= 1 and not any(r.one("retry-after") for r in rs if r.status == 503))


def run_floods(cl):
    for host in (APP, STAGE):
        print("\n── зона входа в диагностику, хост %s ──" % host, flush=True)
        path = "/api/v1/auth/diagnostic/" + CODE
        sec = SEC[host]
        quiet(8)
        base = cl.req(host, "/api/v1/auth/me")
        rs, span = cl.burst(host, path, 300)
        t = tally(rs)
        check("300 просмотров кода разом — отказов нет", "300 из 300 = 200, ни одного 429/503", "статусы %s за %.3f с" % (t, span), t == {200: 300})
        quiet(8)
        rs, span = cl.burst(host, path, 400)
        t = tally(rs)
        ok_n, bad = t.get(200, 0), t.get(429, 0)
        upper = 301 + int(math.floor(50 * span)) + TOL
        check("сверх запаса — 429 (предел 301 + 50·T)", "из 400 разом: 301..%d пропущено (T=%.3f с), остальное 429, других кодов нет" % (upper, span),
              "200: %d, 429: %d, прочее: %s" % (ok_n, bad, {k: v for k, v in t.items() if k not in (200, 429)}), 301 <= ok_n <= upper and ok_n + bad == 400 and bad > 0)
        r429 = next((r for r in rs if r.status == 429), None)
        if r429 is not None:
            miss = has_headers(r429, sec)
            check("ответ 429: Retry-After: 2 один раз и заголовки безопасности сервера", "Retry-After = ['2'] и есть %s" % ", ".join(sec),
                  "Retry-After = %s; нет: %s" % (r429.h.get("retry-after"), miss or "всё на месте"), r429.h.get("retry-after") == ["2"] and not miss)
        r200 = next((r for r in rs if r.status == 200), None)
        check("ответ 200 той же зоны: без Retry-After, X-Cache-Status не добавлен", "нет Retry-After, нет X-Cache-Status, заголовки безопасности на месте",
              "Retry-After: %s, X-Cache-Status: %s, нет: %s" % (r200.h.get("retry-after"), r200.h.get("x-cache-status"), has_headers(r200, sec) or "-"),
              r200 is not None and "retry-after" not in r200.h and "x-cache-status" not in r200.h and not has_headers(r200, sec))
        # the same zone for /confirm and the trailing slash; the strict zone is a different counter
        c = [cl.req(host, path + "/confirm", "POST") for _ in range(15)]
        s = [cl.req(host, path + "/") for _ in range(15)]
        login = cl.req(host, "/api/v1/auth/login")
        check("`/confirm` (POST) и косая черта — та же зона (сразу после залпа)", "в обоих рядах из 15 есть 429; вход (strict) отвечает 200",
              "confirm: %s, со «/»: %s, login: %s" % (tally(c), tally(s), login.status), any(x.status == 429 for x in c) and any(x.status == 429 for x in s) and login.status == 200)
        quiet(9)
        strict_burst(cl, host, "/api/v1/auth/diagnostic/x/y/z", "diagnostic/x/y/z (глубже двух маршрутов)")
        quiet(3.5)
        after = cl.req(host, path)
        check("залп строгой зоны не тратит счётчик входа в диагностику", "просмотр кода сразу после залпа diagnostic/x/y/z = 200", "статус %d" % after.status, after.status == 200)
        strict_burst(cl, host, "/api/v1/auth/invite/" + CODE2, "invite/XXXXXXXX")
        strict_burst(cl, host, "/api/v1/auth/password-links/x", "password-links/x")
        strict_burst(cl, host, "/api/v1/auth/login", "login")
        if host == APP:
            quiet(8)
            rs, _ = cl.burst(host, "/api/v1/auth/diagnostic/LONGWAIT", 3)
            check("429 самого auth (длинный Retry-After) проходит как есть", "Retry-After = ['60'] один раз, второго «2» нет", "статусы %s, Retry-After: %s" %
                  (tally(rs), [r.h.get("retry-after") for r in rs][:3]), all(r.status == 429 and r.h.get("retry-after") == ["60"] for r in rs))
    print("\n── переходная копия algolab.me (staging-apex-landing.conf, не менялась) ──", flush=True)
    quiet(8)
    rs, span = cl.burst(APEX, "/api/v1/auth/diagnostic/" + CODE, 60)
    t = tally(rs)
    check("пути диагностики на algolab.me остаются в строгой зоне", "из 60 разом 21..%d пропущено, остальное 503 (не 429)" % (21 + int(10 * span) + TOL), "статусы %s, T=%.3f с" % (t, span),
          21 <= t.get(200, 0) <= 21 + int(10 * span) + TOL and t.get(503, 0) > 0 and 429 not in t)


def run_request_id_and_logs(cl):
    print("\n── X-Request-ID и журнал ──", flush=True)
    quiet(8)
    paths = [("/api/v1/auth/me", "8000", "auth"), ("/api/v1/auth/diagnostic/" + CODE, "8000", "auth, вход в диагностику"), ("/api/v1/auth/invite/" + CODE2, "8000", "auth, строгая зона"),
             ("/api/v1/exams/x", "8003", "exam"), ("/api/v1/exam", "8003", "exam"), ("/api/v1/exams/by-code/" + CODE2 + "/start", "8003", "exam, by-code"),
             ("/api/v1/textbooks", "8003", "exam, учебники"), ("/api/v1/admin/x", "8003", "exam, admin"), ("/api/v1/diagnostic/x", "8002", "diagnostic"),
             ("/api/v1/analytics/x", "8002", "diagnostic, analytics"), ("/", "3000", "frontend"), ("/d/" + CODE, "3000", "frontend, код-страница"),
             ("/_next/static/chunks/rid.js", "3000", "frontend, статика")]
    seen = set()
    for host in (APP, STAGE):
        bad = []
        for p, port, what in paths:
            r = cl.req(host, p, headers={"X-Request-ID": "spoofed-by-the-client"})
            rid = r.one("x-seen-request-id")
            if not (rid and re.fullmatch(r"[0-9a-f]{32}", rid) and r.one("x-stub-port") == port and rid not in seen):
                bad.append("%s -> %s/%s" % (p, rid, r.one("x-stub-port")))
            seen.add(rid)
        check("%s: X-Request-ID передан каждому сервису" % host, "в %d путях сервис видит 32 hex, не равный присланному клиентом, у каждого запроса свой" % len(paths), "нарушений: %s" % (bad or 0), not bad)
    for host in (CONSOLE, CONSOLE_STAGE):
        r = cl.req(host, "/api/v1/platform/x")
        rid = r.one("x-seen-request-id")
        check("%s: платформенный API получает X-Request-ID" % host, "32 hex, порт 8000", "%s / %s" % (rid, r.one("x-stub-port")), bool(rid and re.fullmatch(r"[0-9a-f]{32}", rid) and r.one("x-stub-port") == "8000"))
    # logs: the line of a fresh request carries the same number and the times of the upstream; the codes are masked
    time.sleep(0.5)
    r = cl.req(APP, "/api/v1/auth/diagnostic/" + CODE)
    r2 = cl.req(STAGE, "/api/v1/auth/diagnostic/" + CODE)
    time.sleep(0.8)
    tail = logs().splitlines()[-60:]
    rid, rid2 = r.one("x-seen-request-id"), r2.one("x-seen-request-id")
    line = next((l for l in tail if rid and rid in l and "/diagnostic/[redacted]" in l and not l.startswith("{")), None)
    pat = r'^\S+ - \[[^\]]+\] "GET /api/v1/auth/diagnostic/\[redacted\] HTTP/\d(?:\.\d)?" 200 \d+ [\d.]+ "[^"]*" "([\d.]+)" "([\d.]+)" "([\d.]+)" ([0-9a-f]{32}) (\S*)$'
    m = re.match(pat, line) if line else None
    check("журнал прода: старое начало строки цело, в конце времена upstream и request_id", "…\"UA\" \"connect\" \"header\" \"response\" <request_id = X-Request-ID сервису>", (line or "строка не найдена")[:200],
          bool(m) and rid is not None and m.group(4) == rid)
    jl = next((l for l in tail if rid2 and rid2 in l and l.startswith("{")), None)
    try:
        j = json.loads(jl or "")
    except Exception:
        j = {}
    need = ("time", "request_id", "host", "method", "uri", "status", "request_time", "bytes", "upstream_connect_time", "upstream_header_time", "upstream_response_time")
    check("журнал stage (JSON): прежние поля на месте, времена upstream добавлены, request_id = X-Request-ID", "ключи %s; uri замаскирован" % ", ".join(need),
          (jl or "строка не найдена")[:200], all(k in j for k in need) and j.get("request_id") == rid2 and "[redacted]" in j.get("uri", "") and list(j)[-5:-2] == ["upstream_connect_time", "upstream_header_time", "upstream_response_time"] and list(j)[-2:] == ["cache", "frontend"])
    full = logs()
    n = full.count(CODE) + full.count(CODE2) + full.count("/password-links/x")
    check("коды из путей не попали ни в журнал, ни в error.log за весь прогон (залпы, отказы)", "0 вхождений ABCDEFGH / XXXXXXXX / password-links/x", "вхождений: %d" % n, n == 0)
    emerg = len(re.findall(r"\[(emerg|alert)\]", full))
    check("в журнале nginx нет [emerg]/[alert]", "0", str(emerg), emerg == 0)


def run_cache(cl):
    print("\n── кэш /_next/static/ ──", flush=True)
    quiet(1)
    first = {}
    for host in (APP, STAGE):
        sec = SEC[host]
        p = "/_next/static/chunks/fresh-9f8e7d.js"
        a = cl.req(host, p)
        b = cl.req(host, p)
        first[host] = a
        check("%s: второй запрос статики — HIT, ответ тот же" % host, "1-й MISS, 2-й HIT; тот же X-Stub-Rid (сервис не спрашивали), заголовки безопасности и Cache-Control на месте",
              "%s → %s; rid %s/%s; нет заголовков: %s; Cache-Control: %s" % (a.one("x-cache-status"), b.one("x-cache-status"), a.one("x-stub-rid"), b.one("x-stub-rid"),
                                                                            has_headers(b, sec) or "-", b.one("cache-control")),
              a.one("x-cache-status") == "MISS" and b.one("x-cache-status") == "HIT" and a.one("x-stub-rid") == b.one("x-stub-rid") and not has_headers(b, sec)
              and b.one("cache-control") == "public, max-age=31536000, immutable" and b.body == a.body)
        m1, m2 = cl.req(host, "/_next/static/missing/chunk-1.js"), cl.req(host, "/_next/static/missing/chunk-1.js")
        check("%s: 404 статики не кэшируется" % host, "оба 404, оба идут в сервис (разные X-Stub-Rid), HIT нет", "%d/%d, rid %s/%s, X-Cache-Status %s/%s" % (
            m1.status, m2.status, m1.one("x-stub-rid"), m2.one("x-stub-rid"), m1.one("x-cache-status"), m2.one("x-cache-status")),
              m1.status == m2.status == 404 and m1.one("x-stub-rid") != m2.one("x-stub-rid") and "HIT" not in (m1.one("x-cache-status"), m2.one("x-cache-status")))
        for p2, what in (("/_next/image?url=%2Fa.png&w=64&q=75", "/_next/image"), ("/_next/data/b/x.json", "/_next/data"), ("/", "HTML (/)"), ("/e/" + CODE2, "HTML кода экзамена")):
            x, y = cl.req(host, p2), cl.req(host, p2)
            check("%s: %s без кэша" % (host, what), "нет X-Cache-Status; второй запрос снова в сервис (X-Stub-Rid разные)", "X-Cache-Status %s/%s, rid %s/%s" % (
                x.one("x-cache-status"), y.one("x-cache-status"), x.one("x-stub-rid"), y.one("x-stub-rid")),
                  "x-cache-status" not in x.h and "x-cache-status" not in y.h and x.one("x-stub-rid") != y.one("x-stub-rid"))
    a, b = first[APP], first[STAGE]
    check("ключи хостов различны", "прод и stage дают разные тела по одному пути и каждый — свой MISS/HIT (свои зоны)", "прод: %r, stage: %r" % (a.body[:40], b.body[:40]),
          a.body != b.body and b"app.algolab.me" in a.body and b"stage.algolab.me" in b.body)
    for z in ("next_prod", "next_preview"):
        out = docker("exec", NGINX, "sh", "-c", "find /var/cache/nginx/%s -type f | wc -l" % z, check_rc=False).strip()
        check("файлы кэша лежат в контейнере (%s), без тома" % z, "число файлов > 0", out, out.isdigit() and int(out) > 0)


def run_gzip(cl):
    print("\n── сжатие ──", flush=True)
    quiet(1)
    for host in (APP, STAGE):
        path = "/api/v1/auth/org/schedule"
        r = cl.req(host, path, headers={"Accept-Encoding": "gzip"})
        raw = Path(WORK / "stub" / "big.json").read_bytes()
        try:
            same = gzip.decompress(r.body) == raw
        except Exception:
            same = False
        sec = SEC[host]
        check("%s: JSON сжат, Set-Cookie цел" % host, "Content-Encoding gzip, Vary: Accept-Encoding, тело = исходному после распаковки, Set-Cookie ровно один «sid=probe…», заголовки безопасности на месте",
              "CE=%s Vary=%s размер %d из %d, Set-Cookie=%s, нет: %s" % (r.one("content-encoding"), r.one("vary"), len(r.body), len(raw), r.h.get("set-cookie"), has_headers(r, sec) or "-"),
              r.one("content-encoding") == "gzip" and "accept-encoding" in (r.one("vary") or "").lower() and same and r.h.get("set-cookie") == ["sid=probe; Path=/; HttpOnly"] and not has_headers(r, sec))
        n = cl.req(host, path)
        s = cl.req(host, "/api/v1/auth/org/small", headers={"Accept-Encoding": "gzip"})
        p = cl.req(host, "/api/v1/auth/org/report.pdf", headers={"Accept-Encoding": "gzip"})
        g = cl.req(host, "/pre-gz.js", headers={"Accept-Encoding": "gzip"})
        check("%s: без Accept-Encoding, малое, PDF и уже сжатое Next — не сжимаются повторно" % host, "нет gzip у первых трёх; у уже сжатого ровно один Content-Encoding и тело 3000 байт как у источника",
              "без AE: %s; малое: %s; pdf: %s; уже сжатое: CE=%s тело %d" % (n.one("content-encoding"), s.one("content-encoding"), p.one("content-encoding"), g.h.get("content-encoding"), len(g.body)),
              n.one("content-encoding") is None and s.one("content-encoding") is None and p.one("content-encoding") is None and g.h.get("content-encoding") == ["gzip"] and len(g.body) == 3000)


def run_headers_everywhere(cl):
    print("\n── заголовки безопасности во всех видах ответа ──", flush=True)
    quiet(3.5)
    for host in (APP, STAGE):
        sec = SEC[host]
        kinds = {}
        kinds["200 API"] = cl.req(host, "/api/v1/auth/me")
        kinds["404 закрытый путь"] = cl.req(host, "/api/v1/groups/x")
        kinds["вход в диагностику"] = cl.req(host, "/api/v1/auth/diagnostic/" + CODE)
        kinds["confirm (POST)"] = cl.req(host, "/api/v1/auth/diagnostic/" + CODE + "/confirm", "POST")
        kinds["статика"] = cl.req(host, "/_next/static/chunks/main-1a2b3c.js")
        kinds["HTML"] = cl.req(host, "/")
        kinds["ответ auth 429 (LONGWAIT)"] = cl.req(host, "/api/v1/auth/diagnostic/LONGWAIT")
        miss = {k: has_headers(v, sec) for k, v in kinds.items() if has_headers(v, sec)}
        check("%s: заголовки безопасности в каждом виде ответа" % host, "%s — во всех %d видах (200, 404, диагностика, confirm, статика, HTML, 429 сервиса auth)" % (", ".join(sec), len(kinds)),
              "потеряно: %s; статусы %s" % (miss or "ничего", {k: v.status for k, v in kinds.items()}), not miss)


# ── UZ-INFRA: two containers of the screens, chosen by the cookie `algo_lang` ──────────────────────────────────────────
def who(r):
    return r.one("x-stub-who")


def ck(v):
    return {"Cookie": v}


def post_big(cl, host, path, size, headers=None):
    c = cl.conn()
    try:
        hd = {"Host": host, "Content-Type": "application/octet-stream"}
        hd.update(headers or {})
        c.request("POST", path, headers=hd, body=b"x" * size)
        r = c.getresponse()
        r.read()
        return r.status, r.getheader("x-stub-port")
    finally:
        c.close()


def frontend_lines(match):
    """the journal lines (JSON, stage) whose uri contains `match` -> the field `frontend` of each, in order."""
    time.sleep(0.8)
    out = []
    for l in logs().splitlines():
        if l.startswith("{") and match in l:
            try:
                out.append(json.loads(l).get("frontend"))
            except Exception:
                pass
    return out


def run_uz_routing(cl):
    print("\n── UZ-INFRA: выбор контейнера экранов по куке algo_lang (оба контейнера живы) ──", flush=True)
    quiet(1)
    cases = [("без куки", {}, "ru"), ("algo_lang=ru", ck("algo_lang=ru"), "ru"), ("algo_lang=uz", ck("algo_lang=uz"), "uz"), ("мусор algo_lang=klingon", ck("algo_lang=klingon"), "ru"),
             ("пустая algo_lang=", ck("algo_lang="), "ru"), ("UZ заглавными (map не различает регистр)", ck("algo_lang=UZ"), "uz"), ("uzbek / uz1 (не слово uz)", ck("algo_lang=uzbek"), "ru"), ("чужая кука с похожим именем xalgo_lang=uz", ck("xalgo_lang=uz"), "ru"),
             ("uz среди других кук", ck("a=b; algo_lang=uz; c=d"), "uz"), ("uz; ru (дважды, первая uz)", ck("algo_lang=uz; algo_lang=ru"), "uz"),
             ("ru; uz (дважды, первая ru)", ck("algo_lang=ru; algo_lang=uz"), "ru")]
    for path, what in (("/", "страница"), ("/e/" + CODE2, "код экзамена"), ("/d/" + CODE2, "код диагностики"), ("/_next/static/chunks/route-1.js", "статика")):
        got = [(n, who(cl.req(STAGE, path, headers=h)), w) for n, h, w in cases]
        bad = [(n, g, w) for n, g, w in got if g != w]
        check("stage %s: кука -> контейнер" % what, "%d вариантов куки: пустая/ru/мусор/uzbek/чужая -> ru; uz и UZ -> uz (и первая из двух)" % len(cases), "расхождений: %s" % (bad or 0), not bad)
    h = cl.req(STAGE, "/", "HEAD", headers=ck("algo_lang=uz"))
    check("stage HEAD с uz", "200 от uz, тела нет", "статус %d, кто %s, тело %d байт" % (h.status, who(h), len(h.body)), h.status == 200 and who(h) == "uz" and not h.body)
    a = cl.req(STAGE, "/api/v1/auth/me", headers=ck("algo_lang=uz"))
    check("API с кукой uz идёт в сервис, а не в экраны", "порт 8000, кто-ответил (X-Stub-Who) = ru-заглушка сервисов, не uz", "порт %s, who=%s" % (a.one("x-stub-port"), who(a)), a.one("x-stub-port") == "8000" and who(a) != "uz")
    r1 = cl.req(APP, "/", headers=ck("algo_lang=uz"))
    check("прод (app.algolab.me) кука uz не меняет: русский контейнер", "who = ru (staging.conf не тронут)", "who=%s" % who(r1), who(r1) == "ru")
    # journal
    cl.req(STAGE, "/e/" + CODE2, headers=ck("algo_lang=uz"))
    cl.req(STAGE, "/e/" + CODE2)
    fl = frontend_lines("/e/[redacted]")
    check("журнал: какой контейнер ответил, коды замаскированы", "в строках /e/[redacted] есть значения uz и ru (поле frontend), адресов нет", "значения: %s" % sorted(set(map(str, fl))), "uz" in fl and "ru" in fl)


def run_uz_static(cl):
    print("\n── UZ-INFRA: файлы сборки (/_next/static/) и «другой контейнер» ──", flush=True)
    quiet(1)
    ru404 = cl.req(STAGE, "/_next/static/chunks/uzonly.js", headers=ck("algo_lang=ru"))
    uz404 = cl.req(STAGE, "/_next/static/chunks/ruonly.js", headers=ck("algo_lang=uz"))
    check("404 у выбранного контейнера -> файл берётся у другого (обе стороны)", "ru-кука просит файл только uz-сборки -> 200 от uz; uz-кука просит файл только ru-сборки -> 200 от ru",
          "ru->%d/%s, uz->%d/%s" % (ru404.status, who(ru404), uz404.status, who(uz404)), ru404.status == 200 and who(ru404) == "uz" and uz404.status == 200 and who(uz404) == "ru")
    both = [cl.req(STAGE, "/_next/static/missing/x-1.js", headers=h) for h in ({}, ck("algo_lang=uz"))]
    check("файла нет нигде -> обычный 404 (второй 404 не меняется)", "404 в обоих, X-Cache-Status не HIT", "%s, кэш %s" % ([r.status for r in both], [r.one("x-cache-status") for r in both]),
          all(r.status == 404 and r.one("x-cache-status") != "HIT" for r in both))
    p = cl.req(STAGE, "/_next/static/chunks/uzonly.js", "POST", headers=ck("algo_lang=ru"))
    check("POST по статике не повторяется у другого контейнера", "404 (ответ первого), не 200 от uz", "статус %d, who=%s" % (p.status, who(p)), p.status == 404 and who(p) != "uz")
    p1 = cl.req(STAGE, "/_next/static/chunks/uzonly.js", headers=ck("algo_lang=ru"))
    p2 = cl.req(STAGE, "/_next/static/chunks/uzonly.js", headers=ck("algo_lang=ru"))
    check("404 не кэшируется", "оба раза 200 из запасного пути, ни разу HIT, свои X-Stub-Rid", "кэш %s/%s, rid %s/%s" % (p1.one("x-cache-status"), p2.one("x-cache-status"), p1.one("x-stub-rid"), p2.one("x-stub-rid")),
          "HIT" not in (p1.one("x-cache-status"), p2.one("x-cache-status")) and p1.one("x-stub-rid") != p2.one("x-stub-rid"))
    path = "/_next/static/chunks/same-name-5e6f.js"
    a1, a2 = cl.req(STAGE, path), cl.req(STAGE, path)
    b1 = cl.req(STAGE, path, headers=ck("algo_lang=uz"))
    b2 = cl.req(STAGE, path, headers=ck("algo_lang=uz"))
    check("кэш: ключ содержит контейнер", "ru: MISS, HIT и тело ru; uz по тому же имени: свой MISS, тело uz (файл другой сборки не подменяется), затем HIT",
          "ru %s/%s %r; uz %s/%s %r" % (a1.one("x-cache-status"), a2.one("x-cache-status"), a2.body[:12], b1.one("x-cache-status"), b2.one("x-cache-status"), b2.body[:12]),
          (a1.one("x-cache-status"), a2.one("x-cache-status")) == ("MISS", "HIT") and a2.body.startswith(b"static") and (b1.one("x-cache-status"), b2.one("x-cache-status")) == ("MISS", "HIT") and b2.body.startswith(b"uz-static"))
    fl = frontend_lines("/_next/static/chunks/uzonly.js")
    check("журнал: запасной путь по статике виден", "в строках uzonly.js есть «ru>uz»", "значения: %s" % sorted(set(map(str, fl))), "ru>uz" in fl)


def run_uz_app_errors(cl):
    print("\n── UZ-INFRA: ответы самого приложения с 5xx не подменяются ──", flush=True)
    for cookie, name in ((ck("algo_lang=uz"), "uz"), ({}, "ru")):
        r5, r2 = cl.req(STAGE, "/app500", headers=cookie), cl.req(STAGE, "/app502", headers=cookie)
        check("%s: 500 и 502 приложения проходят как есть" % name, "500 и 502 от того же контейнера, повторов нет", "%d/%s, %d/%s" % (r5.status, who(r5), r2.status, who(r2)),
              r5.status == 500 and r2.status == 502 and who(r5) == who(r2) == name and name in r5.body.decode() and name in r2.body.decode())


def run_uz_down(cl, mode):
    label = {"absent": "контейнера нет (имя не находится)", "refused": "контейнер есть, порт не слушает (отказ соединения)"}[mode]
    print("\n── UZ-INFRA: узбекский контейнер не отвечает: %s ──" % label, flush=True)
    uz = ck("algo_lang=uz")
    quiet(1)
    t = time.perf_counter()
    g = cl.req(STAGE, "/", headers=uz)
    dt = time.perf_counter() - t
    check("%s: GET / с uz -> русский, 200, быстро" % mode, "200 от ru, короче 4 с (connect-таймаут 2 с)", "%d, who=%s, %.2f с" % (g.status, who(g), dt), g.status == 200 and who(g) == "ru" and dt < 4)
    hd = cl.req(STAGE, "/", "HEAD", headers=uz)
    ec = cl.req(STAGE, "/e/" + CODE2, headers=uz)
    dc = cl.req(STAGE, "/d/" + CODE2, headers=uz)
    st = cl.req(STAGE, "/_next/static/chunks/dead-%s.js" % mode, headers=uz)
    check("%s: HEAD, /e/КОД, /d/КОД и статика с uz -> русский" % mode, "все 200 от ru", "HEAD %d/%s, e %d/%s, d %d/%s, static %d/%s" % (hd.status, who(hd), ec.status, who(ec), dc.status, who(dc), st.status, who(st)),
          all(r.status == 200 and who(r) == "ru" for r in (hd, ec, dc, st)))
    po = cl.req(STAGE, "/", "POST", headers=uz)
    check("%s: POST с uz не повторяется" % mode, "502 от nginx, ru-контейнер запроса не видел (нет X-Stub-Who)", "статус %d, who=%s" % (po.status, who(po)), po.status == 502 and who(po) is None)
    rp = cl.req(STAGE, "/", "POST")
    check("%s: POST без куки (ru) по-прежнему идёт в русский" % mode, "200 от ru", "%d/%s" % (rp.status, who(rp)), rp.status == 200 and who(rp) == "ru")
    st, port = post_big(cl, STAGE, "/api/v1/auth/support/tickets/t1/attachments", 2_500_000, uz)
    check("%s: снимок поддержки 2,5 МБ с uz идёт в кабинет как всегда" % mode, "200, порт 8000 (кука на него не влияет)", "%d, порт %s" % (st, port), st == 200 and port == "8000")
    st2, _ = post_big(cl, STAGE, "/api/v1/auth/support/tickets/t1/attachments", 3_300_000, uz)
    check("%s: больше 3 МБ — по-прежнему 413 от nginx" % mode, "413", str(st2), st2 == 413)
    nf = cl.req(STAGE, "/_next/static/chunks/uzonly.js", headers=ck("algo_lang=ru"))
    check("%s: файл, которого нет у ru, а другой контейнер лежит -> 404, не 502" % mode, "404", "%d" % nf.status, nf.status == 404)
    ru = cl.req(STAGE, "/")
    check("%s: без куки ничего не изменилось" % mode, "200 от ru", "%d/%s" % (ru.status, who(ru)), ru.status == 200 and who(ru) == "ru")
    fl = frontend_lines("/d/[redacted]")
    check("%s: журнал показывает запасной путь" % mode, "поле frontend = «uz>ru»", "значения: %s" % sorted(set(map(str, fl))), "uz>ru" in fl)


def run_uz_restart(cl):
    print("\n── UZ-INFRA: узбекский контейнер пересоздан с новым адресом (resolver valid=10s) ──", flush=True)
    uz = ck("algo_lang=uz")
    old = docker("inspect", "-f", "{{(index .NetworkSettings.Networks \"%s\").IPAddress}}" % NET, STUB_UZ).strip()
    docker("rm", "-f", STUB_UZ)
    docker("run", "-d", "--name", FILLER, "--network", NET, IMAGE, "sleep", "600")        # takes the freed address
    start_uz()
    new = docker("inspect", "-f", "{{(index .NetworkSettings.Networks \"%s\").IPAddress}}" % NET, STUB_UZ).strip()
    time.sleep(12)                                                                               # longer than `valid=10s`
    r = cl.req(STAGE, "/", headers=uz)
    check("после пересоздания (адрес %s -> %s) через 12 с uz снова отвечает" % (old, new), "адрес сменился; 200 от uz", "%d/%s" % (r.status, who(r)), old != new and r.status == 200 and who(r) == "uz")
    docker("rm", "-f", FILLER, check_rc=False)


def run_live(hosts):
    target = os.environ["PROBE_TARGET"]
    addr, _, port = target.partition(":")
    cl = Client(int(port or 443), verify=os.environ.get("PROBE_INSECURE") != "1")
    cl.addr = addr or "127.0.0.1"
    for host in hosts:
        sec = SEC.get(host, SEC4)
        for p in ("/", "/api/v1/auth/diagnostic/" + CODE, "/_next/static/chunks/probe-nonexistent.js"):
            r = cl.req(host, p)
            miss = has_headers(r, sec)
            check("LIVE %s %s" % (host, p.replace(CODE, "[code]")), "статус < 500 и заголовки безопасности %s" % ", ".join(sec), "статус %d, нет: %s, Retry-After %s, X-Cache-Status %s" % (
                r.status, miss or "-", r.h.get("retry-after"), r.h.get("x-cache-status")), r.status < 500 and not miss and (r.status == 429 or "retry-after" not in r.h or r.status == 503))


def main():
    live = os.environ.get("PROBE_TARGET")
    if live:
        run_live(os.environ.get("PROBE_HOSTS", STAGE).split())
        sys.exit(0 if all(results) else 1)
    start_rig()
    try:
        names = {"full": FILES}
        tmp = WORK / "conf-check"
        for label, files in (("все три файла вместе (как на сервере)", FILES), ("только preview.conf (stage)", ("preview.conf",)), ("staging.conf + staging-apex-landing.conf (прод)", ("staging.conf", "staging-apex-landing.conf"))):
            shutil.rmtree(str(tmp), ignore_errors=True)
            copy_files(CONF_DIR, tmp, files)
            nginx_t(tmp, label)
        live_dir = WORK / "conf-live"
        shutil.rmtree(str(live_dir), ignore_errors=True)
        base_ok = git_show_base(live_dir)
        if not base_ok:
            shutil.rmtree(str(live_dir), ignore_errors=True)
            copy_files(CONF_DIR, live_dir)
        cl = start_nginx(live_dir)
        check("версия nginx", "nginx/1.27.x", docker("exec", NGINX, "nginx", "-v").strip(), "nginx/1.27." in docker("exec", NGINX, "nginx", "-v"))
        if base_ok:
            for f in FILES:
                shutil.copyfile(str(CONF_DIR / f), str(live_dir / f))
            r = subprocess.run(["docker", "exec", NGINX, "nginx", "-s", "reload"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)
            time.sleep(1.5)
            lg = logs()
            warn = re.findall(r"\[(?:emerg|alert|crit)\][^\n]*", lg)
            check("перечитывание (`nginx -s reload`) с прежних файлов (%s) на новые принято" % BASE_REF, "код 0, в журнале нет emerg/alert (новые зоны и пути кэша приняты на ходу)", "код %d, %s" % (r.returncode, warn[:2] or "ошибок нет"),
                  r.returncode == 0 and not warn)
            for _ in range(20):                                          # workers of the new generation answer
                try:
                    if cl.req(STAGE, "/").status == 200:
                        break
                except Exception:
                    time.sleep(0.5)
        else:
            print("      (шаг перечитывания пропущен: нет git-ссылки %s)" % BASE_REF)
        run_headers_everywhere(cl)
        run_cache(cl)
        run_gzip(cl)
        run_floods(cl)
        run_uz_routing(cl)
        run_uz_static(cl)
        run_uz_app_errors(cl)
        run_uz_restart(cl)
        stop_uz()
        run_uz_down(cl, "absent")
        docker("run", "-d", "--name", DEAD_UZ, "--network", NET, "--network-alias", UZ_NAME, IMAGE, "sleep", "600")
        quiet(11)                                                                                  # the name now resolves to a container that listens on nothing
        run_uz_down(cl, "refused")
        run_request_id_and_logs(cl)
    finally:
        cleanup()
    good, total = sum(results), len(results)
    print("\nИТОГ: %d из %d проверок — да" % (good, total))
    sys.exit(0 if good == total else 1)


if __name__ == "__main__":
    main()
