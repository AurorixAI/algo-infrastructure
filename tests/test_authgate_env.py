"""AUTH-GATE (КФ1): the eight settings of the fuse, the pools and the mail reach the container of the auth server on BOTH stacks with their defaults.

The auth service has an explicit ``environment:`` list, so a variable that is not in it never reaches the container (the quick rollback by ``.env`` would do nothing).
Plain text parsing of the ``auth-service`` block, as in ``test_k2_mail_env.py``."""
import re
import unittest
from pathlib import Path

COMPOSE = Path(__file__).resolve().parents[1] / "compose"
EXPECTED = {
    "HTTP_CONCURRENCY_LIMIT": "24",
    "HTTP_QUEUE_WAIT_SECONDS": "3",
    "DB_POOL_SIZE": "20",
    "DB_MAX_OVERFLOW": "40",
    "DB_POOL_TIMEOUT": "5",
    "THREAD_POOL_SIZE": "40",
    "SMTP_TIMEOUT_SECONDS": "5",
    "SMTP_DEADLINE_SECONDS": "10",
}


def auth_env(name: str) -> dict:
    lines = (COMPOSE / name).read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if re.fullmatch(r"  auth-service:\s*", line))
    out = {}
    for line in lines[start + 1:]:
        if re.fullmatch(r"  [A-Za-z0-9_-]+:\s*", line):
            break
        m = re.match(r"\s+- ([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


class AuthGateEnvTests(unittest.TestCase):
    def test_every_setting_passes_through_with_its_default_on_both_stacks(self):
        for name in ("docker-compose.staging.yml", "docker-compose.preview.yml"):
            env = auth_env(name)
            for key, default in EXPECTED.items():
                self.assertEqual(env.get(key), "${%s:-%s}" % (key, default), (name, key))

    def test_the_numbers_keep_the_rule_L_below_T_and_2L_plus_6_within_C(self):
        low, high = int(EXPECTED["HTTP_CONCURRENCY_LIMIT"]), int(EXPECTED["THREAD_POOL_SIZE"])
        connections = int(EXPECTED["DB_POOL_SIZE"]) + int(EXPECTED["DB_MAX_OVERFLOW"])
        self.assertLess(low, high)
        self.assertLessEqual(2 * low + 6, connections)


if __name__ == "__main__":
    unittest.main()
