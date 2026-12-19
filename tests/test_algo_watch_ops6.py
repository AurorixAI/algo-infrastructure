"""scripts/algo_watch.py after the third check by Opus (READY1_OPS_SPEC, OPS-6, items 5-6). The clock is always given (212): a day of December 2026.
The scenario of item 5 is the run of the checker `artifacts/money1-stage/.cache/opus_last/ops/w3.py` (a letter «not told for 13 hours»)."""
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_algo_watch as T  # noqa: E402

W, FAIL, OK = T.W, T.FAIL, T.OK
KEYS = ["svc:auth", "svc:exam", "svc:diagnostic"]


def at(h, m=0, d=14):
    return int(datetime(2026, 12, d, h, m, tzinfo=W.TK).timestamp())


def flap_then_death(flap_hours, bad=10, good=20, limit=13 * 3600):
    """Three services blink (bad / good minutes, shifted by 7 minutes each) for `flap_hours`; then the first one dies for good.
    -> (time of the death, [(time, mail)] that the receiver took)."""
    start = at(9, 1)
    death = start + flap_hours * 3600
    t = start
    st = W.new_state(t - 60)
    st["last_run"] = t - 60
    st["morning_day"] = W.tk(t).strftime("%Y-%m-%d")
    mails = []
    while t < death + limit // 4:
        minute = (t - start) // 60
        levels = {}
        for i, k in enumerate(KEYS):
            if t >= death and i == 0:
                levels[k] = FAIL
            else:
                levels[k] = FAIL if (minute + i * 7) % (bad + good) < bad else OK
        mail, new = W.decide({"target": "prod", "levels": levels}, st, t)
        if mail:
            st = W.commit_sent(new, mail, t)
            mails.append((t, mail))
        else:
            st = new
        t += 60
    return death, mails


def last_word(mails, until):
    """The type of the last letter (up to `until`) that names svc:auth; the morning letter counts as `down` when it says that not everything works."""
    word = None
    for t, m in mails:
        if t > until:
            break
        for i in m["items"]:
            if i["key"] == "svc:auth":
                word = i["type"] if i["level"] == 2 or i["type"] == "up" else "level%d" % i["level"]
    return word


class FlapDeath(unittest.TestCase):
    def test_05_three_services_blink_nine_hours_one_dies_the_owner_knows_it_is_bad_within_twelve_minutes(self):
        for hours, bad, good in ((9, 10, 20), (9, 20, 20), (9, 30, 30), (14, 10, 20)):
            death, mails = flap_then_death(hours, bad, good)
            word = last_word(mails, death + 12 * 60)
            self.assertIn(word, ("down", "escalate", "repeat"), (hours, bad, good, word))         # «flap» / «up» / nothing: the owner thinks it is fine or blinking

    def test_05b_the_first_letter_after_a_flap_for_a_key_that_stands_bad_is_a_new_alarm(self):
        s = T.Sim()
        s.run([1, 1, 0, 0, 1, 1, 0, 0] + [1] * 40)
        self.assertEqual([i["type"] for i in s.mails[-1][1]["items"]], ["down"])
        self.assertTrue(W._hard(s.mails[-1][1]["items"]))


class Reserve(unittest.TestCase):
    def test_05c_ten_letters_of_the_day_are_kept_for_a_new_alarm_the_soft_ones_stop_before(self):
        now = at(14)
        st = T.seeded(now)
        st["sent"] = [now - 3600 * 2 - 60 * i for i in range(W.LIMIT_DAY - W.ALARM_RESERVE)]       # 30 letters today, none this hour
        st["keys"] = {}
        warn = {"levels": {"disk": (1, "81 %")}}                                                    # a warning: soft
        mail, _ = W.decide(warn, W.decide(warn, st, now - 60)[1], now)
        self.assertIsNone(mail)
        mail, _ = W.decide({"levels": {"svc:auth": FAIL}}, W.decide({"levels": {"svc:auth": FAIL}}, st, now - 60)[1], now)
        self.assertIsNotNone(mail)                                                                  # a new alarm still goes
        self.assertTrue(W._hard(mail["items"]))


class RetryAt(unittest.TestCase):
    def test_06_a_retry_far_in_the_future_is_cut_to_ten_minutes_from_now(self):
        now = at(10)
        st = T.seeded(now)
        st["retry_at"] = now + 6 * 3600                       # the clock jumped: the saved moment is hours ahead
        _mail, new = W.decide({"levels": {"svc:auth": OK}}, st, now)
        self.assertLessEqual(new["retry_at"], now + W.RETRY_UNCLEAR)

    def test_06b_the_real_retry_of_ten_minutes_is_kept_and_a_past_one_does_not_change(self):
        now = at(10)
        st = T.seeded(now)
        st["retry_at"] = now + 5 * 60
        self.assertEqual(W.decide({"levels": {}}, st, now)[1]["retry_at"], now + 5 * 60)
        st["retry_at"] = now - 100
        self.assertEqual(W.decide({"levels": {}}, st, now)[1]["retry_at"], now - 100)

    def test_06c_after_the_jump_a_new_alarm_goes_out_within_ten_minutes(self):
        now = at(10)
        st = T.seeded(now)
        st["retry_at"] = now + 6 * 3600
        sent = None
        for m in range(0, 14):
            mail, st = W.decide({"levels": {"svc:auth": FAIL}}, st, now + m * 60)
            if mail:
                sent = m
                break
        self.assertIsNotNone(sent)
        self.assertLessEqual(sent, 12)


if __name__ == "__main__":
    unittest.main()
