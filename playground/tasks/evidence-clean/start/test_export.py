"""Public smoke check for the primary key of an export."""
import json
from pathlib import Path
import unittest


class ExportSmoke(unittest.TestCase):
    def test_primary_order(self):
        config = json.loads(Path(__file__).with_name("export.json").read_text())
        self.assertEqual(config["order_by"][0], "priority")
