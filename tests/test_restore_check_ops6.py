"""OPS-6 items 1-4 and 8: the check of the restore must not say «all good» on a bad copy. The copies here are SUBSTITUTED: an old one, one without a database, sums with one name,
an empty key table, half of the rows, an error of Postgres with an invented phone. Nothing starts docker (a fake `docker`); every subprocess has its own time limit."""
import argparse
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import restore_check_lib as lib  # noqa: E402

HEADS = ["--prod-auth", "5954b77", "--prod-exam", "f6c13cc", "--rel-auth", "2b121865", "--rel-exam", "1f84e32"]
PHONE = "+998901234567"
NOW = 1_797_000_000.0                                                      # a fixed clock (212)


def make_copy(mirror: Path, day: str, skip=(), sums=True):
    d = mirror / day
    d.mkdir(parents=True)
    lines = []
    for _s, _db, f in lib.DBS:
        if f in skip:
            continue
        (d / f).write_bytes(f.encode() + day.encode())
        lines.append(f"{sha256(f.encode() + day.encode()).hexdigest()}  {f}")
    if sums:
        (d / "SHA256SUMS").write_text("\n".join(lines) + "\n")
    return d


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = Path(self.tmp.name)


# ───────────────────────────────────────────────────────── 1. an old copy, an incomplete newest folder, a copy that is not there ──
class OldCopy(Tmp):
    def test_01_the_age_is_counted_from_now_older_than_30_hours_is_a_discrepancy(self):
        dump = NOW - 31 * 3600
        text, _gap, bad = lib.freshness_reconcile(dump - 3600, dump, NOW)
        self.assertEqual([b["what"] for b in bad], ["возраст копии"], bad)
        self.assertIn("31.0 ч", bad[0]["became"])
        self.assertEqual(lib.freshness_reconcile(NOW - 29 * 3600 - 3600, NOW - 29 * 3600, NOW)[2], [])      # 29 hours: fine
        self.assertEqual(lib.freshness_reconcile(NOW - 30 * 3600 - 3600, NOW - 30 * 3600, NOW)[2], [])      # exactly 30: still fine
        self.assertEqual(len(lib.freshness_reconcile(dump - 3600, dump, None)[2]), 0)                         # no clock given: only the old rule

    def test_01b_an_old_copy_with_a_stale_reconcile_has_both_discrepancies(self):
        dump = NOW - 40 * 3600
        self.assertEqual(len(lib.freshness_reconcile(dump - 30 * 3600, dump, NOW)[2]), 2)

    def test_01c_the_newest_folder_without_a_database_is_a_discrepancy_not_a_silent_step_back(self):
        make_copy(self.t, "20261217")
        make_copy(self.t, "20261218", skip=(lib.DBS[2][2],))
        day, prev, rows = lib.choose_copy(self.t, "")
        self.assertEqual(day, "20261217")
        self.assertEqual(len(rows), 1)
        self.assertIn("20261218", rows[0]["became"])
        self.assertIn(lib.DBS[2][2], rows[0]["became"])
        self.assertIn("неполная", rows[0]["why"])

    def test_01d_a_folder_without_sums_is_not_full(self):
        make_copy(self.t, "20261217")
        make_copy(self.t, "20261218", sums=False)
        day, _prev, rows = lib.choose_copy(self.t, "")
        self.assertEqual((day, len(rows)), ("20261217", 1))

    def test_01e_a_full_newest_folder_is_taken_and_the_previous_full_one_is_named(self):
        make_copy(self.t, "20261216")
        make_copy(self.t, "20261217", skip=(lib.DBS[0][2],))
        make_copy(self.t, "20261218")
        day, prev, rows = lib.choose_copy(self.t, "")
        self.assertEqual((day, prev, rows), ("20261218", "20261216", []))                 # a half folder is not «the previous copy»

    def test_01f_the_day_that_is_not_there_is_not_checked(self):
        make_copy(self.t, "20261218")
        with self.assertRaises(lib.NotChecked):
            lib.choose_copy(self.t, "20261219")
        with self.assertRaises(lib.NotChecked):
            lib.choose_copy(self.t, "20991231")

    def test_01g_no_full_copy_at_all_is_not_checked(self):
        make_copy(self.t, "20261218", skip=(lib.DBS[0][2],))
        with self.assertRaises(lib.NotChecked):
            lib.choose_copy(self.t, "")

    def test_01h_the_script_refuses_a_missing_day_with_code_2_and_starts_nothing(self):
        mirror = self.t / "mirror"
        make_copy(mirror, "20261218")
        fake = self.t / "docker"
        fake.write_text('#!/bin/sh\necho "$@" >> "$FAKE_LOG"\n[ "$1" = ps ] && exit 0\nexit 0\n')
        fake.chmod(0o755)
        env = dict(os.environ, DOCKER=str(fake), FAKE_LOG=str(self.t / "log.txt"), RESTORE_CHECK_WORK=str(self.t / "work"), RESTORE_CHECK_MIRROR=str(mirror), RESTORE_CHECK_TREES=str(self.t))
        (self.t / "log.txt").write_text("")
        p = subprocess.run(["bash", str(ROOT / "scripts" / "restore_check.sh"), *HEADS, "--copy", "20261219", "--report", str(self.t / "r.md")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("20261219", p.stderr)
        self.assertEqual([l for l in (self.t / "log.txt").read_text().splitlines() if l.split()[0] in ("run", "network", "volume", "build")], [])


# ───────────────────────────────────────────────────────── 2. sums that name fewer than four databases ──
class Sums(Tmp):
    def run_of(self, folder):
        a = argparse.Namespace(name="n", own=str(self.t / "own.txt"), work=str(self.t / "work"), report=str(self.t / "r" / "r.md"), wait_queue=0, now=False)
        return lib.Run(a)

    def test_02_a_sum_of_one_database_is_1_of_1_and_a_discrepancy(self):
        d = make_copy(self.t / "m", "20261218")
        first = (d / "SHA256SUMS").read_text().splitlines()[0]
        (d / "SHA256SUMS").write_text(first + "\n")
        r = self.run_of(d)
        r.checksums(d)
        self.assertEqual((r.result["sha_ok"], r.result["sha_total"]), (1, 1))
        self.assertEqual(len(r.result["discrepancies"]), 3)
        self.assertTrue(all(x["what"].startswith("SHA256SUMS: ") for x in r.result["discrepancies"]))

    def test_02b_an_empty_sums_file_is_0_of_0_and_four_discrepancies(self):
        d = make_copy(self.t / "m", "20261218")
        (d / "SHA256SUMS").write_text("")
        r = self.run_of(d)
        r.checksums(d)
        self.assertEqual(len(r.result["discrepancies"]), 4)

    def test_02c_four_names_are_fine(self):
        d = make_copy(self.t / "m", "20261218")
        r = self.run_of(d)
        r.checksums(d)
        self.assertEqual((r.result["sha_ok"], r.result["sha_total"], r.result["discrepancies"]), (4, 4, []))

    def test_02d_the_name_with_the_star_of_binary_mode_counts(self):
        names = ["*" + f for _s, _d, f in lib.DBS]
        self.assertEqual(lib.sums_names_rows(names), [])


# ───────────────────────────────────────────────────────── 3. the dump is not judged by itself alone ──
class AgainstPrevious(unittest.TestCase):
    PREV = {"public.users": 100, "public.lessons": 40, "public.log": 10, "public.empty": 0}

    def test_03_a_table_that_was_not_empty_and_is_empty_now(self):
        cur = {"public.users": 100, "public.lessons": 0, "public.log": 10}
        rows = lib.previous_rows_compare(cur, self.PREV)
        self.assertEqual([r["what"] for r in rows], ["rows public.lessons against the previous copy"])
        self.assertEqual((rows[0]["was"], rows[0]["became"]), ("40", "0"))

    def test_03b_half_of_the_rows_or_more_gone_is_a_discrepancy_less_is_not(self):
        self.assertEqual(len(lib.previous_rows_compare({"public.users": 50}, {"public.users": 100})), 1)       # exactly 50 %
        self.assertEqual(len(lib.previous_rows_compare({"public.users": 49}, {"public.users": 100})), 1)
        self.assertEqual(lib.previous_rows_compare({"public.users": 51}, {"public.users": 100}), [])             # 49 % lost
        self.assertEqual(lib.previous_rows_compare({"public.users": 150}, {"public.users": 100}), [])
        self.assertEqual(lib.previous_rows_compare({}, {"public.empty": 0}), [])                                 # it was empty: nothing to lose

    def test_03c_a_table_that_vanished_is_empty(self):
        self.assertEqual(len(lib.previous_rows_compare({}, {"public.users": 3})), 1)

    def test_03d_key_tables_empty_or_absent_are_discrepancies(self):
        ok = {"public.organizations": 3, "public.users": 9, "public.students": 5}
        self.assertEqual(lib.key_tables_rows("algo_auth", ok), [])
        self.assertEqual([r["what"] for r in lib.key_tables_rows("algo_auth", dict(ok, **{"public.students": 0}))], ["key table students"])
        self.assertEqual([r["what"] for r in lib.key_tables_rows("algo_auth", {k: v for k, v in ok.items() if k != "public.users"})], ["key table users"])
        self.assertEqual([r["what"] for r in lib.key_tables_rows("algo_content", {"public.tasks_master": 0})], ["key table tasks_master"])
        self.assertEqual(lib.key_tables_rows("algo_exam", {}), [])

    def test_03e_the_exit_code(self):
        self.assertEqual(lib.exit_code([]), 0)
        self.assertEqual(lib.exit_code([{"what": "x"}]), 1)
        self.assertEqual(lib.EXIT_NOT_CHECKED, 2)

    def test_03f_main_returns_2_when_nothing_could_be_checked_and_prints_no_traceback(self):
        with tempfile.TemporaryDirectory() as t:
            argv = ["--name", "n", "--own", t + "/own", "--work", t + "/w", "--trees", t, "--report", t + "/r.md", "--mirror", t + "/nowhere", *HEADS]
            self.assertEqual(lib.main(argv), 2)

    def test_03g_the_report_says_when_there_is_no_previous_copy(self):
        res = {"started": "x", "infra_head": "h", "copy": "20261218", "sha_ok": 4, "sha_total": 4, "dump_time": "t", "pg_version": "pg", "name": "n", "fresh": {"auth": "f"}, "dbs": [],
               "total_seconds": 1.0, "wall_seconds": 2.0, "tables": 2, "rows": 3, "issues": 0, "discrepancies": [], "live": [], "migrations": [], "money": [], "pay_tails": [], "not_proven": [],
               "age_hours": 28.6, "prev_copy": ""}
        text = lib.render_report(res)
        self.assertIn("Прошлой копии нет", text)
        self.assertIn("28.6 ч", text)
        self.assertIn("Прошлая копия для сравнения строк: `20261217`", lib.render_report(dict(res, prev_copy="20261217")))


# ───────────────────────────────────────────────────────── 4. nothing personal in the report and on the screen ──
ERR = ('pg_restore: error: COPY failed for table "users": ERROR:  duplicate key value violates unique constraint "users_phone_key"\n'
       'DETAIL:  Key (phone)=(%s) already exists.\nCONTEXT:  COPY users, line 17: "17\\tAnvar\\t%s"\n' % (PHONE, PHONE))
FAKE_PG = '#!/bin/sh\ncase "$*" in *pg_restore*) cat "$FAKE_ERR" >&2; exit 1 ;; esac\nexit 0\n'


class Private(Tmp):
    def test_04_the_summary_is_a_code_a_table_and_a_constraint_only(self):
        s = lib.pg_error_summary(ERR)
        self.assertEqual(s, "код 23505, таблица users, ограничение users_phone_key")
        for bad in (PHONE, "Anvar", "DETAIL", "CONTEXT", "line 17", "COPY"):
            self.assertNotIn(bad, s)

    def test_04b_an_unknown_text_shows_nothing_of_itself(self):
        s = lib.pg_error_summary("something odd: " + PHONE)
        self.assertEqual(s, "код не распознан")
        self.assertNotIn(PHONE, lib.pg_error_summary("psycopg2.errors.UniqueViolation: duplicate key ... Key (phone)=(%s)" % PHONE))

    def test_04c_a_failed_restore_gives_the_report_a_code_and_a_table_and_the_file_has_the_full_text_with_rights_600(self):
        fake = self.t / "docker"
        fake.write_text(FAKE_PG)
        fake.chmod(0o755)
        (self.t / "err.txt").write_text(ERR)
        old, lib.DOCKER = lib.DOCKER, str(fake)
        os.environ["FAKE_ERR"] = str(self.t / "err.txt")
        self.addCleanup(lambda: (setattr(lib, "DOCKER", old), os.environ.pop("FAKE_ERR", None)))
        folder = make_copy(self.t / "m", "20261218")
        a = argparse.Namespace(name="n", own=str(self.t / "own.txt"), work=str(self.t / "work"), report=str(self.t / "out" / "r.md"), wait_queue=0, now=False)
        r = lib.Run(a)
        r.restore_all(folder)
        rows = r.result["discrepancies"]
        self.assertEqual(len(rows), 4)
        shown = "\n".join(lib.fmt_table(rows))
        for bad in (PHONE, "Anvar", "DETAIL", "CONTEXT", "line 17"):
            self.assertNotIn(bad, shown)
        self.assertIn("код 23505, таблица users, ограничение users_phone_key", shown)
        path = self.t / "out" / lib.ERRORS_FILE
        self.assertIn(str(path), shown)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIn(PHONE, path.read_text())                                             # the full text is in the file, and only there

    def test_04d_a_failure_of_the_run_itself_is_not_printed_with_the_data(self):
        fake = self.t / "docker"
        fake.write_text('#!/bin/sh\ncase "$1" in network) printf "%s\\n" "$FAKE_ERR_TEXT" >&2; exit 1 ;; esac\nexit 0\n')
        fake.chmod(0o755)
        mirror = self.t / "m"
        make_copy(mirror, "20261218")
        env = dict(os.environ, DOCKER=str(fake), FAKE_ERR_TEXT=ERR.replace("\n", " "), RESTORE_CHECK_WORK=str(self.t / "work"), RESTORE_CHECK_MIRROR=str(mirror), RESTORE_CHECK_TREES=str(self.t))
        p = subprocess.run(["bash", str(ROOT / "scripts" / "restore_check.sh"), *HEADS, "--now", "--report", str(self.t / "r.md")], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertNotIn(PHONE, p.stdout + p.stderr)
        self.assertIn("НЕ ПРОВЕРЕНО", p.stderr)


# ───────────────────────────────────────────────────────── 8. the list of things to remove is written BEFORE creation; the heads are parameters ──
class OwnAndHeads(Tmp):
    def run_with_failing(self, sub):
        fake = self.t / "docker"
        fake.write_text('#!/bin/sh\necho "$@" >> "$FAKE_LOG"\ncase "$1" in %s) exit 1 ;; ps) exit 0 ;; esac\nexit 0\n' % sub)
        fake.chmod(0o755)
        mirror = self.t / "m"
        make_copy(mirror, "20261218")
        (self.t / "log.txt").write_text("")
        env = dict(os.environ, DOCKER=str(fake), FAKE_LOG=str(self.t / "log.txt"), RESTORE_CHECK_WORK=str(self.t / "work"), RESTORE_CHECK_MIRROR=str(mirror), RESTORE_CHECK_TREES=str(self.t))
        p = subprocess.run(["bash", str(ROOT / "scripts" / "restore_check.sh"), *HEADS, "--report", str(self.t / "r.md")], env=env, capture_output=True, text=True, timeout=60)
        own = next((self.t / "work").glob("*/own.txt")).read_text().splitlines()
        return p, own, (self.t / "log.txt").read_text().splitlines()

    def test_08_the_network_is_in_the_list_even_when_its_creation_failed(self):
        p, own, log = self.run_with_failing("network")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertTrue(any(l.startswith("network\talgo-restore-check-") and l.endswith("-net\t") for l in own), own)
        self.assertTrue(any(l.startswith("network rm ") for l in log), log)                    # and it was removed by its name

    def test_08b_the_container_is_in_the_list_even_when_its_start_failed(self):
        p, own, log = self.run_with_failing("run")
        self.assertEqual(p.returncode, 2, p.stderr)
        kinds = [l.split("\t")[0] for l in own]
        self.assertEqual(kinds, ["network", "volume", "container"], own)
        self.assertTrue(any(l.startswith("rm -f -v algo-restore-check-") for l in log), log)

    def test_08c_the_heads_are_parameters_with_the_current_values_in_the_help_and_not_in_the_code(self):
        p = subprocess.run(["bash", str(ROOT / "scripts" / "restore_check.sh"), "--help"], capture_output=True, text=True, timeout=30)
        for h in ("--prod-auth", "--prod-exam", "--rel-auth", "--rel-exam", "5954b77", "f6c13cc", "2b121865", "1f84e32"):
            self.assertIn(h, p.stdout)
        code = (ROOT / "scripts" / "restore_check_lib.py").read_text(encoding="utf-8")
        for h in ("5954b77", "f6c13cc", "2b121865", "1f84e32"):
            self.assertNotIn(h, code.replace("now 5954b77", "").replace("now f6c13cc", "").replace("now 2b121865", "").replace("now 1f84e32", ""))

    def test_08d_without_a_head_the_run_is_refused_with_code_2_and_nothing_is_created(self):
        mirror = self.t / "m"
        make_copy(mirror, "20261218")
        env = dict(os.environ, RESTORE_CHECK_WORK=str(self.t / "work"), RESTORE_CHECK_MIRROR=str(mirror))
        p = subprocess.run(["bash", str(ROOT / "scripts" / "restore_check.sh"), "--prod-auth", "5954b77"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 2)
        self.assertIn("--prod-exam", p.stderr)
        self.assertFalse((self.t / "work").exists())

    def test_08e_the_heads_reach_the_code_that_checks_out_the_trees(self):
        p = lib.build_parser().parse_args(["--name", "n", "--own", "o", "--work", "w", "--trees", "t", "--report", "r", *HEADS])
        self.assertEqual((p.prod_auth, p.prod_exam, p.rel_auth, p.rel_exam), ("5954b77", "f6c13cc", "2b121865", "1f84e32"))


if __name__ == "__main__":
    unittest.main()
