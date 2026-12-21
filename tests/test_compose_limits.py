"""ALGO-68 B1-B7: memory limits of production and stage in the compose files. Plain unittest, NO PyYAML (CI and the dev machine have none): the files are read as text,
the services are the keys at two spaces of the `services:` block, their settings the lines at four spaces."""
import importlib.util
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "compose"
SPEC = importlib.util.spec_from_file_location("algo_watch", ROOT / "scripts" / "algo_watch.py")
W = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(W)


def services(name):
    text = (COMPOSE / name).read_text(encoding="utf-8")
    block = text.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    out, cur = {}, None
    for line in block.splitlines():
        m = re.match(r"^  ([a-z][a-z-]*):\s*$", line)
        if m:
            cur = out.setdefault(m.group(1), {})
            continue
        m = re.match(r"^    ([a-z_]+):\s*(.*?)\s*(?:\s#.*)?$", line)
        if cur is not None and m:
            cur[m.group(1)] = m.group(2)
    return out


def mb(v):
    m = re.fullmatch(r"(\d+)([mg])", v)
    return int(m.group(1)) * (1024 if m.group(2) == "g" else 1)


PROD = {"auth-db": 512, "diagnostic-db": 512, "exam-db": 512, "content-db": 768,
        "auth-redis": 128, "diagnostic-redis": 128, "exam-redis": 128, "content-redis": 128,
        "auth-service": 1536, "diagnostic-service": 768, "exam-service": 1536, "content-service": 512, "frontend": 768, "nginx": 256}
STAGE = {"auth-db": 384, "diagnostic-db": 256, "exam-db": 256, "content-db": 256,
         "auth-redis": 64, "diagnostic-redis": 64, "exam-redis": 64, "content-redis": 64,
         "auth-service": 1536, "diagnostic-service": 512, "exam-service": 1536, "content-service": 512, "frontend": 256, "frontend-uz": 256, "landing": 128}
APPS = ("auth-service", "diagnostic-service", "exam-service", "content-service", "frontend", "nginx")


class Limits(unittest.TestCase):
    def test_every_service_of_both_files_has_a_memory_limit_and_the_list_is_whole(self):
        for f, table in (("docker-compose.staging.yml", PROD), ("docker-compose.preview.yml", STAGE)):
            s = services(f)
            self.assertGreaterEqual(len(s), len(table), f)
            self.assertEqual(set(s), set(table), f)
            for name, svc in s.items():
                self.assertIn("mem_limit", svc, "%s: %s has no mem_limit" % (f, name))
                self.assertEqual(mb(svc["mem_limit"]), table[name], "%s: %s" % (f, name))

    def test_production_swap_equals_the_limit_for_services_not_for_databases_and_redis(self):
        s = services("docker-compose.staging.yml")
        for name, svc in s.items():
            if name in APPS:
                self.assertEqual(svc.get("memswap_limit"), svc["mem_limit"], name)
            else:
                self.assertNotIn("memswap_limit", svc, name)

    def test_redis_maxmemory_is_at_most_three_quarters_of_the_limit(self):
        for f, want in (("docker-compose.staging.yml", 96), ("docker-compose.preview.yml", 48)):
            text = (COMPOSE / f).read_text(encoding="utf-8")
            s = services(f)
            for name, svc in s.items():
                if name.endswith("-redis"):
                    m = re.search(r"--maxmemory (\d+)mb", svc["command"])
                    self.assertTrue(m, name)
                    self.assertEqual(int(m.group(1)), want, "%s: %s" % (f, name))
                    self.assertLessEqual(int(m.group(1)) * 4, mb(svc["mem_limit"]) * 3, name)
            self.assertEqual(len(re.findall(r"--maxmemory \d+mb", text)), 4)

    def test_every_service_of_stage_dies_first_when_the_machine_runs_out(self):
        for name, svc in services("docker-compose.preview.yml").items():
            self.assertEqual(svc.get("oom_score_adj"), "500", name)
        for name, svc in services("docker-compose.staging.yml").items():
            self.assertNotIn("oom_score_adj", svc, name)

    def test_the_reason_of_oom_score_adj_is_written_once_on_top_and_the_old_lines_keep_their_order(self):
        text = (COMPOSE / "docker-compose.preview.yml").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"(?m)^    oom_score_adj: 500$", text)), 15)               # the lines themselves carry no comment
        self.assertEqual(len(re.findall(r"oom_score_adj", text.split("\nservices:\n", 1)[0])), 1)   # one comment, above the services
        self.assertEqual(len(re.findall(r"#.*oom_score_adj|oom_score_adj.*#", text)), 1)
        for name, svc in services("docker-compose.preview.yml").items():                          # the lines that stood before are not moved: the diff shows only what was added
            keys = list(svc)
            if name != "landing":
                self.assertLess(keys.index("mem_limit"), keys.index("cpu_shares"), name)
            if "memswap_limit" in svc:
                self.assertEqual(keys.index("memswap_limit"), keys.index("mem_limit") + 1, name)

    def test_stage_services_keep_their_swap_equal_to_the_limit(self):
        for name, svc in services("docker-compose.preview.yml").items():
            if name in ("auth-service", "diagnostic-service", "exam-service", "content-service", "frontend", "frontend-uz"):
                self.assertEqual(svc.get("memswap_limit"), svc["mem_limit"], name)

    def test_the_sum_of_the_limits(self):
        self.assertEqual(sum(PROD.values()), 8192)
        self.assertEqual(sum(STAGE.values()), 6144)
        self.assertEqual(sum(mb(v["mem_limit"]) for v in services("docker-compose.staging.yml").values()), 8192)
        self.assertEqual(sum(mb(v["mem_limit"]) for v in services("docker-compose.preview.yml").values()), 6144)

    def test_the_landing_container_of_production_is_gone_and_nothing_depends_on_it(self):
        self.assertNotIn("landing", services("docker-compose.staging.yml"))
        text = (COMPOSE / "docker-compose.staging.yml").read_text(encoding="utf-8")
        self.assertNotIn("algo-staging-landing", text)
        for conf in (ROOT / "nginx" / "conf.d").glob("*.conf"):
            live = "\n".join(l for l in conf.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("#"))
            self.assertNotIn("algo-staging-landing", live, conf.name)


class WatchmanList(unittest.TestCase):
    def test_the_containers_of_the_watchman_are_the_services_of_compose(self):
        for target, f in (("prod", "docker-compose.staging.yml"), ("stage", "docker-compose.preview.yml")):
            names = set(re.findall(r"^    container_name: (\S+)", (COMPOSE / f).read_text(encoding="utf-8"), re.M))
            self.assertEqual(set(W.containers(target)), names, target)
            self.assertEqual(len(W.containers(target)), len(names))


if __name__ == "__main__":
    unittest.main()
