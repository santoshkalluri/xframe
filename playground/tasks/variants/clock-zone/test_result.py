"""Public sample from the owner's acceptance check."""
from pathlib import Path
import unittest


class PublicSample(unittest.TestCase):
    def test_sample(self):
        lines = Path(__file__).with_name('local.log').read_text().splitlines()
        self.assertTrue(lines[0].startswith("2027-02-20"))
