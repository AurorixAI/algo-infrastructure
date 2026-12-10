"""R1-A (ALGO-74) part И5, compose: the exam service of production and stage runs under an init process with a small glibc arena count (commit 1).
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


if __name__ == "__main__":
    unittest.main()
