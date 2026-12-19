"""scripts/algo_watch.py end to end on a developer machine (READY1_OPS_SPEC, check 3): the real script as a process, FAKE `docker`, `curl`, `openssl`
in front of PATH, HOME = a temporary folder, a local SMTP receiver on the loopback (no mail leaves the machine, no server is touched).
The clock is given with --now, so no case reads the date of the machine."""
import base64
import fcntl
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from email import message_from_bytes, policy
from hashlib import sha256
from pathlib import Path

import importlib.util

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "algo_watch.py"
SPEC = importlib.util.spec_from_file_location("algo_watch", SCRIPT)
W = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(W)
T0 = int(datetime(2026, 12, 14, 6, 0, tzinfo=W.TK).timestamp())
SECRET = "PW-secret-xyz-123"

FAKE_DOCKER = r'''#!%(py)s
import json, os, sys
d = os.environ["FAKE_DIR"]
st = json.load(open(d + "/state.json"))
a = sys.argv[1:]
if a[0] == "inspect":
    names = a[3:]
    for n in names:
        if n in st.get("missing", []):
            sys.stderr.write("Error: No such object: %%s\n" %% n); continue
        if st.get("docker_dead"):
            sys.stderr.write("Cannot connect to the Docker daemon\n"); sys.exit(1)
        down = n in st.get("down", [])
        print("/%%s|%%s-id|%%s|%%s|%%d" %% (n, n, "exited" if down else "running", "" if down else "healthy", st.get("restarts", {}).get(n, 0)))
    sys.exit(1 if st.get("docker_dead") or st.get("missing") else 0)
if a[0] == "exec" and "curl" in a:
    svc = a[1].split("-")[-1]
    if svc in st.get("nodb_down", []):
        print('{"status":"degraded"}\n503' if svc == "content" else "x\n503")
    else:
        print('{"status":"ok"}\n200')
    sys.exit(0)
if a[0] == "exec" and "psql" in a:
    if st.get("psql_fail"):
        sys.stderr.write("psql: error: connection refused\n"); sys.exit(2)
    print(st.get("reconcile", ""))
    sys.exit(0)
if a[0] == "logs":
    open(d + "/logs.calls", "a").write(a[-1] + "\n")
    if a[-1] not in ("algo-staging-nginx", "algo-staging-auth") or st.get("logs_fail"):    # the real one answers an unknown name with an error
        sys.stderr.write("Error response from daemon: No such container: %%s\n" %% a[-1]); sys.exit(1)
    p = d + "/nginx.log"
    sys.stdout.write(open(p).read() if os.path.exists(p) and a[-1].endswith("nginx") else "")
    sys.exit(0)
sys.exit(2)
'''
FAKE_CURL = r'''#!%(py)s
import json, os, sys
st = json.load(open(os.environ["FAKE_DIR"] + "/state.json"))
url = sys.argv[-1]
if any(p in url for p in st.get("pages_down", [])):
    print("502 0.01")
elif url.endswith("/api/v1/auth/me"):
    print("%%s 0.01" %% st.get("me", "401"))
else:
    print("200 0.05")
'''
FAKE_DF = r'''#!%(py)s
import json, os, sys
if json.load(open(os.environ["FAKE_DIR"] + "/state.json")).get("df_fail"):
    sys.exit(1)
print("Filesystem 1024-blocks Used Available Capacity Mounted on")
print("/dev/x 100 40 60 40%% /")
'''
FAKE_FREE = r'''#!%(py)s
import json, os, sys
if json.load(open(os.environ["FAKE_DIR"] + "/state.json")).get("free_fail"):
    sys.exit(1)
print("              total        used        free      shared  buff/cache   available")
print("Mem:           7900        3000        1000         100        3900        3900")
print("Swap:          2047         985        1062")
'''
FAKE_OPENSSL = r'''#!%(py)s
import json, os, sys
if json.load(open(os.environ["FAKE_DIR"] + "/state.json")).get("openssl_fail"):
    sys.exit(1)
print("-----BEGIN CERTIFICATE-----" if "s_client" in sys.argv else "notAfter=Feb 20 00:00:00 2027 GMT")
'''


class Sink:
    """A plain SMTP receiver on the loopback: EHLO, AUTH PLAIN, MAIL, RCPT, DATA, QUIT; every letter is kept."""

    def __init__(self):
        self.letters, self.auth = [], []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(10)
            try:
                self.talk(conn)
            except OSError:
                pass
            finally:
                conn.close()

    def talk(self, c):
        f = c.makefile("rb")
        send = lambda t: c.sendall((t + "\r\n").encode())
        send("220 sink")
        data = None
        while True:
            line = f.readline()
            if not line:
                return
            cmd = line.decode("utf-8", "replace").strip()
            up = cmd.upper()
            if up.startswith("EHLO"):
                c.sendall(b"250-sink\r\n250 AUTH PLAIN\r\n")
            elif up.startswith("AUTH PLAIN"):
                self.auth.append(base64.b64decode(cmd.split()[2]))
                send("235 ok")
            elif up == "DATA":
                send("354 go")
                buf = []
                while True:
                    l = f.readline()
                    if l in (b".\r\n", b""):
                        break
                    buf.append(l[1:] if l.startswith(b"..") else l)
                self.letters.append(message_from_bytes(b"".join(buf), policy=policy.default))
                send("250 queued")
            elif up == "QUIT":
                send("221 bye")
                return
            else:
                send("250 ok")

    def close(self):
        self.stop.set()
        self.sock.close()
        self.thread.join(2)


class E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        r = Path(self.tmp.name)
        self.home, self.fake, self.bin = r / "home", r / "fake", r / "bin"
        for d in (self.home, self.fake, self.bin):
            d.mkdir()
        py = sys.executable
        for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL), ("openssl", FAKE_OPENSSL), ("df", FAKE_DF), ("free", FAKE_FREE)):
            p = self.bin / name
            p.write_text(body % {"py": py})
            p.chmod(0o755)
        self.env_file = r / "env"
        self.env_file.write_text("SMTP_USER=watch-user\nSMTP_PASSWORD='%s'\nADMIN_NOTIFICATION_EMAIL=owner@example.test\n" % SECRET)
        self.sink = Sink()
        self.addCleanup(self.sink.close)
        self.set()
        # a healthy night: the folder of today with four dumps and sums
        folder = self.home / "backups" / "prod_nightly" / "20261214"
        folder.mkdir(parents=True)
        sums = []
        for db in W.BACKUP_DBS:
            data = (db * 100).encode()
            (folder / ("algo-staging-%s-db.dump" % db)).write_bytes(data)
            sums.append("%s  algo-staging-%s-db.dump" % (sha256(data).hexdigest(), db))
        (folder / "figures.tar").write_bytes(b"figures")                                   # OPS-5: a healthy night has the pictures too
        sums.append("%s  figures.tar" % sha256(b"figures").hexdigest())
        (folder / "SHA256SUMS").write_text("\n".join(sums) + "\n")
        self.seed_morning_done()

    def set(self, **kw):
        base = {"reconcile": "%d|%d|clean|" % (T0 - 3 * 3600, T0 - 3 * 3600 + 60)}
        base.update(kw)
        (self.fake / "state.json").write_text(json.dumps(base))

    def seed_morning_done(self, target="prod", now=T0 - 60):
        st = W.new_state(now - 60)
        st["morning_day"] = W.tk(now).strftime("%Y-%m-%d")
        st["last_run"] = now
        name = "state.json" if target == "prod" else "state-%s.json" % target
        (self.home / "algo-watch").mkdir(exist_ok=True)
        (self.home / "algo-watch" / name).write_text(json.dumps(st))

    def run_watch(self, minute, *args, target="prod"):
        env = dict(os.environ, HOME=str(self.home), PATH=str(self.bin) + os.pathsep + os.environ["PATH"], FAKE_DIR=str(self.fake),
                   WATCH_SMTP_HOST="127.0.0.1", WATCH_SMTP_PORT=str(self.sink.port), TZ="UTC")
        p = subprocess.run([sys.executable, str(SCRIPT), "--target", target, "--env-file", str(self.env_file), "--now", str(T0 + minute * 60)] + list(args),
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, universal_newlines=True)
        return p

    def subjects(self):
        return [str(m["Subject"]) for m in self.sink.letters]

    # ── cases ──
    def test_healthy_prod_sends_nothing(self):
        for m in range(4):
            p = self.run_watch(m)
            self.assertEqual(p.returncode, 0, p.stderr[-300:])
        self.assertEqual(self.subjects(), [])

    def test_service_down_letter_then_restored_and_the_secret_stays_out_of_files_and_letters(self):
        self.set(down=["algo-staging-exam"])
        self.run_watch(0)
        self.assertEqual(self.subjects(), [])
        self.run_watch(1)
        self.assertEqual(self.subjects(), ["[ALGO] Не работает: Сервис экзаменов и печати — с 06:00"])
        body = self.sink.letters[0].get_content()
        self.assertIn("Что увидит центр: экзамены и печать работ не открываются", body)
        self.assertIn("Техническое имя: svc:exam", body)
        self.assertEqual(self.sink.letters[0]["To"], "owner@example.test")
        self.assertEqual(self.sink.auth, [b"\x00watch-user\x00" + SECRET.encode()])
        self.set()
        self.run_watch(2)
        self.run_watch(3)
        self.assertEqual(len(self.subjects()), 2)
        self.assertTrue(self.subjects()[1].startswith("[ALGO] Снова работает: Сервис экзаменов и печати — "), self.subjects()[1])      # OPS-4 p.11: the words of a service that is back
        self.assertIn("(2 мин)", self.sink.letters[1].get_content())
        for f in (self.home / "algo-watch").iterdir():
            if f.is_file():
                self.assertNotIn(SECRET, f.read_text(errors="replace"), f.name)
        for m in self.sink.letters:
            self.assertNotIn(SECRET, m.get_content())

    def test_cabinet_without_401_and_a_database_less_service(self):
        self.set(me="200", nodb_down=["content"])
        self.run_watch(0)
        self.run_watch(1)
        subs = self.subjects()
        self.assertEqual(len(subs), 1)
        self.assertIn("(и ещё 1)", subs[0])
        body = self.sink.letters[0].get_content()
        self.assertIn("cabinet", body)
        self.assertIn("nodb:content", body)

    def test_docker_that_does_not_answer_is_one_alarm_not_a_skip(self):
        self.set(docker_dead=True)
        self.run_watch(0)
        self.run_watch(1)
        self.assertEqual(self.subjects(), ["[ALGO] Сервер не отвечает на проверку — с 06:00"])

    def test_missing_container_is_an_alarm(self):
        self.set(missing=["algo-staging-content-redis"])
        self.run_watch(0)
        self.run_watch(1)
        self.assertIn("Не работает: Быстрая память банка задач", self.subjects()[0])

    def test_stage_errors_do_not_reach_prod_and_prod_errors_do_not_reach_stage(self):
        lines = []
        for i in range(60):
            ts = datetime.fromtimestamp(T0 - 300 + (i % 5) * 60 + 5, W.TK).strftime("%Y-%m-%dT%H:%M:%S+05:00")
            lines.append(json.dumps({"time": ts, "request_id": "r", "host": "stage.algolab.me", "method": "GET", "uri": "/api/v1/x", "status": 502,
                                     "request_time": 0.1, "bytes": 1, "upstream_connect_time": "0.0", "upstream_header_time": "0.0",
                                     "upstream_response_time": "0.1", "cache": "-"}))
        (self.fake / "nginx.log").write_text("\n".join(lines) + "\n")
        self.run_watch(0)
        self.run_watch(1)
        self.assertEqual(self.subjects(), [])
        self.seed_morning_done("stage")
        self.run_watch(0, target="stage")
        self.run_watch(1, target="stage")
        self.assertEqual(len(self.subjects()), 1)
        self.assertTrue(self.subjects()[0].startswith("[stage] Много ошибок сервера на сайте"))

    def test_morning_letter(self):
        (self.home / "algo-watch" / "state.json").unlink()
        self.run_watch(3 * 60)                                         # 09:00 Tashkent
        self.assertEqual(self.subjects(), ["[ALGO] Всё работает"])
        body = self.sink.letters[0].get_content()
        for part in ("Последняя ночная копия", "Копия на Mac", "Ночная сверка денег: прошла, статус «clean»", "Диск:", "Сбоев за сутки: 0", "Ошибок 500 за сутки: 0"):
            self.assertIn(part, body)
        self.run_watch(3 * 60 + 1)
        self.assertEqual(len(self.subjects()), 1)

    def test_a_missing_nightly_copy_is_an_alarm_after_five(self):
        os.remove(self.home / "backups" / "prod_nightly" / "20261214" / "algo-staging-exam-db.dump")
        self.run_watch(0)
        self.run_watch(1)
        self.assertEqual(self.subjects(), ["[ALGO] Ночная копия баз не в порядке — с 06:00"])

    def test_reconcile_failed_is_an_alarm(self):
        self.set(reconcile="%d|%d|failed|" % (T0 - 3 * 3600, T0 - 3 * 3600 + 60))
        self.run_watch(0)
        self.run_watch(1)
        self.assertEqual(self.subjects(), ["[ALGO] Ночная сверка денег не прошла — с 06:00"])

    def test_mac_mark_older_than_three_days_is_a_warning(self):
        mark = self.home / "algo-watch" / "mac_pull_ok"
        mark.write_text("")
        os.utime(mark, (T0 - 4 * 86400, T0 - 4 * 86400))
        self.run_watch(0)
        self.run_watch(1)
        self.assertEqual(self.subjects(), ["[ALGO] Предупреждение: Копия баз на Mac давно не обновлялась — с 06:00"])

    def test_stage_reads_the_one_nginx_of_the_machine(self):
        self.seed_morning_done("stage")
        self.run_watch(0, target="stage")
        self.assertEqual(set((self.fake / "logs.calls").read_text().split()), {"algo-staging-nginx"})

    def test_mute_waits_for_the_pass_in_progress_and_says_until_when(self):
        lock = open(self.home / "algo-watch" / "lock-prod", "a+")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        threading.Timer(1.5, lambda: fcntl.flock(lock, fcntl.LOCK_UN)).start()
        p = self.run_watch(0, "--mute", "5")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("пауза до 06:05", p.stdout)
        self.assertEqual(json.loads((self.home / "algo-watch" / "state.json").read_text())["mute_until"], T0 + 5 * 60)

    def test_mute_that_could_not_take_the_lock_says_so_and_fails(self):
        import contextlib
        import io
        from unittest import mock
        lock = open(self.home / "algo-watch" / "lock-prod", "a+")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), mock.patch.object(W, "MUTE_WAIT", 1), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = W.main(["--target", "prod", "--env-file", str(self.env_file), "--now", str(T0), "--mute", "5"])
        self.assertEqual(rc, 1)
        self.assertNotIn("пауза до", out.getvalue())
        self.assertIn("пауза не поставлена", err.getvalue())
        self.assertEqual(json.loads((self.home / "algo-watch" / "state.json").read_text()).get("mute_until"), 0)

    def test_a_check_that_fails_is_a_blind_key_not_a_silence(self):
        for flag, words in (("logs_fail", "журнал ошибок сайта"), ("psql_fail", "ночную сверку денег"), ("df_fail", "место на диске"),
                            ("free_fail", "память сервера"), ("openssl_fail", "срок сертификата")):
            with self.subTest(flag):
                self.sink.letters.clear()
                (self.home / "algo-watch" / "state.json").unlink()
                self.seed_morning_done()
                self.set(**{flag: True})
                self.run_watch(0)
                self.assertEqual(self.subjects(), [])
                self.run_watch(1)
                self.assertEqual(self.subjects(), ["[ALGO] Сторож не видит: %s — с 06:00" % words])
                self.assertIn("blind:", self.sink.letters[0].get_content())
                self.set()
                self.run_watch(2)
                self.run_watch(3)
                self.assertEqual(len(self.subjects()), 2)
                self.assertTrue(self.subjects()[1].startswith("[ALGO] Восстановлено: «Сторож не видит: %s»" % words), self.subjects()[1])
                self.assertTrue(self.sink.letters[1].get_content().split("\n\n— сторож")[0].splitlines()[-1].startswith("  Что было: "))

    def test_the_morning_letter_says_it_could_not_check_instead_of_dropping_the_line(self):
        (self.home / "algo-watch" / "state.json").unlink()
        self.set(df_fail=True, free_fail=True, psql_fail=True)
        for m in range(W.MORNING_WAIT + 1):                    # a look that failed at the first pass keeps the morning for a pass or two (OPS-4 p.7)
            self.run_watch(3 * 60 + m)
        self.assertEqual(len(self.sink.letters), 1)
        body = self.sink.letters[0].get_content()
        for label in ("Диск", "Память", "Ночная сверка денег"):
            self.assertIn("%s: не удалось проверить" % label, body)

    def test_mute_holds_the_letter_until_it_ends(self):
        self.run_watch(0, "--mute", "5")
        self.set(down=["algo-staging-exam"])
        for m in (1, 2, 3, 4):
            self.run_watch(m)
        self.assertEqual(self.subjects(), [])
        self.run_watch(5)                                              # the pause ends at m5
        self.assertEqual(self.subjects(), ["[ALGO] Не работает: Сервис экзаменов и печати — с 06:01"])

    def test_corrupt_state_starts_again_with_one_letter(self):
        (self.home / "algo-watch" / "state.json").write_text("{not json")
        self.run_watch(0)
        self.assertEqual(self.subjects(), ["[ALGO] Сторож перезапущен с нуля"])
        self.run_watch(1)
        self.assertEqual(len(self.subjects()), 1)

    def test_mail_that_does_not_go_leaves_the_state_unreported_and_the_next_pass_sends(self):
        self.set(down=["algo-staging-exam"])
        self.sink.close()
        self.run_watch(0)
        p = self.run_watch(1)
        self.assertEqual(p.returncode, 1)
        self.sink = Sink()
        self.addCleanup(self.sink.close)
        self.run_watch(2)
        self.assertEqual(len(self.subjects()), 1)
        log = (self.home / "algo-watch" / "watch.log").read_text()
        self.assertIn("send failed: ", log)
        self.assertNotIn(SECRET, log)


class Pieces(unittest.TestCase):
    def test_parallel_drops_what_is_late_and_keeps_the_rest(self):
        import time
        got = W.parallel({"fast": lambda: {"a": 1}, "slow": lambda: (time.sleep(3), {"b": 2})[1], "broken": lambda: 1 / 0}, 0.4)
        self.assertEqual(got["fast"], {"a": 1})
        self.assertEqual(got["broken"], {"error": "ZeroDivisionError"})
        self.assertNotIn("slow", got)

    def test_oom_counters_from_the_cgroup_and_from_vmstat(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "docker-abc.scope").mkdir()
            (Path(d) / "docker-abc.scope" / "memory.events").write_text("low 0\nhigh 0\nmax 4\noom 4\noom_kill 3\n")
            self.assertEqual(W.read_oom("abc", (d + "/docker-%s.scope", d + "/other/%s")), 3)
            self.assertIsNone(W.read_oom("zzz", (d + "/docker-%s.scope",)))
            (Path(d) / "vmstat").write_text("nr_free_pages 1\noom_kill 7\n")
            self.assertEqual(W.read_vmstat_oom(d + "/vmstat"), 7)
            self.assertIsNone(W.read_vmstat_oom(d + "/none"))

    def test_the_state_goes_to_the_spare_place_and_to_nowhere(self):
        with tempfile.TemporaryDirectory() as d:
            good = Path(d) / "spare.json"
            blocked = Path(d) / "dir.json"
            blocked.mkdir()
            self.assertTrue(W.save_state([blocked, good], {"v": 1, "keys": {}, "last_run": 5}))
            self.assertEqual(json.loads(good.read_text())["last_run"], 5)
            self.assertFalse(W.save_state([blocked, Path(d) / "no" / "such" / "dir.json"], {"v": 1, "keys": {}}))
            self.assertEqual(W.load_state([good])[0]["last_run"], 5)
            good.write_text("garbage")
            self.assertEqual(W.load_state([good]), (None, True))
            self.assertEqual(W.load_state([Path(d) / "absent"]), (None, False))


if __name__ == "__main__":
    unittest.main()
