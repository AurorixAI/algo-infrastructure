"""ALGO-69 (READY-1, C): scripts/restore_check_lib.py (pure functions) and scripts/restore_check.sh (the life of the docker objects with a FAKE docker).
Nothing here starts docker: the CI has none.  Every subprocess has its own time limit."""
import os
import subprocess
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import restore_check_lib as lib  # noqa: E402

HEADS = ["--prod-auth", "5954b77", "--prod-exam", "f6c13cc", "--rel-auth", "2b121865", "--rel-exam", "1f84e32"]     # OPS-6 8: parameters, not code
TOC = """;
; Archive created at 2026-12-18 03:30:01 +05
215; 1259 16401 TABLE public students algo
216; 1259 16407 SEQUENCE public students_id_seq algo
3401; 0 16401 TABLE DATA public students algo
3402; 0 0 SEQUENCE SET public students_id_seq -
3220; 2606 16411 CONSTRAINT public students students_pkey algo
3221; 2606 16415 FK CONSTRAINT public lessons lessons_student_fkey algo
3300; 1259 16420 INDEX public ix_students_name algo
"""
SQL = """COPY public.students (id, name) FROM stdin;
1\tA
2\tB\\nwith newline
\\.

COPY public.empty_t (id) FROM stdin;
\\.

SELECT pg_catalog.setval('public.students_id_seq', 2, true);
SELECT pg_catalog.setval('public.other_seq', 1, false);
"""


class Pure(unittest.TestCase):
    def test_toc(self):
        toc = lib.parse_toc(TOC)
        self.assertIn(("TABLE DATA", "public", "students"), toc)
        self.assertIn(("CONSTRAINT", "public", "students.students_pkey"), toc)
        self.assertIn(("FK CONSTRAINT", "public", "lessons.lessons_student_fkey"), toc)
        self.assertIn(("INDEX", "public", "ix_students_name"), toc)
        self.assertIn(("SEQUENCE SET", "public", "students_id_seq"), toc)

    def test_sql_stream_counts_rows_not_escaped_newlines(self):
        copies, setvals = lib.parse_sql_stream(SQL.splitlines(True))
        self.assertEqual(copies, {"public.students": 2, "public.empty_t": 0})
        self.assertEqual(setvals, {"public.students_id_seq": (2, True), "public.other_seq": (1, False)})

    def test_counts(self):
        self.assertEqual(lib.compare_counts({"public.a": 2}, {"public.a"}, {"public.a": 2}), [])
        r = lib.compare_counts({"public.a": 2, "public.b": 1}, set(), {"public.a": 3})
        self.assertEqual([x["what"] for x in r], ["rows public.a", "table public.b"])
        self.assertEqual(lib.compare_counts({}, set(), {"public.e": 0}), [])            # empty table, no COPY block: equal
        self.assertEqual(len(lib.compare_counts({}, set(), {"public.e": 4})), 1)         # rows that the dump does not have

    def test_indexes_constraints_sequences(self):
        toc = lib.parse_toc(TOC)
        cons = {"public.students_pkey": "p", "public.lessons_student_fkey": "f"}
        idx = {"public.ix_students_name", "public.students_pkey"}
        self.assertEqual(lib.compare_indexes(toc, idx, cons), [])
        self.assertEqual(len(lib.compare_indexes(toc, {"public.students_pkey"}, cons)), 1)            # the index is missing
        self.assertEqual(len(lib.compare_indexes(toc, idx | {"public.stray"}, cons)), 1)              # a stray index
        self.assertEqual(lib.compare_constraints(toc, cons), [])
        self.assertEqual(len(lib.compare_constraints(toc, {"public.students_pkey": "p"})), 1)         # the FK is missing
        self.assertEqual(lib.compare_sequences(toc, {"public.students_id_seq": (2, True)}, {"public.students_id_seq": 2}), [])
        bad = lib.compare_sequences(toc, {"public.students_id_seq": (2, True)}, {"public.students_id_seq": 1})
        self.assertEqual(bad[0]["became"], "1")

    def test_freshness(self):
        # OPS-5: the old rule («newest created_at older than 48 h = discrepancy») is replaced: auth by the last money reconcile, the others as a reference
        dump = 1_800_000_000.0
        self.assertEqual(lib.freshness_reconcile(dump - 3600, dump)[2], [])
        self.assertEqual(len(lib.freshness_reconcile(dump - 27 * 3600, dump)[2]), 1)                  # stale
        self.assertEqual(len(lib.freshness_reconcile(dump + 7200, dump)[2]), 1)                       # from the future
        self.assertEqual(len(lib.freshness_reconcile(None, dump)[2]), 1)                              # an empty zero is not proof
        self.assertIn("справка", lib.freshness_note(dump - 100 * 3600, "t"))                           # a quiet database: a note, not a discrepancy
        self.assertIn("нет строк", lib.freshness_note(None, ""))

    def test_applied_revisions(self):
        hist = ["018_x -> 019_y (head), Print pdfs", "017_x -> 018_x, Drop templates", "016_x -> 017_x, Threshold"]
        self.assertEqual(lib.applied_revisions(hist, "018_x"), ["018_x → 019_y"])
        self.assertEqual(lib.applied_revisions(hist, "019_y"), [])
        self.assertEqual(lib.applied_revisions(hist, "017_x"), ["017_x → 018_x", "018_x → 019_y"])

    def test_schemas(self):
        a = {"t": {"x:int", "y:text"}}
        self.assertEqual(lib.compare_schemas("auth", a, {"t": {"x:int", "y:text"}}), [])
        self.assertEqual(len(lib.compare_schemas("auth", a, {"t": {"x:int"}, "u": {"z:int"}})), 2)

    def test_reconcile(self):
        out = "mode=dry-run centres=3 failed=0 findings=0 new=0 mail=off\nnot checked: a=1\n"
        res = lib.parse_reconcile(out)
        self.assertEqual((res["centres"], res["failed"], res["not_checked"]), (3, 0, "a=1"))
        self.assertEqual(lib.judge_reconcile(res, 3), [])
        self.assertEqual(len(lib.judge_reconcile(res, 4)), 1)
        self.assertEqual(len(lib.judge_reconcile(lib.parse_reconcile("mode=dry-run centres=0 failed=0 findings=0 new=0"), 0)), 1)   # empty zero
        self.assertEqual(len(lib.judge_reconcile(None, 3)), 1)
        self.assertEqual(len(lib.judge_reconcile(lib.parse_reconcile("mode=dry-run centres=3 failed=1 findings=0 new=0"), 3)), 1)

    def test_queue(self):
        self.assertEqual(lib.queue_busy(["algo-e2e-auth-1", "algo-auth-test-fast-3", "algo-prod", "algo-restore-check-1"]), ["algo-auth-test-fast-3", "algo-e2e-auth-1"])
        self.assertEqual(lib.queue_busy(["algo-restore-check-9"]), [])

    def test_report_has_no_person_fields(self):
        res = {"started": "x", "infra_head": "h", "copy": "20261218", "sha_ok": 4, "sha_total": 4, "dump_time": "t", "pg_version": "pg", "name": "n", "fresh": {"auth": "f"},
               "dbs": [{"db": "algo_auth", "file": "f", "size": 1, "seconds": 1.0, "tables": 2, "rows": 3, "issues": 0, "indexes": 1, "constraints": 1, "sequences": 1}],
               "total_seconds": 1.0, "wall_seconds": 2.0, "tables": 2, "rows": 3, "issues": 0, "discrepancies": [], "live": ["l"], "migrations": ["m"],
               "money": [{"where": "w", "version": "v", "db_centres": 1, "centres": 1, "findings": 0, "new": 0, "not_checked": ""}], "pay_tails": ["p"], "not_proven": ["n"]}
        text = lib.render_report(res)
        self.assertIn("Таблиц 2, строк 3, расхождений 0", text)
        self.assertIn("Расхождений нет", "\n".join(lib.fmt_table([])))


FAKE_DOCKER = r'''#!/bin/sh
echo "$@" >> "$FAKE_LOG"
case "$1" in
  ps) cat "$FAKE_PS" ;;
  exec) exit 1 ;;            # pg_isready fails: the run stops after the objects are created
  *) exit 0 ;;
esac
'''


class Script(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.mirror = t / "mirror" / "20261218"
        self.mirror.mkdir(parents=True)
        sums = []
        for _s, _d, f in lib.DBS:
            (self.mirror / f).write_bytes(f.encode())
            sums.append(f"{sha256(f.encode()).hexdigest()}  {f}")
        (self.mirror / "SHA256SUMS").write_text("\n".join(sums) + "\n")
        (t / "docker").write_text(FAKE_DOCKER)
        os.chmod(t / "docker", 0o755)
        (t / "ps.txt").write_text("")
        self.env = dict(os.environ, DOCKER=str(t / "docker"), FAKE_LOG=str(t / "log.txt"), FAKE_PS=str(t / "ps.txt"), RESTORE_CHECK_WORK=str(t / "work"),
                        RESTORE_CHECK_MIRROR=str(t / "mirror"), RESTORE_CHECK_TREES=str(t), RESTORE_CHECK_POLL="0")
        (t / "log.txt").write_text("")
        self.t = t

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args):
        return subprocess.run(["bash", str(ROOT / "scripts" / "restore_check.sh"), *HEADS, *args, "--report", str(self.t / "r.md")], env=self.env, capture_output=True, text=True, timeout=60)

    def log(self):
        return (self.t / "log.txt").read_text().splitlines()

    def test_queue_forbids_docker(self):
        (self.t / "ps.txt").write_text("algo-e2e-auth-1\n")
        p = self.run_script()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("busy", p.stderr + p.stdout)
        self.assertEqual([l for l in self.log() if l.split()[0] in ("run", "network", "volume", "build")], [])

    def test_broken_checksum_starts_nothing(self):
        (self.mirror / lib.DBS[0][2]).write_bytes(b"changed")
        p = self.run_script()
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual([l for l in self.log() if l.split()[0] in ("run", "network", "volume")], [])

    def test_failure_removes_everything_it_created_by_name(self):
        p = self.run_script()
        self.assertNotEqual(p.returncode, 0)
        log = self.log()
        names = [l.split()[3] for l in log if l.startswith("run -d --name")]
        self.assertEqual(len(names), 1)
        name = names[0]
        self.assertTrue(name.startswith("algo-restore-check-"))
        self.assertIn(f"rm -f -v {name}", log)
        self.assertIn(f"network rm {name}-net", log)
        self.assertIn(f"volume rm {name}-data", log)
        self.assertTrue(any(l.startswith("network create --internal ") for l in log))
        self.assertFalse(any(" -p " in l or "--publish" in l for l in log if l.startswith("run")), "no port is published")
        for l in log:
            self.assertNotIn("prune", l.split()[:2])

    def test_keep_leaves_only_the_database_container(self):
        p = self.run_script("--keep")
        log = self.log()
        name = [l.split()[3] for l in log if l.startswith("run -d --name")][0]
        self.assertNotIn(f"rm -f -v {name}", log)
        self.assertNotIn(f"network rm {name}-net", log)
        self.assertIn("kept for the money gate", p.stdout)


if __name__ == "__main__":
    unittest.main()
