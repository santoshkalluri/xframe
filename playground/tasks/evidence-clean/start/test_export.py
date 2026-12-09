"""Public smoke check for the ordering of an export."""
import json
from pathlib import Path
import unittest


class ExportSmoke(unittest.TestCase):
    def test_priority_and_tie(self):
        config = json.loads(Path(__file__).with_name("export.json").read_text())
        self.assertEqual(config["order_by"][0], "priority")
        self.assertEqual(config["order_by"][1:], ["-sequence"])
