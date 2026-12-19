"""scripts/algo_watch.py: the pure decision function and the log parser (READY1_OPS_SPEC, A3-A8, checks 1-2).

TABLE OF CASES — the expectations were counted by hand, minute by minute, BEFORE the function was written. m<N> = minute N after 06:00 Tashkent (T0).
A state key is «bad» after 2 failures in a row OR 3 failures among the last 10 minutes (a window of observations with ts > now-10 min);
«good» after 2 successes in a row with the 3-of-10 rule not firing. The letter is the difference «in fact» vs «told», one per minute.

| #  | case                                  | minutes                                                  | letters (minute: what)                                       |
|----|---------------------------------------|----------------------------------------------------------|--------------------------------------------------------------|
| 1  | one failure                           | fail m0                                                  | none                                                         |
| 2  | two in a row, then fixed              | fail m3,m4; ok m5,m6                                     | m4 «down, since 06:03»; m6 «up, 06:03 -> 06:05 (2 min)»      |
| 3  | standing alarm                        | fail from m3 on, 8 hours                                 | m4, then every 3 h: m184, m364, m544 (m4+180k)               |
| 4  | standing warning                      | warn from m0 on, 26 hours                                | m1, then m1+1440                                             |
| 5  | disk 81,81,91,91,88,88,86x3, then 76x8| one value a minute from m0                              | m1 warning; m3 alarm; 88 stays alarm (>=87); 86 = fall, silent; m16 «up» (the nine bad minutes leave the window) |
| 6  | 3 of 10 with a period of 3 minutes    | fail m0,3,..,27; ok afterwards                           | m6 «down since 06:00»; m31 «up» (window of m22..m31 has 2 fails) |
| 7  | alternating 1-1                       | F ok F ok F ok F ok ...(m0..m9), then ok                 | m4 «down since 06:00» (3rd failure); m14 «up» (window m5..m14 has 2) |
| 8  | three switches in an hour (flap)      | F F ok ok F F ok ok F F, then ok                         | m1 down; m3 up; m4 «то работает, то нет»; silent; m64 «up»   |
| 9  | mail was down 6 hours                 | A down m0 for good; B down m10..m11, fixed m50; sends fail until m360 | at m360 ONE letter with A only (B was never told: no «восстановлено») |
| 10 | failure inside the pause              | mute 45 min; (a) down m5..m6 and up; (b) down from m40  | (a) none at all; (b) m45 (end of the pause) «down since 06:40» |
| 11 | limit of letters                      | 15 keys fail, one more key each two minutes              | 10 letters inside the first hour; the 11th when the oldest is 1 h old, with ALL waiting keys in one letter |
| 12 | limit of the day                      | 40 letters 23 h ago .. in the state; key down from m1    | none until m60 (the oldest is 24 h old), then the letter     |
| 13 | first minute                          | no state; a failure; a counter 5                         | none (needs 2 failures; a counter has no starting point)     |
| 14 | clock back                            | last_run = now+1000 s                                    | none, last_run = now, no «not working» letter                |
| 15 | gap                                   | passes m0, then m12 (gap 12 min); gap of exactly 5 min   | m12 «Сторож не работал с 06:00 до 06:12 (сервер лежал или был перегружен)»; exactly 300 s: none |
| 16 | event 13.12                           | oom_kill 1 at m0, 10 at m1; RestartCount 0 all the time | m1 letter: 9 kills (the old rule «2 in a row» missed it)     |
| 17 | event repeats                         | oom +1 at m0, m60, m120, m180                            | m1 (1 time); m181 (3 times in one letter: 3 h after m1)      |
| 18 | restart counters                      | id A: 3 -> 4 ; id B (recreated) 0 ; same id 5 -> 2       | event only for 3 -> 4                                        |
| 19 | 500 once a day per path               | 500 on a path at m0, m10, m1450                          | m1 (a minute is counted when complete); m1441 (the hit of m10 waited a day); the hit of m1450 waits again |
| 20 | warning -> alarm                      | disk 81,81 (warning), then 91,91                         | m1 warning; m3 alarm                                         |
| 21 | morning letter                        | 08:59 -> none; 09:00 -> one; 09:01 -> none; next day 09:00 | exactly one a day; in the pause and over the limit it still goes |
| 22 | zone of the machine                   | the same epochs with TZ=UTC and TZ=Asia/Tashkent         | the same morning minute (04:00 UTC = 09:00 Tashkent)         |
| 23 | midnight with a standing backup alarm | fails 23:00, 23:01; no fact until 05:00; ok 05:00, 05:01 | 23:01 down; 02:01 repeat (3 h); 05:01 up (not a repeat); nothing at midnight |
| 24 | sticky state after a failed send      | decide twice without commit                              | the same letter twice, commit once -> the next minute none   |
"""
import os
import time
import unittest
from datetime import datetime
from pathlib import Path

import importlib.util
import sys

SPEC = importlib.util.spec_from_file_location("algo_watch", Path(__file__).resolve().parents[1] / "scripts" / "algo_watch.py")
W = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(W)

T0 = int(datetime(2026, 12, 14, 6, 0, tzinfo=W.TK).timestamp())
FAIL, OK = (2, "не отвечает"), (0, "ок")


def seeded(now=T0):
    st = W.new_state(now - 60)
    st["morning_day"] = W.tk(now).strftime("%Y-%m-%d")        # the morning letter is not the subject of most cases
    st["last_run"] = now - 60
    return st


class Sim:
    def __init__(self, st=None):
        self.st = st or seeded()
        self.mails = []                                         # (minute, mail)
        self.m = -1

    def step(self, facts=None, deliver=True, minute=None):
        self.m = self.m + 1 if minute is None else minute
        now = T0 + self.m * 60
        mail, self.st = W.decide(facts or {}, self.st, now)
        if mail and deliver:
            self.st = W.commit_sent(self.st, mail, now)
            self.mails.append((self.m, mail))
        return mail

    def run(self, seq, key="svc:exam", lvl=FAIL):
        for v in seq:
            self.step({"levels": {key: lvl if v else OK}})
        return self

    def at(self):
        return [m for m, _ in self.mails]

    def types(self):
        return [(m, [i["type"] for i in ml["items"]]) for m, ml in self.mails]


class Hysteresis(unittest.TestCase):
    def test_01_one_failure_is_silent(self):
        s = Sim().run([1, 0, 0, 0, 0])
        self.assertEqual(s.mails, [])

    def test_02_two_in_a_row_then_fixed(self):
        s = Sim()
        s.run([0, 0, 0, 1, 1, 0, 0])
        self.assertEqual(s.types(), [(4, ["down"]), (6, ["up"])])
        down, up = s.mails[0][1]["items"][0], s.mails[1][1]["items"][0]
        self.assertEqual(down["since"], T0 + 3 * 60)
        self.assertEqual((up["since"], up["until"]), (T0 + 3 * 60, T0 + 5 * 60))
        self.assertIn("с 06:03", s.mails[0][1]["subject"])
        self.assertIn("06:03–06:05 (2 мин)", s.mails[1][1]["subject"])

    def test_03_standing_alarm_repeats_every_three_hours(self):
        s = Sim()
        s.run([0, 0, 0, 1] + [1] * 541)
        self.assertEqual(s.at(), [4, 184, 364, 544])
        self.assertEqual([i["type"] for _, m in s.mails[1:] for i in m["items"]], ["repeat"] * 3)

    def test_04_standing_warning_repeats_once_a_day(self):
        s = Sim()
        s.run([1] * 1500, key="disk", lvl=(1, "x"))
        self.assertEqual(s.at(), [1, 1 + 1440])

    def test_05_disk_81_91_with_margins(self):
        s = Sim()
        seq = [81, 81, 91, 91, 88, 88, 86, 86, 86] + [76] * 8
        for v in seq:
            s.step({"metrics": {"disk": (v, "место занято на %d%%" % v)}})
        self.assertEqual(s.types(), [(1, ["down"]), (3, ["escalate"]), (16, ["up"])])
        # 76 is good at once, but nine failing minutes stay in the 10-minute window until m16 (the 3-of-10 rule is the price of silence on a flicker)
        self.assertEqual([m["items"][0]["level"] for _, m in s.mails], [1, 2, 0])
        self.assertEqual(s.st["keys"]["disk"]["actual"], 0)

    def test_06_failure_every_three_minutes_is_caught_by_three_of_ten(self):
        s = Sim()
        s.run([1 if i % 3 == 0 and i < 28 else 0 for i in range(40)])
        self.assertEqual(s.types(), [(6, ["down"]), (31, ["up"])])
        self.assertEqual(s.mails[0][1]["items"][0]["since"], T0)

    def test_07_alternating_one_one(self):
        s = Sim()
        s.run([1, 0, 1, 0, 1, 0, 1, 0, 1, 0] + [0] * 20)
        # failures at m0,2,4,6,8: the window of m5..m14 has m6,m8 only -> good at m14 (two good minutes in a row and the 3-of-10 rule silent)
        self.assertEqual(s.types(), [(4, ["down"]), (14, ["up"])])

    def test_08_three_switches_in_an_hour_make_one_letter_and_an_hour_of_silence(self):
        s = Sim()
        s.run([1, 1, 0, 0, 1, 1, 0, 0, 1, 1] + [0] * 80)
        self.assertEqual(s.types(), [(1, ["down"]), (3, ["up"]), (4, ["flap"]), (64, ["up"])])
        self.assertIn("то работает, то нет", s.mails[2][1]["subject"])

    def test_09_mail_was_down_six_hours_one_letter_about_what_is_now(self):
        s = Sim()
        calls = []
        for m in range(0, 361):
            facts = {"levels": {"svc:auth": FAIL, "svc:content": FAIL if 10 <= m <= 11 else OK}}
            mail = s.step(facts, deliver=(m == 360))
            if mail and m < 360:
                calls.append(m)
        self.assertEqual(s.at(), [360])
        keys = [i["key"] for i in s.mails[0][1]["items"]]
        self.assertEqual(keys, ["svc:auth"])
        self.assertEqual(s.mails[0][1]["items"][0]["since"], T0)
        self.assertEqual(calls[:1], [1])                                  # a letter was prepared every minute, never told

    def test_10_failure_inside_the_pause_is_silent(self):
        s = Sim()
        s.st["mute_until"] = T0 + 45 * 60
        s.run([1 if 5 <= m <= 6 else 0 for m in range(60)])
        self.assertEqual(s.mails, [])

    def test_10b_failure_standing_at_the_end_of_the_pause_is_told_when_it_ends(self):
        s = Sim()
        s.st["mute_until"] = T0 + 45 * 60
        s.run([1 if m >= 40 else 0 for m in range(60)])
        self.assertEqual(s.types(), [(45, ["down"])])
        self.assertEqual(s.mails[0][1]["items"][0]["since"], T0 + 40 * 60)

    def test_11_limit_ten_letters_an_hour_then_everything_waiting_in_one_letter(self):
        s = Sim()
        for m in range(0, 61):
            lv = {"svc:k%d" % i: (FAIL if m >= i * 2 else OK) for i in range(15)}
            s.step({"levels": lv})
        first_hour = [m for m in s.at() if m < 61]
        self.assertEqual(len(first_hour), 10)
        s.step({"levels": {"svc:k%d" % i: FAIL for i in range(15)}}, minute=61)
        later = [m for m in s.at() if m > 60]
        self.assertEqual((first_hour, later), (list(range(1, 20, 2)), [61]))
        self.assertEqual(len(s.mails[-1][1]["items"]), 5)
        told = {i["key"] for _, ml in s.mails for i in ml["items"]}
        self.assertEqual(len(told), 15)

    def test_12_limit_forty_letters_a_day(self):
        s = Sim()
        s.st["sent"] = [T0 - 23 * 3600 + i for i in range(40)]            # the oldest of the 40 is 24 h old at m60
        for m in range(0, 60):
            self.assertIsNone(s.step({"levels": {"svc:a": FAIL}}), m)
        self.assertIsNotNone(s.step({"levels": {"svc:a": FAIL}}))
        self.assertEqual(s.at(), [60])

    def test_13_first_minute(self):
        mail, st = W.decide({"levels": {"svc:a": FAIL}, "counters": {"oom:exam": ("c1", 5)}}, None, T0)
        self.assertIsNone(mail)
        self.assertEqual(st["counters"]["oom:exam"], ["c1", 5])

    def test_14_clock_back_is_a_silent_new_starting_point(self):
        st = seeded()
        st["last_run"] = T0 + 1000
        mail, st2 = W.decide({"levels": {"svc:a": OK}}, st, T0)
        self.assertIsNone(mail)
        self.assertEqual(st2["last_run"], T0)
        self.assertEqual(st2["events"].get("gap"), None)

    def test_15_gap_over_five_minutes(self):
        s = Sim()
        s.step({}, minute=0)
        s.step({}, minute=12)
        self.assertEqual(s.types(), [(12, ["event"])])
        self.assertIn("с 06:00 до 06:12", s.mails[0][1]["subject"])
        s2 = Sim()
        s2.step({}, minute=0)
        s2.step({}, minute=5)                                            # exactly 300 s is not «more than 5 minutes»
        self.assertEqual(s2.mails, [])

    def test_16_event_of_13_12_oom_one_to_ten_with_no_restart(self):
        s = Sim()
        s.step({"counters": {"oom:exam": ("c1", 1), "restart:exam": ("c1", 0)}})
        mail = s.step({"counters": {"oom:exam": ("c1", 10), "restart:exam": ("c1", 0)}})
        self.assertIsNotNone(mail)
        it = mail["items"][0]
        self.assertEqual((it["key"], it["count"]), ("oom:exam", 9))
        self.assertIn("9 раз", mail["subject"])

    def test_17_event_is_told_once_per_three_hours_with_the_number_of_repeats(self):
        s = Sim()
        s.step({"counters": {"oom:exam": ("c1", 0)}})
        n = 0
        for m in range(1, 200):
            if m in (1, 60, 120, 180):
                n += 1
            s.step({"counters": {"oom:exam": ("c1", n)}})
        self.assertEqual(s.at(), [1, 181])
        self.assertEqual([m["items"][0]["count"] for _, m in s.mails], [1, 3])

    def test_18_restart_counters_new_container_and_smaller_counter_are_starting_points(self):
        st = seeded()
        _, st = W.decide({"counters": {"restart:a": ("A", 3), "restart:b": ("B", 5), "restart:c": ("C", 5)}}, st, T0)
        mail, st = W.decide({"counters": {"restart:a": ("A", 4), "restart:b": ("B2", 0), "restart:c": ("C", 2)}}, st, T0 + 60)
        self.assertEqual([i["key"] for i in mail["items"]], ["restart:a"])

    def test_19_error_500_once_a_day_per_path(self):
        s = Sim()
        hits = (0, 10, 1450)
        for m in range(0, 1500):                                           # the collector hands the last minutes every time
            s.step({"minutes": {T0 + k * 60: {"api": 1, "e5": 1, "e500": {"/api/v1/pay": 1}} for k in hits if m - 5 <= k <= m}})
        self.assertEqual(s.at(), [1, 1441])                                # told at m1; the hit of m10 waits for the day; the one of m1450 waits for the next

    def test_20_warning_then_alarm(self):
        s = Sim()
        for v in (81, 81, 91, 91):
            s.step({"metrics": {"disk": (v, "")}})
        self.assertEqual(s.types(), [(1, ["down"]), (3, ["escalate"])])

    def test_24_a_failed_send_keeps_the_letter_until_it_is_sent(self):
        s = Sim()
        s.step({"levels": {"svc:a": FAIL}})
        a = s.step({"levels": {"svc:a": FAIL}}, deliver=False)
        b = s.step({"levels": {"svc:a": FAIL}}, deliver=False)
        self.assertEqual(a["subject"], b["subject"])
        self.assertIsNotNone(s.step({"levels": {"svc:a": FAIL}}))
        self.assertIsNone(s.step({"levels": {"svc:a": FAIL}}))


class Morning(unittest.TestCase):
    def day(self, h, mnt=0, d=14):
        return int(datetime(2026, 12, d, h, mnt, tzinfo=W.TK).timestamp())

    def test_21_one_morning_letter_a_day_outside_the_pause_and_the_limit(self):
        st = W.new_state(self.day(8, 50))
        st["last_run"] = self.day(8, 57)
        got = []
        facts = {"morning": {"disk": "место занято на 40%"}}
        for h, mnt in ((8, 58), (8, 59), (9, 0), (9, 1), (9, 2)):
            mail, st = W.decide(facts, st, self.day(h, mnt))
            if mail:
                st = W.commit_sent(st, mail, self.day(h, mnt))
                got.append((h, mnt, mail["subject"]))
        self.assertEqual(got, [(9, 0, "[ALGO] Всё работает")])
        st["last_run"] = self.day(8, 59, d=15)
        mail, st = W.decide(facts, st, self.day(9, 0, d=15))
        self.assertIsNotNone(mail)
        # in a pause and over the limit it still goes
        st2 = W.new_state(self.day(8, 50))
        st2["last_run"] = self.day(8, 59)
        st2["mute_until"] = self.day(11)
        st2["sent"] = [self.day(8, 50) - i for i in range(40)]
        mail, _ = W.decide(facts, st2, self.day(9, 0))
        self.assertIsNotNone(mail)

    def test_21b_something_down_is_in_the_title_instead_of_all_works(self):
        now = self.day(9, 0)
        st = W.new_state(now - 600)
        st["last_run"] = now - 180
        for i in range(2):
            _, st = W.decide({"levels": {"svc:exam": FAIL}}, st, now - 120 + i * 60)
        mail, st = W.decide({"morning": {"disk": "40%"}, "levels": {"svc:exam": FAIL}}, st, now)
        self.assertEqual(mail["subject"], "[ALGO] Не всё работает — Не работает: Сервис экзаменов и печати")
        self.assertIn("Сбоев за сутки: 1", mail["body"])

    def test_22_zone_of_the_machine_does_not_change_the_morning_minute(self):
        old = os.environ.get("TZ")
        try:
            for tz in ("UTC", "Asia/Tashkent", "America/New_York"):
                os.environ["TZ"] = tz
                time.tzset()
                st = W.new_state(0)
                m1, _ = W.decide({"morning": {}}, st, int(datetime(2026, 12, 14, 3, 59, tzinfo=W.timezone.utc).timestamp()))
                m2, _ = W.decide({"morning": {}}, st, int(datetime(2026, 12, 14, 4, 0, tzinfo=W.timezone.utc).timestamp()))
                self.assertEqual((m1, m2 is not None), (None, True), tz)
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()

    def test_23_midnight_with_a_standing_backup_alarm(self):
        start = int(datetime(2026, 12, 14, 23, 0, tzinfo=W.TK).timestamp())
        st = W.new_state(start - 60)
        st["morning_day"] = "2026-12-15"
        st["last_run"] = start - 60
        out = []
        for i in range(0, 6 * 60 + 5):
            now = start + i * 60
            local = W.tk(now)
            if i < 2:
                facts = {"levels": {"backup": FAIL}}
            elif local.day == 15 and local.hour >= 5:
                facts = {"levels": {"backup": OK}}                          # the collector gives a verdict only from 05:00
            else:
                facts = {}
            mail, st = W.decide(facts, st, now)
            if mail:
                st = W.commit_sent(st, mail, now)
                out.append((local.strftime("%d %H:%M"), [i["type"] for i in mail["items"]]))
        self.assertEqual(out, [("14 23:01", ["down"]), ("15 02:01", ["repeat"]), ("15 05:01", ["up"])])


class Parser(unittest.TestCase):
    NEW = '203.0.113.5 - [14/Dec/2026:10:05:03 +0500] "GET /api/v1/payments/123/summary?x=1 HTTP/2.0" 502 150 0.002 "Mozilla/5.0" "0.000" "-" "0.001" abc123 -'
    OLD = '203.0.113.5 - [14/Dec/2026:10:05:03 +0500] "POST /api/v1/auth/login HTTP/1.1" 500 150 0.5 "Mozilla/5.0 (X11)"'
    LAND = '203.0.113.5 - [14/Dec/2026:10:05:03 +0500] "GET /api/v1/public/x HTTP/1.1" 200 15 0.001 "curl/8"'
    MAIN = '203.0.113.5 - - [14/Dec/2026:10:05:03 +0500] "GET /api/v1/auth/me HTTP/1.1" 504 0 "-" "Mozilla/5.0" "198.51.100.1" req_id=abc'
    JSON = '{"time":"2026-12-14T10:05:03+05:00","request_id":"x","host":"stage.algolab.me","method":"GET","uri":"/api/v1/auth/me?q=1","status":500,"request_time":0.1,"bytes":1,"upstream_connect_time":"0.0","upstream_header_time":"0.0","upstream_response_time":"0.1","cache":"-"}'

    def test_all_five_formats_are_read(self):
        got = [W.parse_line(x) for x in (self.NEW, self.OLD, self.LAND, self.MAIN, self.JSON)]
        self.assertTrue(all(isinstance(g, dict) for g in got))
        self.assertEqual([g["status"] for g in got], [502, 500, 200, 504, 500])
        self.assertEqual([g["family"] for g in got], ["prod"] * 4 + ["stage"])
        self.assertEqual({g["ts"] for g in got}, {int(datetime(2026, 12, 14, 5, 5, 3, tzinfo=W.timezone.utc).timestamp())})
        self.assertEqual(got[0]["path"], "/api/v1/payments/123/summary")
        self.assertEqual(W.norm_path("/api/v1/payments/123/x/0b9f1e2a-1111-2222-3333-444455556666"), "/api/v1/payments/N/x/ID")

    def test_unknown_and_error_log_lines(self):
        self.assertIsNone(W.parse_line("garbage line"))
        self.assertEqual(W.parse_line("2026/12/14 10:05:03 [error] 1#1: *1 upstream timed out"), "skip")

    def test_stage_lines_never_reach_prod_and_back(self):
        text = "\n".join([self.JSON] * 8 + [self.NEW] * 2)
        prod, _, _ = W.parse_log(text, "prod", T0)
        stage, _, _ = W.parse_log(text, "stage", T0)
        self.assertEqual(sum(b["api"] for b in prod.values()), 2)
        self.assertEqual(sum(b["api"] for b in stage.values()), 8)

    def test_unknown_share_is_reported(self):
        _, share, lines = W.parse_log("\n".join(["junk"] * 3 + [self.NEW] * 7), "prod", T0)
        self.assertEqual((round(share, 1), lines), (0.3, 10))

    def _lines(self, files, api, bad, refusals=0, start=T0 + 3600):
        """2000 static files and `api` requests to /api/, `bad` of them 502 spread over 5 complete minutes before start+300+..."""
        out = []
        def line(ts, path, status, ur):
            t = datetime.fromtimestamp(ts, W.TK).strftime("%d/%b/%Y:%H:%M:%S +0500")
            return '203.0.113.5 - [%s] "GET %s HTTP/2.0" %d 10 0.01 "Mozilla" "0.0" "0.0" "%s" r - ' % (t, path, status, ur)
        for i in range(files):
            out.append(line(start + i % 300, "/_next/static/a%d.js" % i, 200, "0.001").rstrip())
        for i in range(api):
            out.append(line(start + i * 300 // max(api, 1), "/api/v1/x", 502 if i < bad else 200, "0.01").rstrip())
        for i in range(refusals):
            out.append(line(start + i % 300, "/api/v1/auth/login", 503, "-").rstrip())
        return "\n".join(out), start

    def test_2000_files_and_150_api_requests_half_failing_is_an_alarm(self):
        text, start = self._lines(2000, 150, 75)
        minutes, _, _ = W.parse_log(text, "prod", start)
        level, msg = W.judge_errors(minutes, start + 300 + 30)
        self.assertEqual(level, 2, msg)
        self.assertIn("75 из 150", msg)

    def test_280_refusals_by_rate_are_silent(self):
        text, start = self._lines(0, 100, 0, refusals=280)
        minutes, _, _ = W.parse_log(text, "prod", start)
        self.assertEqual(W.judge_errors(minutes, start + 300 + 30)[0], 0)

    def test_error_rule_needs_five_percent_and_two_minutes(self):
        # 5 failures of 1000 requests: 0.5 % -> no
        text, start = self._lines(0, 1000, 5)
        minutes, _, _ = W.parse_log(text, "prod", start)
        self.assertEqual(W.judge_errors(minutes, start + 330)[0], 0)
        # 6 failures of 60 requests all inside one minute -> no (one minute only)
        one = {start: {"api": 60, "e5": 6, "e500": {}}}
        self.assertEqual(W.judge_errors(one, start + 90)[0], 0)
        two = {start: {"api": 30, "e5": 3, "e500": {}}, start + 60: {"api": 30, "e5": 3, "e500": {}}}
        self.assertEqual(W.judge_errors(two, start + 150)[0], 2)

    def test_the_watchman_own_requests_are_not_counted(self):
        own = self.NEW.replace("Mozilla/5.0", "algo-watch/1")
        m, _, _ = W.parse_log(own, "prod", T0)
        self.assertEqual(m, {})


class Judges(unittest.TestCase):
    FILES = {"content": 1000, "diagnostic": 1000, "exam": 1000, "auth": 1000}

    def test_backup(self):
        base = {"today": True, "part": None, "files": dict(self.FILES), "prev": dict(self.FILES), "sums": "ok"}
        self.assertEqual(W.judge_backup(base)[0], 0)
        self.assertIsNone(W.judge_backup(dict(base, part=600)))                   # a copy is still running (a `.part` of today, 10 minutes old): not judged
        self.assertEqual(W.judge_backup(dict(base, part=3 * 3600))[0], 2)         # the same file 3 hours old: the copy is not finished
        self.assertEqual(W.judge_backup(dict(base, today=False))[0], 2)
        self.assertEqual(W.judge_backup(dict(base, files=dict(self.FILES, exam=0)))[0], 2)
        self.assertEqual(W.judge_backup(dict(base, sums="bad"))[0], 2)
        self.assertEqual(W.judge_backup(dict(base, files=dict(self.FILES, auth=499)))[0], 1)
        self.assertEqual(W.judge_backup(dict(base, files=dict(self.FILES, auth=500)))[0], 0)

    def test_reconcile(self):
        now = T0
        ok = {"started": now - 3 * 3600, "finished": now - 3 * 3600 + 60, "status": "clean"}
        self.assertEqual(W.judge_reconcile(ok, now)[0], 0)
        self.assertEqual(W.judge_reconcile(dict(ok, started=now - 27 * 3600), now)[0], 2)
        self.assertEqual(W.judge_reconcile(dict(ok, finished=0), now)[0], 2)
        self.assertEqual(W.judge_reconcile(dict(ok, status="failed"), now)[0], 2)
        self.assertEqual(W.judge_reconcile(None, now)[0], 2)

    def test_mac(self):
        self.assertEqual(W.judge_mac(T0 - 2 * 86400, T0 - 9 * 86400, T0)[0], 0)
        self.assertEqual(W.judge_mac(T0 - 4 * 86400, T0 - 9 * 86400, T0)[0], 1)
        self.assertEqual(W.judge_mac(None, T0 - 2 * 86400, T0)[0], 0)           # no mark: counted from the day of the install
        self.assertEqual(W.judge_mac(None, T0 - 4 * 86400, T0)[0], 1)


class Env(unittest.TestCase):
    def test_quotes_and_spaces(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "env"
            p.write_text("# c\nSMTP_USER = 'user name'\nexport SMTP_PASSWORD=\"p ass#word\"\nADMIN_NOTIFICATION_EMAIL=a@b.c # note\nWATCH_EMAIL=\nBAD LINE\n", encoding="utf-8")
            e = W.load_env(p)
            self.assertEqual((e["SMTP_USER"], e["SMTP_PASSWORD"], e["ADMIN_NOTIFICATION_EMAIL"]), ("user name", "p ass#word", "a@b.c"))
            cfg = W.mail_config(p, {})
            self.assertEqual(cfg["to"], "a@b.c")                                  # an empty WATCH_EMAIL falls back to ADMIN_NOTIFICATION_EMAIL
            self.assertEqual(W.mail_config(p, {"WATCH_SMTP_HOST": "127.0.0.1", "WATCH_SMTP_PORT": "2525"})["port"], 2525)


class Words(unittest.TestCase):
    def test_every_kind_has_text_and_a_row(self):
        for key in ("svc:exam", "restart:auth", "nodb:content", "cabinet", "page:login", "errors", "500:/api/v1/x", "oom:machine", "mem", "disk", "backup",
                    "reconcile", "mac", "cert", "logread", "docker", "gap", "reset", "svc:auth-db", "svc:nginx"):
            title, sees, first, row = W.info_for(key)
            self.assertTrue(title and sees and first and row, key)

    def test_the_letter_names_what_when_what_the_centre_sees_and_what_to_do(self):
        s = Sim()
        s.run([1, 1], key="page:login")
        sub, body = s.mails[0][1]["subject"], s.mails[0][1]["body"]
        self.assertEqual(sub, "[ALGO] Не открывается вход в приложение — с 06:00")
        for part in ("Что увидит центр:", "Что сделать первым:", "Техническое имя: page:login"):
            self.assertIn(part, body)
        self.assertTrue(body.split("\n\n")[0].splitlines()[-1].startswith("  Техническое имя"))     # the technical name is the last line of the item

    def test_stage_subject_has_the_marker(self):
        mail, _ = W.decide({"target": "stage", "levels": {"svc:exam": FAIL}}, W.decide({"target": "stage", "levels": {"svc:exam": FAIL}}, seeded(), T0)[1], T0 + 60)
        self.assertTrue(mail["subject"].startswith("[stage] "))


sys.path.insert(0, str(Path(__file__).resolve().parent))
from watch_docker_fake import inspect_answer  # noqa: E402


class FakeRun:
    """A replacement of W.run for collect(): answers like the machine does; `slow` = {marker of the command: seconds} makes a call hang; `fail` = markers that answer with an error."""

    def __init__(self, slow=None, fail=(), nodb_bad=(), **docker):
        self.slow, self.fail, self.nodb_bad, self.calls, self.docker = slow or {}, set(fail), set(nodb_bad), [], docker     # docker: down=, missing=, unhealthy=, dead= ... (tests/watch_docker_fake.py)

    def __call__(self, cmd, timeout, text=None):
        import subprocess
        line = " ".join(cmd)
        self.calls.append((line, timeout))
        for marker, seconds in self.slow.items():
            if marker in line:
                time.sleep(seconds)
        for marker in self.fail:
            if marker in line:
                return 1, "", "error"
        if cmd[:2] == ["docker", "inspect"]:
            return inspect_answer(cmd[2:], **self.docker)
        if cmd[:2] == ["docker", "exec"] and "curl" in cmd:
            svc = cmd[2].split("-")[-1]
            return 0, ('{"status":"ok"}\n200' if svc == "content" else "x\n200") if svc not in self.nodb_bad else "x\n503", ""
        if cmd[:2] == ["docker", "exec"] and "psql" in cmd:
            return 0, "%d|%d|clean|\n" % (T0 - 3 * 3600, T0 - 3 * 3600 + 60), ""
        if cmd[:2] == ["docker", "logs"]:
            return 0, "", ""
        if cmd[0] == "curl":
            return 0, "401 0.01" if cmd[-1].endswith("/auth/me") else "200 0.05", ""
        if cmd[0] == "df":
            return 0, "Filesystem 1 Used Available Capacity Mounted on\n/dev/x 100 40 60 40% /\n", ""
        if cmd[0] == "free":
            return 0, "              total used free shared buff/cache available\nMem: 7900 3000 1000 100 3900 3900\nSwap: 2047 985 1062\n", ""
        if cmd[:2] == ["openssl", "s_client"]:
            return 0, "-----BEGIN CERTIFICATE-----", ""
        if cmd[:2] == ["openssl", "x509"]:
            return 0, "notAfter=Feb 20 00:00:00 2027 GMT", ""
        raise AssertionError(line)


class Collect(unittest.TestCase):
    """collect() in the process, with a replaced `run` and a temporary HOME: the checks answer, or the watchman says that it is blind."""

    def collect(self, fake, **limits):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            st = seeded()
            with mock.patch.dict(os.environ, {"HOME": d}), mock.patch.object(W, "run", fake), mock.patch.object(W, "BACKUP_ROOT", d + "/none"), \
                    mock.patch.dict(W.__dict__, limits):
                started = time.time()
                facts = W.collect("prod", st, T0, "/nonexistent")
                return facts, time.time() - started

    def test_nodb_of_the_four_services_is_asked_in_parallel_each_its_own(self):
        facts, spent = self.collect(FakeRun(slow={"exec algo-staging-": 0.4}, nodb_bad=("exam",)))
        self.assertLess(spent, 1.2)                                       # four calls of 0.4 s one after another would take 1.6 s
        self.assertEqual({k: v[0] for k, v in facts["levels"].items() if k.startswith("nodb:")},
                         {"nodb:auth": 0, "nodb:diagnostic": 0, "nodb:exam": 2, "nodb:content": 0})

    def test_nodb_without_an_answer_by_the_deadline_is_an_alarm_for_that_service_only(self):
        facts, _ = self.collect(FakeRun(slow={"exec algo-staging-diagnostic ": 3}), WHOLE_CHECK=0.6)
        got = {k: v[0] for k, v in facts["levels"].items() if k.startswith("nodb:")}
        self.assertEqual(got, {"nodb:auth": 0, "nodb:diagnostic": 2, "nodb:exam": 0, "nodb:content": 0})

    def test_a_check_that_did_not_answer_by_the_deadline_is_blind(self):
        facts, _ = self.collect(FakeRun(slow={"logs --since 5m": 3, "df -P /": 3}), FIRST_GROUP=0.6)
        lv = facts["levels"]
        self.assertEqual(lv["blind:logs"][0], 1)
        self.assertEqual(lv["blind:logs"][1], "не удалось проверить: не успела к сроку")
        self.assertEqual(lv["blind:disk"][0], 1)
        for key in ("blind:external", "blind:mem", "blind:cert", "blind:backup", "blind:reconcile"):
            self.assertEqual(lv[key][0], 0, key)                          # answered: observed as good, so that the streak can end

    def test_a_check_that_returned_an_error_is_blind(self):
        facts, _ = self.collect(FakeRun(fail=("logs --since 5m", "psql", "free -m", "x509")))
        lv = facts["levels"]
        for key in ("blind:logs", "blind:reconcile", "blind:mem", "blind:cert"):
            self.assertEqual(lv[key][0], 1, key)
        self.assertNotIn("reconcile", lv)
        self.assertNotIn("mem", facts["metrics"])
        for key in ("blind:disk", "blind:external"):
            self.assertEqual(lv[key][0], 0, key)

    def test_the_two_groups_and_the_mail_fit_into_the_minute(self):
        self.assertEqual((W.FIRST_GROUP, W.WHOLE_CHECK, W.MAIL_TIMEOUT), (25, 35, 15))
        cron = (Path(__file__).resolve().parents[1] / "scripts" / "install_watch.sh").read_text()
        import re
        kill = int(re.search(r"timeout -k 5 (\d+) python3", cron).group(1))
        self.assertLess(W.WHOLE_CHECK + W.MAIL_TIMEOUT, kill)
        self.assertLessEqual(W.FIRST_GROUP, W.WHOLE_CHECK)

    def test_the_letter_waits_for_the_mail_server_no_longer_than_the_constant(self):
        from unittest import mock
        with mock.patch.object(W.smtplib, "SMTP") as smtp:
            W.send_mail({"host": "127.0.0.1", "port": 1, "from": "a@b.c", "to": "d@e.f", "user": "", "password": ""}, "s", "b")
        self.assertEqual(smtp.call_args.kwargs["timeout"], W.MAIL_TIMEOUT)


class Ops2Words(unittest.TestCase):
    def test_databases_and_fast_memory_have_plain_names(self):
        want = {"auth": "кабинета", "diagnostic": "диагностики", "exam": "экзаменов", "content": "банка задач"}
        for svc, who in want.items():
            self.assertEqual(W.info_for("svc:%s-db" % svc)[0], "Не работает: База %s" % who)
            self.assertEqual(W.info_for("svc:%s-redis" % svc)[0], "Не работает: Быстрая память %s" % who)
        for name, sees in W.SVC.values():
            self.assertNotRegex(name + sees, r"«(auth|diagnostic|exam|content)»|База данных")

    def test_blind_key_has_words_and_a_row(self):
        title, sees, first, row = W.info_for("blind:logs")
        self.assertEqual(title, "Сторож не видит: журнал ошибок сайта")
        self.assertTrue(sees and first and row == "blind")

    def test_the_restored_letter_ends_with_what_it_was_not_with_the_technical_name(self):
        s = Sim()
        s.run([1, 1], key="page:login", lvl=(2, "https://app.algolab.me/login: код 502, 0.0 с"))
        s.run([0, 0], key="page:login")
        body = s.mails[1][1]["body"]
        item = body.split("\n\n— сторож")[0]
        self.assertTrue(item.splitlines()[0].startswith("Восстановлено: «Не открывается вход в приложение»"))
        self.assertEqual(item.splitlines()[-1], "  Что было: страница не открывается или открывается дольше 10 секунд")
        self.assertNotIn("Техническое имя", item)
        self.assertNotIn("502", body)


class Ops2State(unittest.TestCase):
    def test_event_keys_without_waiting_hits_and_older_than_two_days_are_dropped(self):
        st = seeded()
        now = T0 + 3 * 86400
        st["last_run"] = now - 60
        st["events"] = {"500:/api/a": {"pending": [], "last_sent": now - 2 * 86400 - 1},
                        "500:/api/b": {"pending": [], "last_sent": now - 86400},
                        "500:/api/c": {"pending": [[now - 3 * 86400, 1, ""]], "last_sent": now - 5 * 86400}}
        _, new = W.decide({}, st, now)
        self.assertEqual(sorted(new["events"]), ["500:/api/b", "500:/api/c"])

    def test_no_parameter_that_nobody_reads(self):
        import inspect
        self.assertEqual(list(inspect.signature(W._event).parameters), ["st", "key", "ident", "value", "now", "note"])


if __name__ == "__main__":
    unittest.main()
