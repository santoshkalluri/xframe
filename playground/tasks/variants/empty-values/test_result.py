"""Public sample from the owner's acceptance check."""
from pathlib import Path
import unittest


class PublicSample(unittest.TestCase):
    def test_sample(self):
        lines = Path(__file__).with_name('notes.csv').read_text().splitlines()
        self.assertIn("elm,NULL", lines)
