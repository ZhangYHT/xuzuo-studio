"""Human-like timing and input for the publication flow.

The configured action delay still decides how long a publication waits in total.
This module decides where that time goes and how it varies, so the flow does not
read like one stopwatch: most waits are short, some are longer, typing has its
own rhythm, and the publish button is pressed after a person would have read the
copy once more.
"""

import random


# Relative weight of each step. The configured range is stretched per step, so
# the sum stays close to the current uniform pause at every stop.
STEP_WEIGHTS = {
    "upload": 1.0,
    "title": 1.0,
    "caption": 1.0,
    "topic": 0.6,
    "music_open": 1.4,
    "music_search": 1.0,
    "music_pick": 1.0,
    "music_confirm": 1.0,
    "music_category": 0.8,
    "schedule": 1.0,
    "submit": 2.0,
    "generic": 1.0,
}

# Punctuation that ends a thought; a person pauses there for a moment.
SENTENCE_ENDS = "。！？!?；;"
CLAUSE_ENDS = "，,、："


class Pacing:
    """Turn one configured delay range into per-step, human-looking pauses."""

    def __init__(self, minimum_ms, maximum_ms, rng=None):
        self.minimum_ms = int(minimum_ms)
        self.maximum_ms = int(maximum_ms)
        self.rng = rng or random.Random()

    def _span(self, weight):
        return self.minimum_ms * weight, self.maximum_ms * weight

    def _sample(self, minimum, maximum):
        """Prefer short pauses with an occasional longer one, like a person."""
        span = max(0, maximum - minimum)
        if span <= 0:
            return minimum
        if self.rng.random() < 0.7:
            return int(minimum + span * self.rng.random() * 0.5)
        return int(minimum + span * (0.5 + self.rng.random() * 0.5))

    def duration(self, step="generic"):
        """Pause in milliseconds before one step of the flow."""
        weight = STEP_WEIGHTS.get(step, 1.0)
        minimum, maximum = self._span(weight)
        return self._sample(minimum, maximum)

    def chunk_pause(self):
        """Pause between two typed chunks, in milliseconds."""
        if self.maximum_ms <= 0:
            return 0
        return self._sample(25, 75)

    def punctuation_pause(self, character):
        """Longer pause after punctuation and at the end of a line."""
        if self.maximum_ms <= 0:
            return 0
        if character in SENTENCE_ENDS:
            return self._sample(120, 380)
        if character in CLAUSE_ENDS:
            return self._sample(70, 220)
        return 0

    def typing_chunks(self, text):
        """Split text into chunks a person would type in one burst."""
        index = 0
        while index < len(text):
            size = self.rng.randint(2, 6)
            chunk = text[index:index + size]
            index += size
            yield chunk

    def mouse_steps(self):
        return self.rng.randint(4, 9)

    def scroll_steps(self):
        """How many wheel moves a person makes while browsing a list."""
        return self.rng.randint(2, 5)

    def scroll_delta(self):
        """Wheel distance per move, in pixels."""
        return self.rng.randint(120, 420)

    def scroll_pause(self):
        """Pause between two wheel moves."""
        if self.maximum_ms <= 0:
            return 0
        return self._sample(200, 700)

    def point(self):
        """Where inside a control a person would land the pointer."""
        return 0.25 + self.rng.random() * 0.5

    def reading_pause(self):
        """Pause before the publish click, as if the copy was read once more."""
        if self.maximum_ms <= 0:
            return 0
        return self._sample(max(700, self.minimum_ms), max(2200, self.maximum_ms * 2))
