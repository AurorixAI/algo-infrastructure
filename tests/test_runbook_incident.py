"""ALGO-68 D: every key of the watchman has a row of the one-page runbook, and the «first» sentence of the letter is the sentence of that row."""
import importlib.util
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("algo_watch", ROOT / "scripts" / "algo_watch.py")
W = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(W)
TEXT = (ROOT / "docs" / "engineering" / "RUNBOOK_INCIDENT.md").read_text(encoding="utf-8")
ROWS = {m.group(1): m.group(0) for m in re.finditer(r"^\| `([a-z0-9]+)` \|.*$", TEXT, re.M)}


class Runbook(unittest.TestCase):
    def test_every_kind_has_its_row_with_the_same_first_sentence(self):
        for kind, (_, _, first, row) in W.KINDS.items():
            self.assertIn(row, ROWS, "%s: no row «%s» in the runbook" % (kind, row))
            self.assertIn("| " + first + " |", ROWS[row], kind)

    def test_no_row_without_a_key_and_the_page_is_one_page(self):
        self.assertEqual(set(ROWS), {v[3] for v in W.KINDS.values()})
        self.assertLessEqual(len(TEXT.splitlines()), 45)

    def test_after_a_restart_of_the_cabinet_nginx_is_reloaded_and_401_is_checked_through_nginx(self):
        self.assertRegex(TEXT, r"docker restart[^\n]*ЛЮБОГО сервиса[^\n]*nginx -s reload")
        self.assertIn("api/v1/auth/me", TEXT)
        self.assertIn("401", TEXT)

    def test_the_death_of_one_worker_does_not_restart_the_container(self):
        self.assertIn("НЕ перезапускает", TEXT)

    def test_a_limit_is_always_set_as_a_pair_and_the_rollback_is_a_recreation(self):
        runbooks = (ROOT / "docs" / "engineering" / "RUNBOOKS.md").read_text(encoding="utf-8")
        for text in (TEXT, runbooks):
            self.assertIn("--memory <N>m --memory-swap <N>m", text)
            self.assertNotIn("<2N>", text)
            self.assertNotIn("только `--memory`", text)
            self.assertIn("пересоздани", text)

    def test_commands_that_read_a_log_through_a_pipe_take_the_error_stream_too_and_no_sudo_for_the_copy(self):
        for line in TEXT.splitlines():
            for cmd in re.findall(r"docker logs [^`]*?\\\|", line):
                self.assertIn("2>&1", cmd, cmd)
        self.assertNotIn("sudo /usr/local/sbin/algo-backup-prod.sh", TEXT)
        self.assertIn("docker stop $(docker ps -q --filter name=algo-preview-)", TEXT)
        self.assertIn("~/algo/algo-infrastructure/scripts/server_housekeeping.sh", TEXT)


if __name__ == "__main__":
    unittest.main()
