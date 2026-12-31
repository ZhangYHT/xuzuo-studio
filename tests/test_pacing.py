"""The pacing profile turns one delay range into human-looking pauses."""

import random
from unittest import TestCase

from workbench.pacing import Pacing, STEP_WEIGHTS


class PacingTests(TestCase):
    def test_each_step_stays_inside_the_configured_range(self):
        pacing = Pacing(300, 1000, rng=random.Random(7))
        for step, weight in STEP_WEIGHTS.items():
            for _ in range(50):
                value = pacing.duration(step)
                self.assertGreaterEqual(value, int(300 * weight))
                self.assertLessEqual(value, int(1000 * weight))

    def test_zero_delay_means_no_pause_at_all(self):
        pacing = Pacing(0, 0, rng=random.Random(1))
        self.assertEqual(pacing.duration("submit"), 0)
        self.assertEqual(pacing.reading_pause(), 0)

    def test_typing_chunks_reassemble_the_original_text(self):
        pacing = Pacing(300, 1000, rng=random.Random(3))
        text = "正文第一行，#话题 和第二行。收尾"
        self.assertEqual("".join(pacing.typing_chunks(text)), text)

    def test_punctuation_pauses_longer_than_between_chunks(self):
        pacing = Pacing(300, 1000, rng=random.Random(5))
        sentence = min(pacing.punctuation_pause("。") for _ in range(20))
        clause = min(pacing.punctuation_pause("，") for _ in range(20))
        self.assertEqual(pacing.punctuation_pause("正"), 0)
        self.assertGreater(sentence, clause)
        self.assertGreater(clause, 0)

    def test_pauses_are_not_a_fixed_interval(self):
        pacing = Pacing(300, 1000, rng=random.Random(11))
        values = {pacing.duration("caption") for _ in range(50)}
        self.assertGreater(len(values), 10)

    def test_pointer_lands_away_from_the_control_edges(self):
        pacing = Pacing(300, 1000, rng=random.Random(13))
        points = [pacing.point() for _ in range(50)]
        self.assertTrue(all(0.25 <= value <= 0.75 for value in points))
        self.assertGreater(len(set(points)), 10)

    def test_a_seeded_profile_is_reproducible(self):
        left = Pacing(300, 1000, rng=random.Random(17))
        right = Pacing(300, 1000, rng=random.Random(17))
        self.assertEqual([left.duration("submit") for _ in range(10)],
                         [right.duration("submit") for _ in range(10)])
