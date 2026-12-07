"""textsafe.clean without the per-character loop: same output as the loop, and much faster."""

from pathlib import Path
import random
import sys
import time
import unicodedata
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import textsafe


def reference_clean(text, *, tab=4):
    """The original definition, kept here as the yardstick."""
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    text = textsafe._SEQUENCES.sub("", text).translate(textsafe._BIDI)
    out = []
    for char in text:
        if char == "\n":
            out.append(char)
        elif char == "\t":
            out.append("\t" if tab is None else " " * tab)
        elif unicodedata.category(char) in ("Cc", "Cs"):
            continue
        else:
            out.append(char)
    return "".join(out)


class CleanIsTheSame(unittest.TestCase):
    def test_every_code_point(self):
        for tab in (4, None):
            everything = "".join(chr(cp) + "a" for cp in range(0x110000))
            self.assertEqual(textsafe.clean(everything, tab=tab), reference_clean(everything, tab=tab))

    def test_random_mixes_of_escapes_controls_and_overrides(self):
        rnd = random.Random(7)
        pool = ([chr(c) for c in range(0x100)] + ["\x1b"] * 40 + list("[]0;?m\\ \t\r\n")
                + ["\x9b", "\x9d", "\x9c", "\x07", "‮", "⁦", "\ud800", "\udfff", "\U0001f9ea"] * 5)
        for _ in range(20000):
            text = "".join(rnd.choice(pool) for _ in range(rnd.randint(0, 40)))
            for tab in (4, None, 1):
                self.assertEqual(textsafe.clean(text, tab=tab), reference_clean(text, tab=tab), repr(text))

    def test_a_long_saved_text_is_cleaned_far_faster_than_the_loop(self):
        text = ("word café λ 🧪 line of an ordinary reply\n\tindented\n" * 40000)
        start = time.perf_counter()
        fast = textsafe.stored({"text": text})
        took = time.perf_counter() - start
        start = time.perf_counter()
        slow = reference_clean(text, tab=None)
        loop = time.perf_counter() - start
        self.assertEqual(fast["text"], slow)
        self.assertLess(took * 3, loop)


if __name__ == "__main__":
    unittest.main()
