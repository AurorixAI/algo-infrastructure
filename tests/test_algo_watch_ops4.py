"""scripts/algo_watch.py, install_watch.sh and the runbooks after the second check by Opus (READY1_OPS_SPEC, OPS-4, items 1-12).

Every case is a named sequence; the expectation was counted by hand BEFORE the code was changed (the runs of the checker are in
artifacts/money1-stage/.cache/opus_ops2/: n1, n2, n3, real_refuse, quit, p1, th, cron2.sh). The clock is always given (212): a day of December 2026."""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_algo_watch as T  # noqa: E402
from test_algo_watch_e2e import Sink  # noqa: E402
from test_algo_watch_install import Base  # noqa: E402

W, FAIL, OK = T.W, T.FAIL, T.OK
ROOT = Path(__file__).resolve().parents[1]
ACCEPTED, REFUSED, UNCLEAR = "accepted", "refused", "unclear"      # the three outcomes of one send (the names are the values: no import of the new constants)


def at(h, m=0, d=14):
    return int(datetime(2026, 12, d, h, m, tzinfo=W.TK).timestamp())


def hm(ts):
    return W.tk(ts).strftime("%d %H:%M")


# ───────────────────────────────────────────────────────── 1. three outcomes of one send: the real send_mail against a receiver ──
class Scripted(Sink):
    """A receiver with one scripted behaviour: `refuse` = (command, reply) answers that command with the reply; `quit_reply`; `late` = seconds of the answer after the
    end of DATA; `cut` = hangs up in the middle of DATA; `no_auth` = refuses the login."""
    refuse = None
    quit_reply = b"221 bye\r\n"
    late = 0.0
    cut = False
    no_auth = False

    def talk(self, c):
        f = c.makefile("rb")
        c.sendall(b"220 x\r\n")
        data = False
        while True:
            line = f.readline()
            if not line:
                return
            up = line.upper()
            if data:
                if self.cut:
                    return
                if line == b".\r\n":
                    data = False
                    self.taken = getattr(self, "taken", 0) + 1
                    if self.late:
                        time.sleep(self.late)
                    c.sendall(b"451 4.7.1 daily quota\r\n" if self.refuse and self.refuse[0] == b"END" else b"250 queued\r\n")
                continue
            if up.startswith(b"EHLO"):
                c.sendall(b"250-x\r\n250 AUTH PLAIN\r\n")
            elif up.startswith(b"AUTH"):
                c.sendall(b"535 5.7.8 bad login\r\n" if self.no_auth else b"235 ok\r\n")
            elif up.startswith(b"QUIT"):
                c.sendall(self.quit_reply)
                return
            elif self.refuse and up.startswith(self.refuse[0]):
                c.sendall(self.refuse[1])
            elif up.startswith(b"DATA"):
                data = True
                c.sendall(b"354 go\r\n")
            else:
                c.sendall(b"250 ok\r\n")


class Outcomes(unittest.TestCase):
    def send(self, sink, **cfg):
        self.addCleanup(sink.close)
        c = {"host": "127.0.0.1", "port": sink.port, "from": "a@b.c", "to": "d@e.f", "user": "u", "password": "p"}
        c.update(cfg)
        return W.send_mail(c, "s", "b")

    def test_01a_a_clear_refusal_of_the_receiver_is_refused_whatever_the_stage(self):
        for what in ((b"MAIL", b"451 4.7.1 try later\r\n"), (b"RCPT", b"550 5.1.1 no such user\r\n"), (b"RCPT", b"451 4.7.1 daily quota\r\n"), (b"END", b"")):
            sink = Scripted()
            sink.refuse = what
            self.assertEqual(self.send(sink), REFUSED, what)

    def test_01b_a_refused_login_and_no_connection_are_refused(self):
        sink = Scripted()
        sink.no_auth = True
        self.assertEqual(self.send(sink), REFUSED)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                                           # nobody listens on this port
        self.assertEqual(W.send_mail({"host": "127.0.0.1", "port": port, "from": "a@b.c", "to": "d@e.f", "user": "", "password": ""}, "s", "b"), REFUSED)

    def test_01c_an_error_of_quit_after_the_letter_was_taken_is_still_accepted(self):
        sink = Scripted()
        sink.quit_reply = b"421 closing\r\n"
        self.assertEqual(self.send(sink), ACCEPTED)
        self.assertEqual(sink.taken, 1)

    def test_01d_a_late_answer_and_a_cut_in_the_middle_of_the_text_are_unclear(self):
        sink = Scripted()
        sink.late = 2.5
        with mock.patch.object(W, "MAIL_TIMEOUT", 1):
            started = time.time()
            self.assertEqual(self.send(sink), UNCLEAR)
            self.assertLess(time.time() - started, 3)
        sink = Scripted()
        sink.cut = True
        self.assertEqual(self.send(sink), UNCLEAR)

    def test_01e_several_addresses_of_the_server_that_lead_nowhere_end_within_the_limit_of_the_letter_as_refused(self):
        class Void(socket.socket):
            def connect(self, addr):
                time.sleep(self.gettimeout() or 2)
                raise socket.timeout("timed out")
        gai = socket.getaddrinfo
        with mock.patch.object(W, "MAIL_TIMEOUT", 2), mock.patch.object(socket, "getaddrinfo", lambda *a, **k: gai("127.0.0.1", 9, 0, socket.SOCK_STREAM) * 3), \
                mock.patch.object(socket, "socket", Void):
            started = time.time()
            got = W.send_mail({"host": "127.0.0.1", "port": 9, "from": "a@b.c", "to": "d@e.f", "user": "", "password": ""}, "s", "b")
        self.assertEqual(got, REFUSED)                                      # nothing began to go: a clear case of «not sent»
        self.assertLess(time.time() - started, 4)

    def test_01f_collection_with_hanging_checks_ends_at_its_deadline_and_leaves_only_daemons(self):
        def hang():
            time.sleep(4)
            return {}
        started = time.time()
        got = W.parallel({"a%d" % i: hang for i in range(12)}, 1)
        self.assertLess(time.time() - started, 2.5)
        self.assertEqual(got, {})
        self.assertTrue(all(t.daemon for t in threading.enumerate() if t is not threading.main_thread() and t.name != "MainThread"))


# ───────────────────────────────────────────────────────── 1-2. the pass: what is counted and what is repeated ──
class PassBase(unittest.TestCase):
    """The real main() with the facts and the send replaced: `outcome(now)` -> one of the three outcomes; every try is kept in `self.tries`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = self.home / "env"
        self.env.write_text("SMTP_USER=u\nSMTP_PASSWORD=p\nADMIN_NOTIFICATION_EMAIL=a@b.test\n")
        (self.home / "algo-watch").mkdir()
        self.tries = []
        for p in (mock.patch.dict(os.environ, {"HOME": str(self.home), "WATCH_SMTP_HOST": "127.0.0.1", "WATCH_SMTP_PORT": "9"}),
                  mock.patch.object(W, "state_paths", lambda h, t: (Path(h) / "state.json", self.home / "spare.json"))):
            p.start()
            self.addCleanup(p.stop)

    def seed(self, now, morning_done=True):
        st = W.new_state(now - 60)
        st["last_run"] = now - 60
        st["morning_day"] = W.tk(now).strftime("%Y-%m-%d") if morning_done else "2026-12-01"
        (self.home / "algo-watch" / "state.json").write_text(json.dumps(st))

    def st(self):
        return json.loads((self.home / "algo-watch" / "state.json").read_text())

    def step(self, now, levels, outcome):
        facts = {"target": "prod", "levels": levels}
        if W.tk(now).hour >= 9 and self.st()["morning_day"] != W.tk(now).strftime("%Y-%m-%d"):
            facts["morning"] = {"disk": "40%"}

        def send(cfg, subject, body):
            o = outcome(now)
            self.tries.append((now, subject, o))
            return o
        with mock.patch.object(W, "collect", return_value=facts), mock.patch.object(W, "send_mail", send):
            return W.main(["--target", "prod", "--env-file", str(self.env), "--now", str(now)])

    def accepted(self):
        return [t for t in self.tries if t[2] == ACCEPTED]


class RefusedIsNotCounted(PassBase):
    def test_02_n1_a_refusal_for_three_and_a_half_hours_does_not_eat_the_limit_and_the_letter_comes_after_the_repair(self):
        t0 = at(10)
        self.seed(t0)
        for m in range(0, 4 * 60):
            now = t0 + m * 60
            self.step(now, {"svc:auth": FAIL}, lambda n: REFUSED if n < at(13, 30) else ACCEPTED)
        got = self.accepted()
        self.assertTrue(got and at(13, 30) <= got[0][0] <= at(13, 32), [hm(t[0]) for t in got][:3])      # in the first 2 minutes after the repair
        self.assertEqual(len(self.st()["sent"]), len(got))                   # only what was taken is counted: 0 for the 210 refusals
        self.assertEqual(self.st()["keys"]["svc:auth"]["reported"], 2)

    def test_03_n2_a_morning_that_is_refused_is_tried_every_minute_and_goes_once_then_the_alarm_of_eleven_comes(self):
        t0 = at(8, 50)
        self.seed(t0, morning_done=False)
        for m in range(0, 6 * 60):
            now = t0 + m * 60
            self.step(now, {"svc:auth": FAIL if now >= at(11) else OK}, lambda n: REFUSED if n < at(9, 45) else ACCEPTED)
        got = self.accepted()
        self.assertTrue(got[0][1].startswith("[ALGO] ") and at(9, 45) <= got[0][0] <= at(9, 46), (hm(got[0][0]), got[0][1]))
        self.assertEqual(len([t for t in got if "Всё работает" in t[1]]), 1)
        self.assertTrue(at(11) <= got[1][0] <= at(11, 3), hm(got[1][0]))     # the refusals of the morning did not burn the limit
        self.assertEqual(len(self.st()["sent"]), len(got))

    def test_04_n3_a_morning_that_the_receiver_takes_but_answers_late_goes_once_not_every_minute(self):
        t0 = at(8, 50)
        self.seed(t0, morning_done=False)
        for m in range(0, 5 * 60):
            now = t0 + m * 60
            self.step(now, {"svc:auth": OK}, lambda n: UNCLEAR if n < at(12) else ACCEPTED)
        self.assertEqual(len(self.tries), 1, [(hm(t[0]), t[2]) for t in self.tries])
        self.assertEqual(self.st()["morning_day"], "2026-12-14")
        self.assertEqual(len(self.st()["sent"]), 1)

    def test_05_n3b_an_alarm_that_the_receiver_always_answers_late_is_tried_at_most_every_ten_minutes_and_counted_each_time(self):
        t0 = at(10)
        self.seed(t0)
        for m in range(0, 20 * 60):
            self.step(t0 + m * 60, {"svc:auth": FAIL}, lambda n: UNCLEAR)
        times = [t[0] for t in self.tries]
        self.assertEqual(len(times), W.LIMIT_DAY)                             # a repeat is still made (the letter is not lost) and every try is counted: the limit of the day ends them
        self.assertTrue(all(b - a >= 10 * 60 for a, b in zip(times, times[1:])), "tries closer than 10 minutes")
        self.assertEqual(self.st()["keys"]["svc:auth"]["reported"], 0)        # nothing is told until it is taken for sure

    def test_05b_after_an_unclear_try_nothing_else_goes_for_ten_minutes_not_even_a_new_alarm(self):
        t0 = at(10)
        self.seed(t0)
        for m in (0, 1):
            self.step(t0 + m * 60, {"svc:auth": FAIL}, lambda n: UNCLEAR)
        self.step(t0 + 2 * 60, {"svc:auth": FAIL, "svc:exam": FAIL}, lambda n: ACCEPTED)     # an unclear try was made at m1
        self.step(t0 + 3 * 60, {"svc:auth": FAIL, "svc:exam": FAIL}, lambda n: ACCEPTED)
        self.assertEqual([t[2] for t in self.tries], [UNCLEAR])
        self.step(t0 + 11 * 60, {"svc:auth": FAIL, "svc:exam": FAIL}, lambda n: ACCEPTED)
        self.assertEqual([t[2] for t in self.tries], [UNCLEAR, ACCEPTED])

    def test_06_a_morning_with_a_refused_try_is_not_marked_as_done(self):
        t0 = at(8, 58)
        self.seed(t0, morning_done=False)
        for m in range(0, 5):
            self.step(t0 + m * 60, {}, lambda n: REFUSED)
        self.assertNotEqual(self.st()["morning_day"], "2026-12-14")
        self.assertEqual(self.st()["sent"], [])
        self.assertEqual(len(self.tries), 3)                                   # 09:00, 09:01, 09:02: every minute

    def test_07_the_text_is_counted_before_it_goes_so_that_a_process_killed_in_the_send_still_counts_the_letter_and_the_morning(self):
        t0 = at(8, 59)
        self.seed(t0, morning_done=False)

        def killed(now):
            raise KeyboardInterrupt                                           # not an Exception: nothing after the send runs
        with self.assertRaises(KeyboardInterrupt):
            self.step(t0 + 60, {}, killed)
        self.assertEqual(self.st()["morning_day"], "2026-12-14")
        self.assertEqual(len(self.st()["sent"]), 1)


class RealSink(Scripted):
    taken = 0


class RealSendThroughMain(PassBase):
    """The real send_mail against a receiver through the real main(): the checker's `real_refuse.py` and `quit.py`."""

    def run_passes(self, sink, n, t0, morning):
        self.addCleanup(sink.close)
        self.seed(t0, morning_done=not morning)
        facts = {"target": "prod", "levels": {"svc:auth": FAIL if not morning else OK}}
        for m in range(n):
            now = t0 + m * 60
            f = dict(facts)
            if morning and W.tk(now).hour >= 9 and self.st()["morning_day"] != W.tk(now).strftime("%Y-%m-%d"):
                f["morning"] = {"disk": "40%"}
            with mock.patch.object(W, "collect", return_value=f), mock.patch.dict(os.environ, {"WATCH_SMTP_PORT": str(sink.port)}):
                W.main(["--target", "prod", "--env-file", str(self.env), "--now", str(now)])

    def test_08_real_refuse_a_451_on_the_mail_or_rcpt_line_counts_nothing_in_fifteen_minutes(self):
        for where in (b"MAIL", b"RCPT"):
            sink = RealSink()
            sink.refuse = (where, b"451 4.7.1 daily quota\r\n")
            self.run_passes(sink, 15, at(14, 10), False)
            self.assertEqual(self.st()["sent"], [], where)
            self.assertEqual(sink.taken, 0)
            self.assertEqual(self.st()["keys"]["svc:auth"]["reported"], 0)

    def test_09_quit_421_after_the_letter_was_taken_the_morning_comes_once_in_twenty_minutes(self):
        sink = RealSink()
        sink.quit_reply = b"421 closing\r\n"
        self.run_passes(sink, 20, at(9, 0), True)
        self.assertEqual(sink.taken, 1)
        self.assertEqual(self.st()["morning_day"], "2026-12-14")

    def test_09b_a_receiver_that_answers_after_the_end_of_data_later_than_the_limit_gets_the_morning_once(self):
        sink = RealSink()
        sink.late = 2.5
        with mock.patch.object(W, "MAIL_TIMEOUT", 1):
            self.run_passes(sink, 6, at(9, 0), True)
        self.assertEqual(sink.taken, 1)                                         # the receiver is serial: a second try would have been seen as a second letter


# ───────────────────────────────────────────────────────── 3. instructions: no recreation without the pinned image ──
class Instructions(unittest.TestCase):
    FILES = ("RUNBOOKS.md", "RUNBOOK_INCIDENT.md")

    def text(self, name):
        return (ROOT / "docs" / "engineering" / name).read_text(encoding="utf-8")

    def test_10_the_rollback_of_a_limit_is_not_a_recreation_from_the_old_compose(self):
        for name in self.FILES:
            self.assertNotIn("из прежнего compose", self.text(name), name)
            self.assertIn("docker update", self.text(name), name)
            self.assertRegex(self.text(name), r"прежн\w+ (пар\w+|числ\w+)[^\n]*без перезапуска", name)

    def test_10b_every_up_d_is_next_to_the_pin_of_the_running_image(self):
        for name in self.FILES:
            lines = self.text(name).splitlines()
            for i, line in enumerate(lines):
                if re.search(r"\bup -d\b", line):
                    near = "\n".join(lines[max(0, i - 3):i + 1])
                    self.assertTrue(re.search(r"docker image tag|закреп|§1 п\.3", near), "%s: `up -d` without the pin of the image: %s" % (name, line[:120]))

    def test_11_the_runbook_brings_stage_back_with_the_exact_command(self):
        self.assertIn("docker start $(docker ps -aq --filter name=algo-preview-)", self.text("RUNBOOK_INCIDENT.md"))


# ───────────────────────────────────────────────────────── 4. the refusals of nginx by rate: 429 and 503 alike ──
class RefusalsByRate(unittest.TestCase):
    NOW = at(3, 5, d=19)

    def line(self, minute, status, upstream):
        return '1.1.1.1 - [19/Dec/2026:03:%02d:05 +0500] "GET /api/v1/x HTTP/1.1" %d 5 0.1 "x" "0" "0" "%s" r -' % (minute, status, upstream)

    def judge(self, refusals, status):
        text = [self.line(i % 5, 502, "0.1") for i in range(12)] + [self.line(i % 5, 200, "0.1") for i in range(48)] + [self.line(i % 5, status, "-") for i in range(refusals)]
        minutes, _, _ = W.parse_log("\n".join(text), "prod", self.NOW)
        return W.judge_errors(minutes, self.NOW)[0]

    def test_12_p1_twelve_failures_of_sixty_are_an_alarm_whatever_number_of_refusals_nginx_made_itself(self):
        for status in (503, 429):
            for refusals in (0, 180, 280):
                self.assertEqual(self.judge(refusals, status), 2, (status, refusals))

    def test_12b_a_429_that_a_service_answered_is_still_a_request(self):
        minutes, _, _ = W.parse_log("\n".join(self.line(1, 429, "0.1") for _ in range(10)), "prod", self.NOW)
        self.assertEqual(sum(b["api"] for b in minutes.values()), 10)

    def test_12c_known_lines_of_both_formats_of_the_landing_and_the_start_of_nginx_are_read(self):
        t = "[19/Dec/2026:03:01:05 +0500]"
        for text, want in (('1.2.3.4 - %s "POST /api/v1/public/demo HTTP/2.0" 503 190 0.000 "x" "-"' % t, ("prod", 503, True)),
                           ('1.2.3.4 - %s "POST /api/v1/public/demo HTTP/2.0" 200 190 0.000 "x" "0.1, 0.2"' % t, ("prod", 200, False)),
                           ('1.2.3.4 - %s "GET /api/v1/x HTTP/2.0" 502 190 0.000 "x" "0.0, 0.0" "0.0, -" "0.1 : 0.2" r -' % t, ("prod", 502, False)),
                           ('2a01::1 - %s "GET /api/v1/x HTTP/2.0" 502 190 0.000 "x" "-" "-" "-" r -' % t, ("prod", 502, True))):
            got = W.parse_line(text)
            self.assertEqual((got["family"], got["status"], got["own"]), want, text)
        for text in ("2026/12/19 03:01:05 [warn] 7#7: *1 an upstream response is buffered", "nginx: [warn] conflicting server name", "10-listen-on-ipv6-by-default.sh: info: x"):
            self.assertEqual(W.parse_line(text), "skip", text)


# ───────────────────────────────────────────────────────── 5. limits: only a NEW alarm is hard ──
class Letters:
    """decide() with a delivered letter every time, from a given start; the facts are given by a function of the minute."""

    def __init__(self, t0):
        self.t0, self.mails = t0, []
        self.st = W.new_state(t0 - 60)
        self.st["last_run"] = t0 - 60
        self.st["morning_day"] = W.tk(t0).strftime("%Y-%m-%d")

    def step(self, m, levels):
        now = self.t0 + m * 60
        facts = {"levels": levels}
        if W.tk(now).hour >= 9 and self.st["morning_day"] != W.tk(now).strftime("%Y-%m-%d"):
            facts["morning"] = {"disk": "40%"}
        mail, self.st = W.decide(facts, self.st, now)
        if mail:
            self.st = W.commit_sent(self.st, mail, now)
            self.mails.append((now, mail))

    def about(self, key):
        return [n for n, x in self.mails if any(i["key"] == key for i in x["items"])]


class SoftLimits(unittest.TestCase):
    def test_13_s1_ten_indicators_blink_once_and_the_cabinet_falls_at_1440_its_letter_is_not_later_than_1443(self):
        s = Letters(at(14))
        keys = ["blind:%s" % k for k in W.BLIND] + ["mem", "logread", "mac"]
        for m in range(0, 120):
            lv = {k: ((1, "x") if 4 * i <= m < 4 * i + 2 else OK) for i, k in enumerate(keys)}
            lv["svc:auth"] = FAIL if m >= 40 else OK
            s.step(m, lv)
        first = s.about("svc:auth")[0]
        self.assertLessEqual(first, at(14, 43), hm(first))
        self.assertLessEqual(len([1 for n, x in s.mails if n < at(14, 40) and W.kind_of(x["items"][0]["key"]) != "svc"]), 6 + 1)

    def test_14_a_day_of_blinks_of_one_key_then_the_cabinet_falls_at_0002_the_letter_is_not_later_than_0005(self):
        for key, lvl in (("blind:logs", 1), ("page:console", 2)):
            for bad, good in ((12, 3), (15, 5), (25, 25)):
                s = Letters(at(0, 2, d=14))
                for m in range(0, 24 * 60 + 8):
                    lv = {key: (lvl, "x") if m % (bad + good) < bad else OK, "svc:auth": FAIL if m >= 24 * 60 else OK}
                    s.step(m, lv)
                first = [n for n in s.about("svc:auth")]
                self.assertTrue(first and first[0] <= at(0, 5, d=15), (key, bad, good, first and hm(first[0])))
                self.assertLessEqual(len([1 for n, x in s.mails if n < at(0, 2, d=15)]), 40)

    def test_14b_the_soft_letters_are_at_most_six_an_hour_and_twenty_five_a_day(self):
        s = Letters(at(0, 2))
        for m in range(0, 24 * 60):
            s.step(m, {"blind:logs": (1, "x") if m % 14 < 2 else OK, "blind:disk": (1, "x") if m % 17 < 2 else OK, "logread": (1, "x") if m % 19 < 2 else OK})
        times = [n for n, _ in s.mails]
        self.assertEqual(len(times), 25)                                       # the limit of the day is reached, not passed
        for n in times:
            self.assertLessEqual(len([t for t in times if n - 3600 < t <= n]), 6)
        self.assertLessEqual(len(times), 25)

    def test_14c_a_new_alarm_goes_through_the_soft_limit_but_not_through_the_general_one(self):
        st = W.new_state(at(14) - 60)
        st["morning_day"], st["last_run"] = "2026-12-14", at(14) - 60
        st["soft"] = [at(14) - 60 * i for i in range(1, 7)]                   # six soft letters this hour
        st["sent"] = list(st["soft"])
        mail, st2 = W.decide({"levels": {"svc:auth": FAIL}}, st, at(14))
        mail, st2 = W.decide({"levels": {"svc:auth": FAIL}}, st2, at(14, 1))
        self.assertIsNotNone(mail)
        self.assertEqual(mail["items"][0]["type"], "down")
        st3 = dict(st2, sent=[at(14) - 60 * i for i in range(1, 11)])          # ten letters this hour: the general limit holds even for an alarm
        mail, _ = W.decide({"levels": {"svc:auth": FAIL}}, st3, at(14, 2))
        self.assertIsNone(mail)

    def test_14d_a_recovery_a_repeat_and_a_flap_are_soft(self):
        for items in ([{"type": "up", "level": 0}], [{"type": "repeat", "level": 2}], [{"type": "flap", "level": 2}], [{"type": "event", "level": 1}],
                      [{"type": "down", "level": 1}], [{"type": "escalate", "level": 1}]):
            self.assertFalse(W._hard(items), items)
        for items in ([{"type": "down", "level": 2}], [{"type": "escalate", "level": 2}], [{"type": "up", "level": 0}, {"type": "down", "level": 2}]):
            self.assertTrue(W._hard(items), items)


# ───────────────────────────────────────────────────────── 6. the machine's OOM: its own words, only prod ──
class MachineOom(unittest.TestCase):
    def run_pass(self, target, restart_grows):
        t0 = at(14, 14)
        st = T.seeded(t0)
        mails = []
        for m in range(3):
            ct = {"oom:auth": ("c", 0), "oom:machine": ("host", 1 if m >= 1 else 0)}
            if restart_grows:
                ct["restart:exam"] = ("c2", 1 if m >= 1 else 0)
            mail, st = W.decide({"target": target, "levels": {"svc:auth": OK}, "counters": ct}, st, t0 + m * 60)
            if mail:
                st = W.commit_sent(st, mail, t0 + m * 60)
                mails.append(mail)
        return mails

    def test_15_o1_the_words_name_a_process_outside_the_services_of_prod(self):
        mails = self.run_pass("prod", False)
        self.assertEqual(len(mails), 1)
        self.assertIn("На сервере убит процесс вне сервисов прода (stage, выкладка, служебная задача)", mails[0]["subject"])
        self.assertNotIn("вероятно", mails[0]["body"])
        self.assertNotIn("Не хватило памяти: на машине", mails[0]["subject"] + mails[0]["body"])

    def test_15b_with_a_restart_of_a_service_beside_it_the_cause_is_likely_in_it(self):
        text = " ".join(m["subject"] + m["body"] for m in self.run_pass("prod", True))
        self.assertIn("На сервере убит процесс вне сервисов прода", text)
        self.assertIn("причина, вероятно, в нём", text)
        self.assertIn("Сервис экзаменов и печати", text.split("причина, вероятно, в нём")[1])

    def test_15c_the_stage_watchman_never_tells_about_the_machine_and_does_not_look_at_its_disk_and_memory(self):
        self.assertEqual(self.run_pass("stage", False), [])
        self.assertEqual(self.run_pass("stage", True)[0]["items"][0]["key"], "restart:exam")       # its own services are still told
        fake = T.FakeRun()
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HOME": d}), mock.patch.object(W, "run", fake), mock.patch.object(W, "BACKUP_ROOT", d + "/none"):
            prod = W.collect("prod", T.seeded(), T.T0, "/nonexistent")
            stage = W.collect("stage", T.seeded(), T.T0, "/nonexistent")
        for kind in ("disk", "mem"):                                             # A2: the disk and the memory of the machine are watched by prod only
            self.assertIn(kind, prod["metrics"])
            self.assertNotIn(kind, stage["metrics"])
            self.assertNotIn("blind:" + kind, stage["levels"])
            self.assertIn("blind:" + kind, prod["levels"])


# ───────────────────────────────────────────────────────── 7. the morning letter waits for a clear picture; the title is about alarms ──
class Morning(unittest.TestCase):
    def run_morning(self, facts, standing_since=None):
        t = at(8, 57)
        st = T.seeded(t)
        st["morning_day"] = "2026-12-13"
        sent = []
        for m in range(12):
            f = facts(m - 3)
            if W.tk(t + m * 60).hour >= 9 and st["morning_day"] != "2026-12-14":
                f = dict(f, morning={"disk": "40%"})
            mail, st = W.decide(f, st, t + m * 60)
            if mail:
                st = W.commit_sent(st, mail, t + m * 60)
                sent.append((t + m * 60, mail))
        return [x for x in sent if x[1]["kind"] == "morning"], st

    def test_16_m1_a_page_that_blinks_exactly_at_nine_moves_the_morning_by_a_minute_and_the_title_is_calm(self):
        sent, _ = self.run_morning(lambda k: {"levels": {"svc:auth": OK, "page:login": FAIL if k == 0 else OK}})
        self.assertEqual(hm(sent[0][0]), "14 09:01")
        self.assertEqual(sent[0][1]["subject"], "[ALGO] Всё работает")

    def test_16b_m2_a_shaky_warning_is_not_all_does_not_work_and_the_morning_waits_too(self):
        sent, _ = self.run_morning(lambda k: {"levels": {"svc:auth": OK}, "metrics": {"mem": ((590 if k == 0 else 2000, 10), "доступно 590 МБ")}})
        self.assertEqual(hm(sent[0][0]), "14 09:01")
        self.assertNotIn("Не всё работает", sent[0][1]["subject"])

    def test_16c_m3_a_standing_warning_is_told_as_a_warning_in_the_title_at_nine(self):
        sent, _ = self.run_morning(lambda k: {"levels": {"svc:auth": OK}, "metrics": {"mem": ((590, 10), "доступно 590 МБ")}})
        self.assertEqual(hm(sent[0][0]), "14 09:00")
        self.assertEqual(sent[0][1]["subject"], "[ALGO] Всё работает, есть предупреждения: Мало памяти на сервере")

    def test_16d_the_wait_is_not_longer_than_three_passes(self):
        t = at(9, 0)
        st = T.seeded(t)
        st["morning_day"], st["last_run"] = "2026-12-13", t - 60
        _, st = W.decide({"levels": {"page:login": OK}}, st, t - 60)
        got = []
        for m in range(6):
            mail, st = W.decide({"levels": {"page:login": FAIL if m % 2 == 0 else OK}, "morning": {"disk": "40%"}}, st, t + m * 60)    # a look that fails every second minute
            if mail:
                got.append(m)
                break
        self.assertTrue(got and got[0] <= 3, got)

    def test_16f_after_three_waits_the_morning_goes_with_the_shaky_look_named_in_it(self):
        t = at(9, 0)
        st = T.seeded(t)
        st["morning_day"], st["last_run"], st["morning_wait"] = "2026-12-13", t - 60, 3
        _, st = W.decide({"levels": {"page:login": OK}}, st, t - 60)
        mail, _ = W.decide({"levels": {"page:login": FAIL}, "morning": {"disk": "40%"}}, st, t)
        self.assertIsNotNone(mail)
        self.assertIn("Последняя проверка не прошла", mail["body"])
        self.assertTrue(mail["subject"].startswith("[ALGO] Не всё работает"), mail["subject"])

    def test_16e_a_standing_alarm_and_a_waiting_kill_make_the_title_not_all_works_and_a_warning_alone_does_not(self):
        t = at(9, 0)
        st = T.seeded(t)
        st["morning_day"], st["last_run"] = "2026-12-13", t - 60
        for m in range(2):
            _, st = W.decide({"levels": {"svc:exam": FAIL}}, st, t - 120 + m * 60)
        mail, _ = W.decide({"levels": {"svc:exam": FAIL}, "morning": {"disk": "40%"}}, st, t)
        self.assertTrue(mail["subject"].startswith("[ALGO] Не всё работает — Не работает: Сервис экзаменов"), mail["subject"])


# ───────────────────────────────────────────────────────── 8. the crontab: a failed read after the write puts the saved one back ──
FAKE_CRON = r'''#!/bin/sh
f="$HOME/cron.txt"; n="$HOME/cron.reads"
if [ "$1" = "-l" ]; then
  c=$(cat "$n" 2>/dev/null || echo 0); echo $((c+1)) > "$n"
  if [ "$FAKE_CRON_FAIL_READ" = "$c" ]; then echo "crontab: cannot open spool: Resource temporarily unavailable" >&2; exit 1; fi
  if [ "$FAKE_CRON_EMPTY_READ" = "$c" ]; then echo "no crontab for algo" >&2; exit 1; fi
  [ -f "$f" ] && cat "$f" && exit 0; echo "no crontab for algo" >&2; exit 1
fi
if [ "$FAKE_CRON_FAIL_WRITE" = 1 ]; then echo "crontab: rename: No space left on device" >&2; exit 1; fi
cp "$1" "$f"
'''


class CrontabAfterWrite(Base):
    def setUp(self):
        super().setUp()
        (self.bin / "crontab").write_text(FAKE_CRON)
        (self.home / "algo").mkdir()
        (self.home / "algo" / ".env.staging").write_text("SMTP_USER=u\nSMTP_PASSWORD=p\nADMIN_NOTIFICATION_EMAIL=o@example.test\n")
        self.other = "45 3 * * * reconcile prod\n15 4 * * * reconcile stage\n0 4 * * 0 /home/algo/housekeeping.sh\n"
        (self.home / "cron.txt").write_text(self.other)

    def cron(self):
        return (self.home / "cron.txt").read_text()

    def test_17_e_the_read_after_the_write_fails_the_saved_crontab_is_back_and_the_words_are_true(self):
        p = self.run_script("install_watch.sh", "prod", FAKE_CRON_FAIL_READ="2")           # reads 0 and 1 before the write, read 2 after it
        self.assertEqual(p.returncode, 1)
        self.assertEqual(self.cron(), self.other)
        self.assertNotIn("nothing changed", p.stderr)
        self.assertIn("saved crontab is back", p.stderr)

    def test_17b_f_an_empty_answer_after_the_write_puts_the_saved_one_back(self):
        p = self.run_script("install_watch.sh", "prod", FAKE_CRON_EMPTY_READ="2")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(self.cron(), self.other)
        self.assertIn("saved crontab is back", p.stderr)

    def test_17c_the_same_way_for_remove(self):
        (self.home / "cron.txt").write_text(self.other + "* * * * * timeout -k 5 55 python3 x/algo_watch.py --target prod >/dev/null 2>&1 # algo-watch:prod\n")
        before = self.cron()
        p = self.run_script("install_watch.sh", "prod", "--remove", FAKE_CRON_FAIL_READ="2")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(self.cron(), before)
        self.assertNotIn("nothing changed", p.stderr)
        self.assertIn("saved crontab is back", p.stderr)

    def test_17d_g_a_write_that_failed_is_told_as_it_is_and_the_crontab_stays(self):
        p = self.run_script("install_watch.sh", "prod", FAKE_CRON_FAIL_WRITE="1")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.cron(), self.other)
        self.assertIn("could not write", p.stderr)
        self.assertEqual(list((self.home / "algo-watch").glob("crontab.new.*")), [])             # no file of the failed try is left

    def test_17e_a_mistyped_mode_is_refused_not_taken_for_an_install(self):
        p = self.run_script("install_watch.sh", "prod", "remove")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.cron(), self.other)


# ───────────────────────────────────────────────────────── 10. a failing key in the silence of a flap is told after eight minutes ──
class FlapEnd(unittest.TestCase):
    def test_18_a_key_that_fails_without_a_break_for_eight_minutes_breaks_the_silence_of_the_flap(self):
        s = T.Sim()
        s.run([1, 1, 0, 0, 1, 1, 0, 0] + [1] * 40)
        self.assertEqual([t for _, t in s.types()][:3], [["down"], ["up"], ["flap"]])
        later = [m for m, ml in s.mails if m > 4]
        self.assertEqual(later[0], 16, later[:2])                                  # m8..m16: nine looks, eight minutes; before: m17
        self.assertEqual([i["type"] for i in s.mails[-1][1]["items"]], ["down"])     # OPS-6 5: a new alarm (hard), not a repeat

    def test_18b_a_flicker_inside_the_eight_minutes_keeps_the_silence(self):
        s = T.Sim()
        s.run([1, 1, 0, 0, 1, 1, 0, 0] + [1] * 5 + [0] + [1] * 20)
        self.assertEqual([m for m, _ in s.mails if m > 4][0] > 19, True)


# ───────────────────────────────────────────────────────── 11. the words of a recovery of a service ──
class Words(unittest.TestCase):
    def test_19_a_service_that_works_again_is_told_with_its_own_words_the_others_as_before(self):
        s = T.Sim()
        s.run([1, 1, 0, 0], key="svc:exam")
        subject = s.mails[1][1]["subject"]
        self.assertTrue(subject.startswith("[ALGO] Снова работает: Сервис экзаменов и печати — "), subject)
        self.assertNotIn("Восстановлено", subject)
        self.assertNotIn("Не работает", subject)
        s = T.Sim()
        s.run([1, 1, 0, 0], key="page:login")
        self.assertTrue(s.mails[1][1]["subject"].startswith("[ALGO] Восстановлено: «Не открывается вход в приложение»"), s.mails[1][1]["subject"])


if __name__ == "__main__":
    unittest.main()
