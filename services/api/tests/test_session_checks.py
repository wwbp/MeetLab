"""The two checks a researcher makes after a session (session_checks.py): did the bot drop,
and did the people say at least three things? Pure: no database, no runner."""
import unittest

from meetlab_api.session_checks import MIN_HUMAN_TURNS, session_checks


def checks(status="completed", meta=None, people=5, bot=5, replaced=False):
    return session_checks(status, meta, people, bot, replaced)


class BotDropped(unittest.TestCase):
    def test_a_session_that_ended_on_purpose_is_not_flagged(self):
        for event in ("finished", "stopped", "room_gone"):
            self.assertIsNone(checks(meta={"ended_by": event})["bot_dropped"], event)

    def test_a_running_session_with_its_first_bot_is_not_flagged(self):
        self.assertIsNone(checks("running", {})["bot_dropped"])
        self.assertIsNone(checks("running", None)["bot_dropped"])

    def test_a_bot_that_died_is_flagged(self):
        for event in ("crashed", "silent"):
            self.assertEqual(checks("error", {"ended_by": event})["bot_dropped"], "dropped", event)

    def test_a_bot_that_died_and_was_replaced_says_so(self):
        self.assertEqual(checks("error", {"ended_by": "crashed"}, replaced=True)["bot_dropped"], "dropped_replaced")

    def test_the_session_of_the_replacement_bot_is_flagged_even_while_it_runs(self):
        self.assertEqual(checks("running", {"resumes": "s1"})["bot_dropped"], "replacement")
        self.assertEqual(checks("completed", {"resumes": "s1", "ended_by": "finished"})["bot_dropped"], "replacement")

    def test_a_replacement_bot_that_died_too_is_a_drop(self):
        self.assertEqual(checks("error", {"resumes": "s1", "ended_by": "silent"})["bot_dropped"], "dropped")

    def test_a_bot_that_never_started_is_flagged(self):
        self.assertEqual(checks("error", {"ended_by": "dispatch_failed"})["bot_dropped"], "never_started")


class FewTurns(unittest.TestCase):
    def test_the_threshold_is_three(self):
        self.assertEqual(MIN_HUMAN_TURNS, 3)

    def test_fewer_than_three_things_said_by_people_is_flagged(self):
        for people in (0, 1, 2):
            self.assertTrue(checks(people=people, bot=9)["few_turns"], people)

    def test_three_or_more_is_not_flagged(self):
        self.assertFalse(checks(people=3, bot=0)["few_turns"])

    def test_what_the_bot_said_does_not_count(self):
        self.assertTrue(checks(people=2, bot=40)["few_turns"])

    def test_a_running_session_is_never_flagged_for_few_turns(self):
        self.assertFalse(checks("running", {}, people=0, bot=0)["few_turns"])

    def test_the_counts_come_back_for_the_researcher_to_judge(self):
        got = checks(people=4, bot=6)
        self.assertEqual((got["human_turns"], got["bot_turns"], got["min_human_turns"]), (4, 6, MIN_HUMAN_TURNS))


if __name__ == "__main__":
    unittest.main()
