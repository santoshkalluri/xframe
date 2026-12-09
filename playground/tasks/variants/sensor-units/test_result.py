"""Public sample from the owner's acceptance check."""
from pathlib import Path
import unittest


class PublicSample(unittest.TestCase):
    def test_sample(self):
        lines = Path(__file__).with_name('scale.csv').read_text().splitlines()
        self.assertEqual(lines[1], "3,m")
