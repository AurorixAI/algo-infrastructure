"""scripts/algo_watch.py after the check of the code by Opus (READY1_OPS_SPEC, OPS-3, items 1-13 and the plain headers).

Every case is a named sequence; the expectation of each was counted by hand BEFORE the code was changed (m<N> = minute N after 06:00 Tashkent, T0).
The real lines of the nginx log live in tests/nginx_real/lines_anonymised.txt (addresses replaced by 203.0.113.x, paths general)."""
import contextlib
import errno
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_algo_watch as T  # noqa: E402
from test_algo_watch_e2e import Sink  # noqa: E402
from test_algo_watch_install import Base  # noqa: E402

W, T0, FAIL, OK, Sim, seeded = T.W, T.T0, T.FAIL, T.OK, T.Sim, T.seeded
ROOT = Path(__file__).resolve().parents[1]
REAL = (ROOT / "tests" / "nginx_real" / "lines_anonymised.txt").read_text(encoding="utf-8").splitlines()


def day(h, mnt=0, d=14):
    return int(datetime(2026, 12, d, h, mnt, tzinfo=W.TK).timestamp())


# ───────────────────────────────────────────────────────── 1. the log: lines that are no requests are known ──
class RealLines(unittest.TestCase):
    def of(self, kind):
        return [l.split("|", 1)[1] for l in REAL if l.split("|", 1)[0] == kind]

    def test_01_every_real_line_of_every_kind_is_known(self):
        kinds = {l.split("|", 1)[0] for l in REAL}
        self.assertEqual(kinds, {"main-normal", "main-tls", "main-pri", "main-odd", "main-empty", "safe-noreq", "safe-dash", "safe-odd", "entrypoint"})
        for kind in ("main-normal", "main-tls", "safe-noreq", "safe-dash"):
            self.assertGreaterEqual(len(self.of(kind)), 20, kind)
        for line in REAL:
            kind, text = line.split("|", 1)
            self.assertIsNotNone(W.parse_line(text), "%s: %s" % (kind, text[:80]))

    def test_01b_the_share_of_unknown_lines_on_the_real_set_is_zero(self):
        text = "\n".join(l.split("|", 1)[1] for l in REAL)
        _, share, lines = W.parse_log(text, "prod", T0)
        self.assertEqual(share, 0.0)
        self.assertGreater(lines, 100)

    def test_01c_a_real_request_of_the_stock_main_is_read_with_its_status_and_a_broken_one_is_no_api_request(self):
        got = W.parse_line(self.of("main-normal")[0])
        self.assertEqual((got["family"], got["status"]), ("prod", 301))
        minutes, _, _ = W.parse_log("\n".join(self.of("main-tls") + self.of("safe-dash") + self.of("safe-noreq")), "prod", T0)
        self.assertEqual(minutes, {})


# ───────────────────────────────────────────────────────── 2. a flicker does not hide a death ──
class FlapAndDeath(unittest.TestCase):
    def test_02_F_F_ok_ok_F_then_dead_from_m20_is_told_by_m31(self):
        s = Sim()
        s.run([1 if m in (0, 1, 4) or m >= 20 else 0 for m in range(40)])
        self.assertEqual([t for _, t in s.types()][:3], [["down"], ["up"], ["flap"]])     # m1 down, m3 up, m4 the flicker
        later = [(m, [i["type"] for i in ml["items"]]) for m, ml in s.mails if m > 4]
        self.assertTrue(later and 20 <= later[0][0] <= 31, later)
        self.assertEqual(later[0][1], ["down"])                                           # OPS-6 5: a new alarm (hard), not a repeat (soft)
        self.assertTrue(W._hard(s.mails[-1][1]["items"]))
        self.assertIn("Не работает", s.mails[-1][1]["subject"])
        self.assertIn("с 06:20", s.mails[-1][1]["subject"])

    def test_02b_the_hour_of_silence_ends_with_still_at_once_when_the_key_is_bad(self):
        s = Sim()
        s.run([1, 1, 0, 0, 1] + [1 if m % 2 == 0 else 0 for m in range(5, 80)])           # a flicker that never lets 10 minutes pass all bad
        self.assertEqual([t[0] for _, t in s.types()][:3], ["down", "up", "flap"])
        after = [m for m, _ in s.mails if m > 4]
        self.assertTrue(after and after[0] <= 65, after)                                  # the hour ends at m64: «Всё ещё» at once, not 3 hours later
        self.assertEqual(s.mails[3][1]["items"][0]["type"], "down")                       # OPS-6 5: told as a new alarm (hard)
        self.assertIn("Не работает", s.mails[3][1]["subject"])


# ───────────────────────────────────────────────────────── 3. a half-written copy ──
class PartHelpers:
    def collect(self, root, now=T0, st=None):
        with mock.patch.object(W, "run", T.FakeRun()), mock.patch.object(W, "BACKUP_ROOT", str(root)), mock.patch.dict(os.environ, {"HOME": str(root)}):
            return W.collect("prod", st or seeded(now), now, "/none")

    def folder(self, root, name, part_age=None, now=T0):
        f = root / name
        f.mkdir(parents=True, exist_ok=True)
        sums = []
        for db in W.BACKUP_DBS:
            data = (db * 100).encode()
            (f / ("algo-staging-%s-db.dump" % db)).write_bytes(data)
            sums.append("%s  algo-staging-%s-db.dump" % (hashlib.sha256(data).hexdigest(), db))
        (f / "figures.tar").write_bytes(b"figures")                                         # OPS-5: a healthy night has the pictures too
        sums.append("%s  figures.tar" % hashlib.sha256(b"figures").hexdigest())
        (f / "SHA256SUMS").write_text("\n".join(sums) + "\n")
        if part_age is not None:
            p = f / "algo-staging-exam-db.dump.part"
            p.write_bytes(b"x")
            os.utime(p, (now - part_age, now - part_age))


class PartFile(PartHelpers, unittest.TestCase):
    def test_03_a_young_part_of_today_is_not_judged_an_old_one_is_an_alarm_and_the_part_of_a_past_day_is_not_an_excuse(self):
        with tempfile.TemporaryDirectory() as d:
            self.folder(Path(d), "20261214", part_age=600)
            self.assertNotIn("backup", self.collect(Path(d))["levels"])                   # the copy is running (10 minutes old)
        with tempfile.TemporaryDirectory() as d:
            self.folder(Path(d), "20261214", part_age=3 * 3600)
            got = self.collect(Path(d))["levels"]["backup"]
            self.assertEqual(got[0], 2)
            self.assertIn("не закончена", got[1])
        with tempfile.TemporaryDirectory() as d:
            self.folder(Path(d), "20261213", part_age=30 * 3600, now=T0 - 86400)           # yesterday's .part, and no folder of today
            got = self.collect(Path(d))["levels"]["backup"]
            self.assertEqual(got[0], 2)
            self.assertIn("нет папки", got[1])


# ───────────────────────────────────────────────────────── 4. the pass does not fall with a full disk ──
class MainBase:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = self.home / "env"
        self.env.write_text("SMTP_USER=u\nSMTP_PASSWORD=p\nADMIN_NOTIFICATION_EMAIL=a@b.test\n")
        for p in (mock.patch.dict(os.environ, {"HOME": str(self.home), "WATCH_SMTP_HOST": "127.0.0.1", "WATCH_SMTP_PORT": "9"}),
                  mock.patch.object(W, "state_paths", lambda h, t: (Path(h) / "state.json", self.home / "spare.json"))):
            p.start()
            self.addCleanup(p.stop)

    def main(self, now=T0):
        return W.main(["--target", "prod", "--env-file", str(self.env), "--now", str(now)])


class MainDoesNotFall(MainBase, unittest.TestCase):
    def test_04_a_full_disk_while_the_lock_is_taken_does_not_end_the_pass(self):
        real = Path.open

        def op(path, *a, **k):
            f = real(path, *a, **k)
            if path.name.startswith("lock-"):
                class Full:
                    def __getattr__(self, n):
                        return getattr(f, n)

                    def __enter__(self):
                        return self

                    def __exit__(self, *_):
                        f.close()

                    def write(self, *_):
                        raise OSError(errno.ENOSPC, "No space left on device")

                    def flush(self):
                        raise OSError(errno.ENOSPC, "No space left on device")
                return Full()
            return f
        with mock.patch.object(Path, "open", op), mock.patch.object(W, "collect", return_value={"target": "prod", "levels": {}}):
            self.assertEqual(self.main(), 0)
        self.assertTrue((self.home / "algo-watch" / "state.json").exists())

    def test_04b_any_error_in_the_pass_is_logged_by_its_kind_only_and_goes_to_the_system_journal(self):
        with mock.patch.object(W, "collect", side_effect=RuntimeError("PW-secret-value")), mock.patch.object(W.syslog, "syslog") as sl:
            self.assertEqual(self.main(), 1)
        log = (self.home / "algo-watch" / "watch.log").read_text()
        self.assertIn("RuntimeError", log)
        self.assertNotIn("PW-secret-value", log)
        self.assertTrue(sl.called)
        self.assertIn("RuntimeError", sl.call_args[0][1])
        self.assertNotIn("PW-secret-value", sl.call_args[0][1])


# ───────────────────────────────────────────────────────── 5. the letter is counted before it goes; 15 s for the whole letter ──
class Laggy(Sink):
    """A receiver that answers every line after `step` seconds and the end of DATA after `last` seconds."""
    step, last = 0.0, 0.0

    def talk(self, c):
        outer = self

        class Slow:
            def __getattr__(self, n):
                return getattr(c, n)

            def sendall(self, b):
                time.sleep(outer.last if b.startswith(b"250 queued") else outer.step)
                c.sendall(b)

            def makefile(self, m):
                return c.makefile(m)
        super().talk(Slow())


class LetterCounting(MainBase, unittest.TestCase):
    def cfg(self, sink):
        return {"host": "127.0.0.1", "port": sink.port, "from": "a@b.c", "to": "d@e.f", "user": "u", "password": "p"}

    def test_05_the_whole_letter_has_one_limit_not_one_per_exchange(self):
        sink = Laggy()
        self.addCleanup(sink.close)
        sink.step = 0.6                                            # every exchange is under the limit, the sum is not
        started = time.time()
        with mock.patch.object(W, "MAIL_TIMEOUT", 1):
            self.assertNotEqual(W.send_mail(self.cfg(sink), "s", "b"), W.ACCEPTED)
        self.assertLess(time.time() - started, 3)
        self.assertEqual(sink.letters, [])

    def test_05b_a_slow_answer_after_the_end_of_data_is_counted_in_the_limit_of_letters(self):
        sink = Laggy()
        self.addCleanup(sink.close)
        sink.last = 2.5                                            # the server accepts the letter and answers later than the limit
        os.environ["WATCH_SMTP_PORT"] = str(sink.port)
        facts = {"target": "prod", "levels": {"svc:exam": FAIL}}
        with mock.patch.object(W, "MAIL_TIMEOUT", 1), mock.patch.object(W, "collect", return_value=facts):
            codes = [self.main(T0 + m * 60) for m in range(4)]
        st = json.loads((self.home / "algo-watch" / "state.json").read_text())
        self.assertEqual(codes, [0, 1, 0, 0])                        # OPS-4 p.1: the answer was late = unclear: counted, and the same letter is not repeated for 10 minutes
        self.assertEqual(len(sink.letters), 1)
        self.assertGreaterEqual(len(st["sent"]), len(sink.letters))   # the counter of the limit never lags behind what the receiver took
        self.assertEqual(st["retry_at"], T0 + 60 + W.RETRY_UNCLEAR)
        self.assertEqual(st["keys"]["svc:exam"]["reported"], 0)


# ───────────────────────────────────────────────────────── 6. the morning letter after a night of silence ──
class MorningAfterDowntime(unittest.TestCase):
    def morning_mail(self, facts_by_pass, last_run=day(1, 59)):
        st = W.new_state(last_run)
        st["morning_day"] = "2026-12-13"
        st["last_run"] = last_run
        for now, facts in facts_by_pass:
            mail, st = W.decide(facts, st, now)
            if mail:
                st = W.commit_sent(st, mail, now)
        return mail, st

    def test_06_the_machine_was_down_0159_to_0930_the_title_is_not_all_works(self):
        facts = {"levels": {"svc:auth": FAIL}, "morning": {"disk": "место занято на 40%"}}
        first, _ = self.morning_mail([(day(9, 30), facts)])
        self.assertTrue(first["kind"] == "alert" and "Сторож не работал с 01:59 до 09:30" in first["subject"], first["subject"])      # OPS-4 p.7: the first look failed, the morning waits a pass
        mail, _ = self.morning_mail([(day(9, 30), facts), (day(9, 31), facts)])
        self.assertNotEqual(mail["subject"], "[ALGO] Всё работает")
        self.assertTrue(mail["subject"].startswith("[ALGO] Не всё работает"), mail["subject"])
        self.assertIn("Сторож не работал", mail["body"])
        self.assertIn("Сбоев за сутки: 2", mail["body"])             # the gap of the night and the cabinet that is now a state

    def test_06b_a_waiting_oom_or_restart_and_a_failing_last_look_are_in_the_title(self):
        quiet = {"morning": {"disk": "40%"}}
        st = W.new_state(day(8, 50))
        st["morning_day"], st["last_run"] = "2026-12-13", day(8, 58)
        _, st = W.decide({"counters": {"oom:exam": ("c", 1)}}, st, day(8, 59))
        mail, st = W.decide({"counters": {"oom:exam": ("c", 4)}, **quiet}, st, day(9, 0))
        self.assertTrue(mail["subject"].startswith("[ALGO] Не всё работает"), mail["subject"])
        self.assertIn("Сбоев за сутки: 1", mail["body"])
        st = W.new_state(day(8, 50))
        st["morning_day"], st["last_run"] = "2026-12-13", day(8, 58)
        mail, st = W.decide({"levels": {"svc:exam": FAIL}, **quiet}, st, day(9, 0))         # one failure: not yet a state; the morning waits for the next look (OPS-4 p.7), it is not «all works»
        self.assertIsNone(mail)
        mail, _ = W.decide({"levels": {"svc:exam": FAIL}, **quiet}, st, day(9, 1))
        self.assertTrue(mail["subject"].startswith("[ALGO] Не всё работает"), mail["subject"])

    def test_06c_a_calm_morning_stays_all_works(self):
        mail, _ = self.morning_mail([(day(9, 0), {"levels": {"svc:auth": OK}, "morning": {"disk": "40%"}})], last_run=day(8, 59))
        self.assertEqual(mail["subject"], "[ALGO] Всё работает")


# ───────────────────────────────────────────────────────── 7. partial is normal ──
class Partial(unittest.TestCase):
    def test_07_a_partial_night_is_normal_and_the_number_not_checked_is_in_the_line(self):
        row = {"started": T0 - 5 * 3600, "finished": T0 - 5 * 3600 + 60, "status": "partial", "unchecked": 3}
        level, text = W.judge_reconcile(row, T0)
        self.assertEqual(level, 0)
        self.assertIn("не проверено: 3", text)
        self.assertEqual(W.judge_reconcile(dict(row, unchecked=0), T0)[1].count("не проверено"), 0)
        self.assertEqual(W.judge_reconcile(dict(row, status="failed"), T0)[0], 2)

    def test_07b_the_query_reads_the_number_without_breaking_on_an_older_table_and_skips_rebaselined(self):
        fake = T.FakeRun()
        T.Collect().collect(fake)
        psql = [c for c, _ in fake.calls if " psql " in c][0]
        self.assertIn("status <> 'rebaselined'", psql)
        self.assertIn("to_jsonb", psql)                                # a column that is not there yet gives NULL, not an error


# ───────────────────────────────────────────────────────── 8. the crontab is never rewritten after a doubtful read ──
FAKE_CRONTAB = r'''#!/bin/sh
f="$HOME/cron.txt"; n="$HOME/cron.reads"
if [ "$1" = "-l" ]; then
  c=$(cat "$n" 2>/dev/null || echo 0); echo $((c+1)) > "$n"
  if [ "$FAKE_CRON_ERR" = 1 ] && [ "$c" = 0 ]; then echo "crontab: cannot open spool: Resource temporarily unavailable" >&2; exit 1; fi
  if [ "$FAKE_CRON_CUT" = 1 ] && [ "$c" = 0 ]; then head -n 1 "$f"; exit 0; fi
  [ -f "$f" ] && cat "$f" && exit 0; echo "no crontab for algo" >&2; exit 1
fi
if [ "$FAKE_CRON_SWAP" = 1 ] && grep -q algo-watch "$1"; then sed 's/reconcile prod/reconcile stage/' "$1" > "$f"; else cp "$1" "$f"; fi
'''


class CrontabReads(Base):
    def setUp(self):
        super().setUp()
        (self.bin / "crontab").write_text(FAKE_CRONTAB)
        (self.home / "algo").mkdir()
        (self.home / "algo" / ".env.staging").write_text("SMTP_USER=u\nSMTP_PASSWORD=p\nADMIN_NOTIFICATION_EMAIL=o@example.test\n")
        self.other = "45 3 * * * reconcile prod\n15 4 * * * reconcile stage\n0 4 * * 0 /home/algo/housekeeping.sh\n"

    def cron(self):
        f = self.home / "cron.txt"
        return f.read_text() if f.exists() else None

    def test_08_no_crontab_for_the_user_is_the_only_empty_crontab(self):
        p = self.run_script("install_watch.sh", "prod")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.cron().splitlines()), 1)

    def test_08b_another_error_of_the_first_read_refuses_and_leaves_the_crontab(self):
        (self.home / "cron.txt").write_text(self.other)
        p = self.run_script("install_watch.sh", "prod", FAKE_CRON_ERR="1")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.cron(), self.other)

    def test_08c_two_reads_that_differ_refuse(self):
        (self.home / "cron.txt").write_text(self.other)
        p = self.run_script("install_watch.sh", "prod", FAKE_CRON_CUT="1")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.cron(), self.other)

    def test_08d_the_other_lines_are_compared_by_content_not_by_number(self):
        (self.home / "cron.txt").write_text(self.other)
        p = self.run_script("install_watch.sh", "prod", FAKE_CRON_SWAP="1")
        self.assertEqual(p.returncode, 1)
        self.assertIn("refuse", p.stderr)
        self.assertEqual(self.cron(), self.other)                    # the saved crontab is back


# ───────────────────────────────────────────────────────── 9. /proc/vmstat is read always ──
class Vmstat(unittest.TestCase):
    def collect(self, oom_of_container, vm):
        with mock.patch.object(W, "read_oom", return_value=oom_of_container), mock.patch.object(W, "read_vmstat_oom", return_value=vm):
            return T.Collect().collect(T.FakeRun())[0]

    def test_09_vmstat_is_read_even_when_the_containers_answer(self):
        facts = self.collect(0, 5)
        self.assertEqual(facts["counters"]["oom:machine"], ("host", 5))
        self.assertIn("oom:auth", facts["counters"])

    def test_09b_the_machine_is_named_only_when_no_container_grew(self):
        st = seeded()
        _, st = W.decide({"counters": {"oom:machine": ("host", 5), "oom:exam": ("c", 0)}}, st, T0)
        mail, st2 = W.decide({"counters": {"oom:machine": ("host", 6), "oom:exam": ("c", 1)}}, st, T0 + 60)
        self.assertEqual([i["key"] for i in mail["items"]], ["oom:exam"])
        st2 = W.commit_sent(st2, mail, T0 + 60)
        mail, _ = W.decide({"counters": {"oom:machine": ("host", 9), "oom:exam": ("c", 1)}}, st2, T0 + 120)
        self.assertEqual([i["key"] for i in mail["items"]], ["oom:machine"])

    def test_09c_the_letter_about_a_restart_mentions_the_memory(self):
        _, sees, first, _ = W.info_for("restart:exam")
        self.assertIn("памят", sees + first)


# ───────────────────────────────────────────────────────── 10. sums are remembered by the file ──
class Sums(PartHelpers, unittest.TestCase):
    def test_10_new_file_of_sums_is_checked_again_and_all_four_names_must_be_in_it(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.folder(root, "20261214")
            (root / "20261214" / "algo-staging-exam-db.dump").write_bytes(b"broken" * 50)
            st = seeded()
            facts = self.collect(root, st=st)
            self.assertEqual(facts["levels"]["backup"][0], 2)
            st["cache"] = facts["cache"]
            self.folder(root, "20261214")                                         # the copy is made again by hand: new files, new sums
            sums = root / "20261214" / "SHA256SUMS"
            os.utime(sums, (T0 + 100, T0 + 100))
            self.assertEqual(self.collect(root, st=st)["levels"]["backup"][0], 0)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.folder(root, "20261214")
            sums = root / "20261214" / "SHA256SUMS"
            sums.write_text("\n".join(sums.read_text().splitlines()[:3]) + "\n")
            self.assertEqual(self.collect(root)["levels"]["backup"][0], 2)
            sums.write_text("")
            self.assertEqual(self.collect(root)["levels"]["backup"][0], 2)


    def test_10b_ops5_no_figures_today_is_a_warning_and_an_older_folder_without_them_is_fine(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.folder(root, "20261213")
            os.remove(root / "20261213" / "figures.tar")                              # yesterday: made before OPS-5
            self.folder(root, "20261214")
            self.assertEqual(self.collect(root)["levels"]["backup"][0], 0)
            os.remove(root / "20261214" / "figures.tar")                              # today: the figures are gone from the folder
            (root / "20261214" / "SHA256SUMS").write_text("\n".join(l for l in (root / "20261214" / "SHA256SUMS").read_text().splitlines() if "figures" not in l) + "\n")
            level, text = self.collect(root)["levels"]["backup"]
            self.assertEqual(level, 1)
            self.assertIn("рисунков", text)


# ───────────────────────────────────────────────────────── 11. a repeat lowers «told» ──
class RepeatLowers(unittest.TestCase):
    def test_11_after_a_repeat_at_a_lower_level_a_new_rise_is_told_at_once(self):
        s = Sim()
        for v in (91, 91):
            s.step({"metrics": {"disk": (v, "%d" % v)}})
        for _ in range(3 * 60 + 2):
            s.step({"metrics": {"disk": (85, "85")}})                             # an alarm that is now a warning: repeated at m181 as a warning
        self.assertEqual([t[0] for _, t in s.types()], ["down", "repeat"])
        self.assertEqual(s.st["keys"]["disk"]["reported"], 1)
        n = len(s.mails)
        s.step({"metrics": {"disk": (92, "92")}})
        s.step({"metrics": {"disk": (92, "92")}})
        self.assertEqual([i["type"] for i in s.mails[n][1]["items"]], ["escalate"])


# ───────────────────────────────────────────────────────── 12. events and warnings do not eat the limit of alarms ──
class SoftLimit(unittest.TestCase):
    def test_12_no_more_than_six_letters_an_hour_of_events_and_the_rest_is_for_alarms(self):
        s = Sim()
        for m in range(0, 40):
            mi = {T0 + (m - 1) * 60: {"api": 10, "e5": 1, "e500": {"/api/p%d" % m: 1}}} if 1 <= m <= 20 else {}
            s.step({"minutes": mi, "levels": {"svc:auth-db": FAIL if m >= 25 else OK}})
        soft = [m for m, ml in s.mails if all(i["type"] == "event" for i in ml["items"])]
        self.assertEqual(len(soft), 6, s.at())
        self.assertIn(26, s.at())                                                   # the alarm (two failures: m25, m26) goes at once, the limit is not eaten
        self.assertEqual([i["key"] for i in [x for m, ml in s.mails if m == 26 for x in ml["items"] if x["type"] == "down"]], ["svc:auth-db"])


# ───────────────────────────────────────────────────────── 13. refusals by rate are not in the denominator ──
class Refusals(unittest.TestCase):
    def line(self, m, status, ur, tail=True):
        t = datetime.fromtimestamp(T0 + 3600 + m * 60 + 5, W.TK).strftime("%d/%b/%Y:%H:%M:%S +0500")
        if tail:
            return '203.0.113.5 - [%s] "GET /api/v1/x HTTP/2.0" %d 5 0.100 "x" "0.0" "0.0" "%s" r -' % (t, status, ur)
        return '203.0.113.5 - [%s] "GET /api/v1/x HTTP/2.0" %d 5 0.100 "x" "%s"' % (t, status, ur)

    def test_13_twelve_failures_of_sixty_requests_are_an_alarm_whatever_number_of_refusals_stands_beside(self):
        for tail in (True, False):                                                   # the full prod_safe and the landing line with the one new field
            rows = [self.line(i % 5, 502, "0.1", tail) for i in range(12)] + [self.line(i % 5, 200, "0.1", tail) for i in range(48)] \
                + [self.line(i % 5, 503, "-", tail) for i in range(280)]
            minutes, _, _ = W.parse_log("\n".join(rows), "prod", T0)
            self.assertEqual(W.judge_errors(minutes, T0 + 3600 + 330)[0], 2, tail)
            self.assertEqual(sum(b["api"] for b in minutes.values()), 60)

    def test_13b_the_old_landing_line_without_the_new_field_is_still_read(self):
        old = '203.0.113.5 - [14/Dec/2026:10:05:03 +0500] "GET /api/v1/public/x HTTP/1.1" 200 15 0.001 "curl/8"'
        self.assertEqual(W.parse_line(old)["status"], 200)

    def test_13c_the_landing_format_carries_the_time_of_the_upstream(self):
        text = (ROOT / "nginx" / "conf.d" / "staging-apex-landing.conf").read_text()
        row = [l for l in text.splitlines() if l.startswith("log_format landing_prod_safe")][0]
        self.assertTrue(row.rstrip().endswith('"$http_user_agent" "$upstream_response_time"\';'), row)


# ───────────────────────────────────────────────────────── plain headers, the removed branch ──
class Headers(unittest.TestCase):
    def test_headers_have_no_grammatical_gender(self):
        self.assertEqual(W.info_for("restart:auth-db")[0], "Перезапуск: База кабинета")
        self.assertEqual(W.info_for("svc:auth-db")[0], "Не работает: База кабинета")
        self.assertEqual(W.info_for("svc:exam")[0], "Не работает: Сервис экзаменов и печати")
        for kind, (title, _, _, _) in W.KINDS.items():
            self.assertNotRegex(title, r"\{n\} (не работает|перезапустил)", kind)

    def test_the_branch_the_watchman_hung_is_gone(self):
        self.assertNotIn("stuck", W.KINDS)
        self.assertFalse(hasattr(W, "STUCK_LOCK_SECONDS"))
        self.assertNotIn("Сторож завис", (ROOT / "docs" / "engineering" / "RUNBOOK_INCIDENT.md").read_text(encoding="utf-8"))


# ───────────────────────────────────────────────────────── small items 18-20 ──
class Small(unittest.TestCase):
    def test_18_a_gap_is_told_at_once_in_the_words_of_the_watchman(self):
        s = Sim()
        s.step({}, minute=0)
        s.step({}, minute=12)
        s.step({}, minute=40)                                          # a second gap 28 minutes later: no pause of three hours for it
        self.assertEqual([m for m, _ in s.mails], [12, 40])
        self.assertIn("Сторож не работал с 06:00 до 06:12 (сервер лежал или был перегружен)", s.mails[0][1]["subject"])

    def test_19_the_reconcile_query_leaves_out_a_rebaseline(self):
        self.assertNotIn("rebaselined", W.RECONCILE_OK)

    def test_20_a_quoted_value_with_a_note_is_read_without_quotes(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "env"
            f.write_text('A="x" # note\nB=\'y z\'   # note\nC=plain # note\nD="has # inside"\nexport E = "e"\n')
            self.assertEqual(W.load_env(f), {"A": "x", "B": "y z", "C": "plain", "D": "has # inside", "E": "e"})

    def test_20b_the_letter_has_date_and_message_id(self):
        sink = Sink()
        self.addCleanup(sink.close)
        W.send_mail({"host": "127.0.0.1", "port": sink.port, "from": "noreply@algolab.me", "to": "d@e.f", "user": "", "password": ""}, "s", "b")
        self.assertTrue(sink.letters[0]["Date"])
        self.assertRegex(str(sink.letters[0]["Message-ID"]), r"^<.+@algolab\.me>$")

    def test_20c_no_container_of_the_target_at_all_is_not_a_docker_that_does_not_answer(self):
        fake = T.FakeRun()
        none = lambda cmd, timeout, text=None: (1, "", "".join("Error: No such object: %s\n" % n for n in cmd[2:])) if cmd[:2] == ["docker", "inspect"] else fake(cmd, timeout, text)
        facts, _ = T.Collect().collect(none)
        self.assertNotIn("docker", {k: v for k, v in facts["levels"].items() if v[0] == 2})
        self.assertEqual(facts["levels"]["svc:auth"], (2, "контейнеров нет"))
        dead = lambda cmd, timeout, text=None: (1, "", "Cannot connect to the Docker daemon") if cmd[:2] == ["docker", "inspect"] else fake(cmd, timeout, text)
        self.assertEqual(T.Collect().collect(dead)[0]["levels"]["docker"][0], 2)

    def test_the_positional_maxsplit_that_python_313_warns_about_is_gone(self):
        import re
        self.assertIsNone(re.search(r"re\.(split|sub)\([^\n]*, \d\)", (ROOT / "scripts" / "algo_watch.py").read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main()
