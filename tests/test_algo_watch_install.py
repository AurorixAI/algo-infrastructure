"""scripts/install_watch.sh, scripts/install_mac_pull.sh and the mark of scripts/pull_prod_backups.sh (ALGO-68, A9, A10).
Fake `crontab`, `ssh`, `rsync` in front of PATH, HOME = a temporary folder, a local SMTP receiver: nothing outside the folder is touched."""
import os
import subprocess
import sys
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_algo_watch_e2e import Sink  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"

FAKE_CRONTAB = r'''#!/bin/sh
f="$HOME/cron.txt"
if [ "$1" = "-l" ]; then [ -f "$f" ] && cat "$f" && exit 0; echo "no crontab for algo" >&2; exit 1; fi
if [ -n "$FAKE_CRON_BREAK" ] && grep -q algo-watch "$1"; then tail -n +2 "$1" > "$f"; else cp "$1" "$f"; fi
'''
FAKE_SSH = r'''#!/bin/sh
echo "$@" >> "$HOME/ssh.log"
[ -n "$FAKE_SSH_FAIL" ] && exit 255
exit 0
'''
FAKE_RSYNC = r'''#!/bin/sh
mirror="$(eval echo \$$#)"
d="$mirror/20261214"; mkdir -p "$d"
printf 'data' > "$d/algo-staging-auth-db.dump"
[ -n "$FAKE_FIG" ] && printf 'fig' > "$d/figures.tar"
if [ -n "$FAKE_BAD_SUMS" ]; then echo "0000  algo-staging-auth-db.dump" > "$d/SHA256SUMS"; else echo "$FAKE_SUM  algo-staging-auth-db.dump" > "$d/SHA256SUMS"; fi
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.bin = Path(self.tmp.name) / "bin"
        self.home.mkdir()
        self.bin.mkdir()
        for name, body in (("crontab", FAKE_CRONTAB), ("ssh", FAKE_SSH), ("rsync", FAKE_RSYNC)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.sink = Sink()
        self.addCleanup(self.sink.close)

    def run_script(self, script, *args, **extra):
        env = dict(os.environ, HOME=str(self.home), PATH=str(self.bin) + os.pathsep + os.environ["PATH"], WATCH_SMTP_HOST="127.0.0.1",
                   WATCH_SMTP_PORT=str(self.sink.port), ALGO_BACKUP_ROOT=str(self.home / "algolab-backups"), FAKE_SUM=sha256(b"data").hexdigest())
        env.update(extra)
        return subprocess.run(["bash", str(SCRIPTS / script)] + list(args), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                              universal_newlines=True)


class Install(Base):
    def env_file(self, text="SMTP_USER=u\nSMTP_PASSWORD=p\nADMIN_NOTIFICATION_EMAIL=owner@example.test\n", name=".env.staging"):
        (self.home / "algo").mkdir(exist_ok=True)
        (self.home / "algo" / name).write_text(text)

    def cron(self):
        f = self.home / "cron.txt"
        return f.read_text().splitlines() if f.exists() else []

    def test_install_is_repeatable_keeps_other_lines_sends_the_trial_letter_and_removes(self):
        self.env_file()
        self.env_file(name=".env.preview")
        (self.home / "cron.txt").write_text("0 3 * * * /usr/local/sbin/other-job\n5 * * * * echo keep\n")
        p = self.run_script("install_watch.sh", "prod")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("other lines: 2", p.stdout)
        self.assertEqual(len(self.cron()), 3)
        self.assertEqual(len([l for l in self.cron() if "algo-watch:prod" in l]), 1)
        self.assertEqual([str(m["Subject"]) for m in self.sink.letters], ["[ALGO] Сторож ALGO установлен"])
        self.assertTrue((self.home / "algo-watch" / "algo_watch.py").exists())
        self.assertEqual(self.run_script("install_watch.sh", "prod").returncode, 0)
        self.assertEqual(len(self.cron()), 3)                                         # a repeat adds nothing
        self.assertEqual(self.run_script("install_watch.sh", "stage").returncode, 0)
        self.assertEqual(len(self.cron()), 4)
        self.assertTrue(self.sink.letters[-1]["Subject"].startswith("[stage]"))
        p = self.run_script("install_watch.sh", "prod", "--remove")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.cron()), 3)
        self.assertEqual([l for l in self.cron() if "algo-watch:" in l and "prod" in l], [])
        self.assertIn("0 3 * * * /usr/local/sbin/other-job", self.cron())

    def test_a_new_install_after_a_removal_starts_the_state_again_and_a_repeat_keeps_it(self):
        self.env_file()
        state = self.home / "algo-watch" / "state.json"
        self.assertEqual(self.run_script("install_watch.sh", "prod").returncode, 0)
        state.write_text('{"v": 1, "keys": {}, "last_run": 1000}')
        self.assertEqual(self.run_script("install_watch.sh", "prod").returncode, 0)             # the line is there: a repeat, the state stays
        self.assertTrue(state.exists())
        self.assertEqual(self.run_script("install_watch.sh", "prod", "--remove").returncode, 0)
        self.assertTrue(state.exists())                                                          # the removal keeps the files
        self.assertEqual(self.run_script("install_watch.sh", "prod").returncode, 0)             # no line: the old «last run» would be told as «server did not work»
        self.assertFalse(state.exists())

    def test_the_state_of_the_other_target_is_not_touched(self):
        self.env_file()
        self.env_file(name=".env.preview")
        other = self.home / "algo-watch" / "state-stage.json"
        self.assertEqual(self.run_script("install_watch.sh", "stage").returncode, 0)
        self.assertEqual(self.run_script("install_watch.sh", "stage", "--remove").returncode, 0)
        other.write_text('{"v": 1, "keys": {}, "last_run": 1000}')
        self.assertEqual(self.run_script("install_watch.sh", "prod").returncode, 0)
        self.assertTrue(other.exists())

    def test_refuses_without_address_or_key_and_leaves_the_crontab(self):
        for text in ("SMTP_USER=u\nSMTP_PASSWORD=p\n", "SMTP_USER=u\nADMIN_NOTIFICATION_EMAIL=a@b.test\n", "WATCH_EMAIL=a@b.test\nSMTP_PASSWORD=p\n"):
            self.env_file(text)
            (self.home / "cron.txt").write_text("5 * * * * echo keep\n")
            p = self.run_script("install_watch.sh", "prod")
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual(self.cron(), ["5 * * * * echo keep"])
        self.assertEqual(self.sink.letters, [])

    def test_when_other_lines_change_the_saved_crontab_comes_back(self):
        self.env_file()
        (self.home / "cron.txt").write_text("1 * * * * first\n2 * * * * second\n")
        p = self.run_script("install_watch.sh", "prod", FAKE_CRON_BREAK="1")
        self.assertEqual(p.returncode, 1)
        self.assertIn("refuse: other crontab lines changed", p.stderr)
        self.assertEqual(self.cron(), ["1 * * * * first", "2 * * * * second"])
        self.assertTrue(list((self.home / "algo-watch").glob("crontab.before.*")))     # the copy before the edit stays


class MacPull(Base):
    def prepare(self):
        (self.home / "algolab-backups").mkdir()

    def test_mark_is_touched_after_a_good_pull(self):
        self.prepare()
        p = self.run_script("pull_prod_backups.sh")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("touch ~/algo-watch/mac_pull_ok", (self.home / "ssh.log").read_text())

    def test_figures_are_presented_next_to_the_dumps_and_an_old_folder_without_them_is_no_error(self):
        self.prepare()
        p = self.run_script("pull_prod_backups.sh", FAKE_FIG="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        shown = list((self.home / "algolab-backups" / "prod").glob("*/prod_figures_*.tar"))
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0].read_bytes(), b"fig")
        index = self.home / "algolab-backups" / "prod" / "СПИСОК_БЭКАПОВ.txt"
        self.assertRegex([l for l in index.read_text().splitlines() if "OK" in l][0], r"/ [0-9.]+[KMB]$")
        (self.home / "algolab-backups" / ".mirror" / "20261214" / "figures.tar").unlink()   # the folder of an older copy: no figures
        p = self.run_script("pull_prod_backups.sh")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue([l for l in index.read_text().splitlines() if "OK" in l][0].endswith("/ —"))

    def test_no_mark_after_a_bad_sum_and_a_failed_mark_does_not_fail_the_pull(self):
        self.prepare()
        p = self.run_script("pull_prod_backups.sh", FAKE_BAD_SUMS="1")
        self.assertEqual(p.returncode, 1)
        self.assertFalse((self.home / "ssh.log").exists())
        p = self.run_script("pull_prod_backups.sh", FAKE_SSH_FAIL="1")
        self.assertEqual(p.returncode, 0)
        self.assertIn("mark on the server failed", (self.home / "algolab-backups" / "pull.log").read_text())

    def test_install_step_refreshes_the_launchd_copy_and_checks_it_with_diff(self):
        p = self.run_script("install_mac_pull.sh")
        self.assertEqual(p.returncode, 0, p.stderr)
        copy = self.home / "algolab-backups" / "bin" / "pull_prod_backups.sh"
        self.assertEqual(copy.read_bytes(), (SCRIPTS / "pull_prod_backups.sh").read_bytes())
        self.assertIn("up to date", p.stdout)


if __name__ == "__main__":
    unittest.main()
