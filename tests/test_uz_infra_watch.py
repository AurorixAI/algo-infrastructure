"""UZ-INFRA (П1-И): the watchman knows the Uzbek screens container `algo-preview-frontend-uz` ONLY on stage; its absence on prod is no alarm,
its absence on stage is an alarm for it alone, with the owner's words «Узбекские экраны (stage)»."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_algo_watch as T  # noqa: E402

W = T.W
UZ = "algo-preview-frontend-uz"


class Watch(unittest.TestCase):
    def collect(self, target, fake):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"HOME": d}), mock.patch.object(W, "run", fake), mock.patch.object(W, "BACKUP_ROOT", d + "/none"):
                return W.collect(target, T.seeded(), T.T0, "/nonexistent")

    def test_the_list_of_stage_has_the_uzbek_container_and_the_list_of_prod_has_not(self):
        self.assertIn(UZ, W.containers("stage"))
        self.assertEqual([c for c in W.containers("prod") if c.endswith("-uz")], [])
        self.assertEqual(len(W.containers("stage")), len(set(W.containers("stage"))))

    def test_a_running_uzbek_container_on_stage_is_fine(self):
        lv = self.collect("stage", T.FakeRun())["levels"]
        self.assertEqual(lv["svc:frontend-uz"][0], 0)

    def test_a_missing_uzbek_container_on_stage_is_an_alarm_for_it_alone(self):
        lv = self.collect("stage", T.FakeRun(missing=[UZ]))["levels"]
        self.assertEqual({k: v[0] for k, v in lv.items() if k.startswith("svc:") and v[0]}, {"svc:frontend-uz": 2})

    def test_prod_never_asks_for_it_and_has_no_such_level(self):
        fake = T.FakeRun()
        lv = self.collect("prod", fake)["levels"]
        self.assertNotIn("svc:frontend-uz", lv)
        self.assertFalse([c for c, _ in fake.calls if "frontend-uz" in c])
        self.assertEqual({v[0] for k, v in lv.items() if k.startswith("svc:")}, {0})

    def test_the_stage_journal_line_with_the_new_field_frontend_is_still_read(self):
        line = T.Parser.JSON[:-1] + ',"frontend":"uz>ru"}'
        got = W.parse_line(line)
        self.assertEqual((got["family"], got["status"], got["path"]), ("stage", 500, "/api/v1/auth/me"))

    def test_the_words_of_the_letter(self):
        self.assertEqual(W.SVC["frontend-uz"][0], "Узбекские экраны (stage)")
        self.assertIn("русские работают", W.SVC["frontend-uz"][1])


if __name__ == "__main__":
    unittest.main()
