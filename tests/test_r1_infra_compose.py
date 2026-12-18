"""R1-A (ALGO-74) part И5, compose: the exam service of production and stage runs under an init process with a small glibc arena count (commit 1); the CPU weights / limits of the
machine shared by production and stage are fixed by the table below (commit 2, applied only after the repeated load run and the owner's «да»).
Parsed with PyYAML when it is available (the auth venv has it), otherwise the module is skipped."""
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:                                      # the plain macOS python of the dev machine has no PyYAML
    yaml = None

COMPOSE = Path(__file__).resolve().parents[1] / "compose"


def services(name):
    return yaml.safe_load((COMPOSE / name).read_text(encoding="utf-8"))["services"]


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class ExamInit(unittest.TestCase):
    def test_exam_of_production_and_stage_has_an_init_process_and_two_arenas(self):
        for f in ("docker-compose.staging.yml", "docker-compose.preview.yml"):
            exam = services(f)["exam-service"]
            self.assertIs(exam.get("init"), True, f)
            self.assertEqual(str(exam["environment"]["MALLOC_ARENA_MAX"]), "2", f)


# container -> (production: cpu_shares, cpus), (stage: cpus, cpu_shares, memswap = mem_limit)
PROD = {"auth-service": (1024, None), "diagnostic-service": (1024, None), "exam-service": (1024, 2.0), "content-service": (1024, None), "frontend": (1024, None)}
STAGE_CPUS = {"auth-service": 2.0, "exam-service": 1.5, "diagnostic-service": 1.0, "content-service": 0.5, "frontend": 1.0}


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class Limits(unittest.TestCase):
    def test_production_application_services_weigh_1024_and_only_exam_has_a_ceiling(self):
        s = services("docker-compose.staging.yml")
        for name, (shares, cpus) in PROD.items():
            self.assertEqual(s[name].get("cpu_shares"), shares, name)
            self.assertEqual(s[name].get("cpus"), cpus, name)
        for name, svc in s.items():
            if name not in PROD:
                self.assertNotIn("cpus", svc, f"{name}: production databases, redis and nginx are not touched (a recreate is downtime)")
                self.assertNotIn("cpu_shares", svc, name)

    def test_stage_weighs_128_everywhere_has_cpu_ceilings_on_services_and_no_swap_for_them(self):
        s = services("docker-compose.preview.yml")
        for name, svc in s.items():
            self.assertEqual(svc.get("cpu_shares"), 128, name)
            if name in STAGE_CPUS:
                self.assertEqual(svc.get("cpus"), STAGE_CPUS[name], name)
                self.assertEqual(svc.get("memswap_limit"), svc["mem_limit"], f"{name}: memswap_limit must equal mem_limit (no swap)")
            else:
                self.assertNotIn("cpus", svc, f"{name}: databases and redis of stage have no cpu ceiling")
                self.assertNotIn("memswap_limit", svc, f"{name}: the databases of stage keep their swap (an OOM of a 256 MB database would break the gates)")
        self.assertGreaterEqual(STAGE_CPUS["frontend"], 1.0, "screens of stage must not get less than one core (the load run measures their p95)")


if __name__ == "__main__":
    unittest.main()
