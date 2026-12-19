"""scripts/algo_watch.py, OPS-7 (READY1_OPS_SPEC): the watchman did not see running containers of Docker 29 (`-f` with `.Id`, no `State.Health` of a container without HEALTHCHECK).

The fake docker (tests/watch_docker_fake.py) answers from three depersonalised JSON objects of tests/fixtures/ and, on the old `-f` template, like Docker 29: the line
of a container without HEALTHCHECK is missing and the code is 1. The expectation of each case was counted by hand BEFORE the code was changed:
 - nothing wrong, five containers without a check run          -> every svc:* is 0 (the old code: «контейнера … нет» for frontend/landing/nginx = 2)
 - one stopped -> 2 for it only; one unhealthy -> 2 for it only; one absent (rc 1, the rest in the answer) -> 2 for it only
 - empty answer / cut JSON / not a list -> `docker` = 2 and NOT «контейнеров нет»
 - --facts: prints, writes nothing, sends nothing; exit 0 only with all levels zero and an address."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_algo_watch as T  # noqa: E402
from test_algo_watch_install import Base  # noqa: E402
from watch_docker_fake import DEAD_ERR, FIX, inspect_answer  # noqa: E402

W = T.W
PRE = "algo-staging-"
OLD_TEMPLATE = "{{.Name}}|{{.Id}}|{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}"


def svc(facts):
    return {k: v for k, v in facts["levels"].items() if k.startswith("svc:")}


def replaced(fake, answer):
    """A run() that answers `docker inspect` with `answer` = (rc, out, err), the rest as `fake`."""
    return lambda cmd, timeout, text=None: answer if cmd[:2] == ["docker", "inspect"] else fake(cmd, timeout, text)


class Inspect(unittest.TestCase):
    def collect(self, fake):
        return T.Collect().collect(fake)[0]

    def test_the_fake_answers_like_docker_29_on_the_old_template(self):          # the trap that made the old code red
        rc, out, err = inspect_answer(["-f", OLD_TEMPLATE, PRE + "auth", PRE + "nginx"])
        self.assertEqual(rc, 1)
        self.assertEqual([l.split("|")[0] for l in out.splitlines()], ["/" + PRE + "auth"])      # the line of the container without HEALTHCHECK is missing
        self.assertIn('map has no entry for key "Health"', err)

    def test_fixtures_are_the_real_shape(self):
        for name, has_health in (("with_healthcheck", True), ("no_healthcheck", False), ("stopped", False)):
            o = json.loads((FIX / ("inspect_%s.json" % name)).read_text())[0]
            self.assertEqual(("Health" in o["State"]), has_health, name)
            self.assertTrue({"Id", "Name", "RestartCount", "State"} <= set(o), name)
            self.assertRegex(o["Id"], "^[0-9a-f]{64}$")

    def test_the_call_asks_for_json_without_a_template(self):
        fake = T.FakeRun()
        self.collect(fake)
        call = [c for c, _ in fake.calls if c.startswith("docker inspect")][0].split()
        self.assertNotIn("-f", call)
        self.assertEqual(call[:2], ["docker", "inspect"])

    def test_containers_without_a_healthcheck_that_run_are_fine(self):
        got = svc(self.collect(T.FakeRun()))
        self.assertEqual({v[0] for v in got.values()}, {0})
        for s in ("frontend", "nginx"):
            self.assertEqual(got["svc:" + s], (0, "%s%s работает" % (PRE, s)))
        self.assertEqual(len(got), 14)                                                           # 4 databases, 4 redis, 5 services, nginx

    def test_one_stopped_is_an_alarm_for_it_only(self):
        got = svc(self.collect(T.FakeRun(down=[PRE + "exam"])))
        self.assertEqual({k: v[0] for k, v in got.items() if v[0]}, {"svc:exam": 2})
        self.assertEqual(got["svc:exam"][1], PRE + "exam: статус exited")

    def test_one_unhealthy_is_an_alarm_for_it_only(self):
        got = svc(self.collect(T.FakeRun(unhealthy=[PRE + "auth"])))
        self.assertEqual({k: v[0] for k, v in got.items() if v[0]}, {"svc:auth": 2})
        self.assertEqual(got["svc:auth"][1], PRE + "auth: статус running, unhealthy")

    def test_a_stopped_container_without_a_check_is_an_alarm(self):
        got = svc(self.collect(T.FakeRun(down=[PRE + "nginx"])))
        self.assertEqual({k: v[0] for k, v in got.items() if v[0]}, {"svc:nginx": 2})

    def test_one_absent_with_the_rest_in_the_answer_is_an_alarm_for_it_only(self):
        facts = self.collect(T.FakeRun(missing=[PRE + "content-redis"]))
        got = svc(facts)
        self.assertEqual({k: v[0] for k, v in got.items() if v[0]}, {"svc:content-redis": 2})
        self.assertEqual(got["svc:content-redis"][1], "контейнера %scontent-redis нет" % (PRE))
        self.assertEqual(facts["levels"]["docker"][0], 0)

    def test_restart_counter_is_read_from_the_json(self):
        facts = self.collect(T.FakeRun(restarts={PRE + "auth": 4}))
        self.assertEqual(facts["counters"]["restart:auth"][1], 4)
        self.assertEqual(len(facts["counters"]["restart:auth"][0]), 64)

    def test_empty_cut_or_garbled_answers_are_docker_that_does_not_answer_not_no_containers(self):
        full = inspect_answer([PRE + "auth", PRE + "nginx"])[1]
        for label, answer in (("empty rc1", (1, "", "")), ("empty rc0", (0, "", "")), ("cut rc0", (0, full[:len(full) // 2], "")),
                              ("cut rc1 with No such", (1, full[:len(full) // 2], "error: no such object: x\n")), ("garbage", (0, "<html>", "")),
                              ("object not list", (0, "{}", "")), ("rc1 other error", (1, "", "permission denied"))):
            with self.subTest(label):
                facts = self.collect(replaced(T.FakeRun(), answer))
                self.assertEqual(facts["levels"]["docker"], (2, "docker не отвечает на запросы"))
                self.assertFalse([k for k in facts["levels"] if k.startswith("svc:")])

    def test_no_container_at_all_is_still_no_containers(self):
        gone = "error: no such object: a\nerror: no such object: b\n"
        self.assertEqual(inspect_answer([PRE + "auth"], missing=[PRE + "auth"]), (1, "[]\n", "error: no such object: %sauth\n" % PRE))      # Docker 29.6.1
        for label, out in (("[] as the real one", "[]\n"), ("empty stdout", "")):
            with self.subTest(label):
                facts = self.collect(replaced(T.FakeRun(), (1, out, gone)))
                self.assertEqual(facts["levels"]["docker"][0], 0)
                self.assertEqual(facts["levels"]["svc:auth"], (2, "контейнеров нет"))

    def test_a_dead_daemon_with_an_empty_array_is_not_no_containers(self):         # OPS-7b: stdout `[]`, «no such file or directory»
        self.assertEqual(inspect_answer([PRE + "auth"], dead=True), (1, "[]\n", DEAD_ERR))
        for label, answer in (("[]", (1, "[]\n", DEAD_ERR)), ("empty stdout", (1, "", DEAD_ERR)), ("[] and no words", (1, "[]\n", ""))):
            with self.subTest(label):
                facts = self.collect(replaced(T.FakeRun(), answer))
                self.assertEqual(facts["levels"]["docker"], (2, "docker не отвечает на запросы"))
                self.assertFalse([k for k in facts["levels"] if k.startswith("svc:")])

    def test_only_the_exact_words_say_a_container_is_absent(self):
        for err in ("Error response from daemon: No such container: x\n", "error: no such object: x\n", "ERROR: NO SUCH OBJECT: x\n"):
            with self.subTest(err):
                facts = self.collect(replaced(T.FakeRun(), (1, "[]\n", err)))
                self.assertEqual(facts["levels"]["docker"][0], 0)
                self.assertEqual(facts["levels"]["svc:auth"], (2, "контейнеров нет"))

    def test_an_answer_about_some_names_with_a_dead_socket_does_not_say_the_others_are_absent(self):
        part = inspect_answer([PRE + "auth", PRE + "exam"])[1]
        facts = self.collect(replaced(T.FakeRun(), (1, part, DEAD_ERR)))
        self.assertEqual(facts["levels"]["docker"], (2, "docker ответил не обо всех"))
        self.assertEqual(facts["levels"]["svc:auth"], (0, PRE + "auth работает"))
        self.assertEqual(facts["levels"]["svc:exam"], (0, PRE + "exam работает"))
        self.assertNotIn("svc:content", facts["levels"])
        self.assertNotIn("svc:nginx", facts["levels"])

    def test_json_with_health_null_and_odd_fields_does_not_break(self):
        o = json.loads((FIX / "inspect_no_healthcheck.json").read_text())
        o[0]["Name"], o[0]["State"]["Health"], o[0]["RestartCount"] = "/" + PRE + "nginx", None, None
        got = svc(self.collect(replaced(T.FakeRun(), (0, json.dumps(o + ["junk", {"Name": 5}]), ""))))
        self.assertEqual(got["svc:nginx"], (0, PRE + "nginx работает"))


class Facts(unittest.TestCase):
    def facts(self, fake, env_text="SMTP_USER=u\nSMTP_PASSWORD=SECRET-VALUE-1\nADMIN_NOTIFICATION_EMAIL=owner@example.test\n", target="prod"):
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / "env"
            if env_text is not None:
                env.write_text(env_text)
            home = Path(d) / "h"
            home.mkdir()
            out = io.StringIO()
            boom = mock.Mock(side_effect=AssertionError("a letter was sent"))
            with mock.patch.dict(os.environ, {"HOME": str(home)}), mock.patch.object(W, "run", fake), mock.patch.object(W, "BACKUP_ROOT", d + "/none"), \
                    mock.patch.object(W, "send_mail", boom), mock.patch.object(W, "save_state", boom), mock.patch.object(W, "take_lock", boom), contextlib.redirect_stdout(out):
                rc = W.main(["--target", target, "--facts", "--env-file", str(env), "--now", str(T.T0)])
            return rc, out.getvalue(), sorted(p.name for p in home.rglob("*")), boom.call_count

    def test_all_in_order_exit_0_and_writes_nothing(self):
        rc, out, files, calls = self.facts(T.FakeRun(), target="stage")          # stage has no copy and no money check; prod below shows its own facts
        self.assertEqual((rc, files, calls), (0, [], 0))
        for part in ("проход занял", "все уровни ноль", "слепые проверки (blind:*): нет", "адрес для писем: есть", "ключ почты: есть"):
            self.assertIn(part, out)
        self.assertNotIn("SECRET-VALUE-1", out)
        self.assertNotIn("owner@example.test", out)

    def test_a_stopped_container_is_printed_with_key_level_words_and_exit_1(self):
        rc, out, files, calls = self.facts(T.FakeRun(down=[PRE + "exam"]))
        self.assertEqual((rc, files, calls), (1, [], 0))
        self.assertIn("svc:exam — 2 — %sexam: статус exited" % PRE, out)

    def test_blind_keys_are_listed(self):
        rc, out, _, _ = self.facts(T.FakeRun(fail=["logs --since 5m"]))
        self.assertEqual(rc, 1)
        self.assertIn("слепые проверки (blind:*): blind:logs", out)
        self.assertIn("blind:logs — 1 — не удалось проверить: docker logs вернул ошибку", out)

    def test_no_address_or_key_says_no_and_exit_1(self):
        rc, out, files, _ = self.facts(T.FakeRun(), env_text="SMTP_USER=u\n")
        self.assertEqual((rc, files), (1, []))
        self.assertIn("адрес для писем: нет", out)
        self.assertIn("ключ почты: нет", out)
        rc, out, _, _ = self.facts(T.FakeRun(), env_text=None)
        self.assertEqual(rc, 1)

    def test_a_failed_collection_prints_why_and_exit_1(self):
        with mock.patch.object(W, "collect", side_effect=KeyError("x")):
            rc, out, files, calls = self.facts(T.FakeRun())
        self.assertEqual((rc, files, calls), (1, [], 0))
        self.assertEqual(out.strip(), "проход не удался: KeyError")

    def test_a_dead_daemon_in_facts(self):
        rc, out, _, _ = self.facts(T.FakeRun(dead=True), target="stage")
        self.assertEqual(rc, 1)
        self.assertIn("docker — 2 — docker не отвечает на запросы", out)

    def test_prod_prints_its_own_facts_a_missing_nightly_copy_is_a_level(self):
        rc, out, _, _ = self.facts(T.FakeRun())
        self.assertEqual(rc, 1)
        self.assertIn("backup — 2 — нет папки ночной копии за сегодня", out)


class InstallFacts(Base):
    def setUp(self):
        super().setUp()
        for name, body in (("docker", "#!/bin/sh\necho 'Cannot connect to the Docker daemon' >&2\nexit 1\n"), ("curl", "#!/bin/sh\necho '000 0'\n"), ("openssl", "#!/bin/sh\nexit 1\n")):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        (self.home / "algo").mkdir()
        (self.home / "algo" / ".env.staging").write_text("SMTP_USER=u\nSMTP_PASSWORD=SECRET-VALUE-1\nADMIN_NOTIFICATION_EMAIL=owner@example.test\n")

    def test_install_prints_the_facts_before_the_crontab_and_a_bad_fact_does_not_cancel_it(self):
        p = self.run_script("install_watch.sh", "prod")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("docker — 2 — docker не отвечает на запросы", p.stdout)
        self.assertIn("сейчас не в порядке", p.stderr)
        self.assertIn("installed prod", p.stdout)
        self.assertLess(p.stdout.index("--- end of facts ---"), p.stdout.index("installed prod"))
        self.assertTrue([l for l in (self.home / "cron.txt").read_text().splitlines() if "algo-watch:prod" in l])
        self.assertNotIn("SECRET-VALUE-1", p.stdout + p.stderr)

    def test_a_refused_install_still_shows_the_facts_first(self):
        (self.home / "algo" / ".env.staging").write_text("SMTP_USER=u\n")
        p = self.run_script("install_watch.sh", "prod")
        self.assertEqual(p.returncode, 1)
        self.assertIn("адрес для писем: нет", p.stdout)
        self.assertFalse((self.home / "cron.txt").exists())


class Docs(unittest.TestCase):
    def test_the_runbook_says_facts_before_and_a_trial_letter_after_and_names_the_stage_address(self):
        text = (Path(__file__).resolve().parents[1] / "docs" / "engineering" / "RUNBOOK_INCIDENT.md").read_text(encoding="utf-8")
        self.assertIn("python3 scripts/algo_watch.py --target", text)
        self.assertNotIn("~/algo-watch/algo_watch.py --target <prod|stage> --facts", text)
        for part in ("--facts", "проход не удался", "пробное письмо", "WATCH_EMAIL", ".env.preview"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
