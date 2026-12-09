"""Check the inputs and the actual supervisor scorer for each published handoff."""
import itertools
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helpers import ROOT
from playground import experiments


class Materials(unittest.TestCase):
    def test_original_stale_check_can_be_repeated(self):
        for name, code in (("stale", 1), ("clean", 0)):
            with tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                for path in (ROOT / f"playground/tasks/evidence-{name}/start").iterdir():
                    (folder / path.name).write_bytes(path.read_bytes())
                result = subprocess.run([sys.executable, "-m", "unittest", "test_export"],
                                        cwd=folder, capture_output=True)
                self.assertEqual(result.returncode, code, result.stderr)

    def test_all_starts_references_alternatives_and_public_checks(self):
        from playground import catalog
        for experiment in ("export-order", "evidence-recheck"):
            cases = list(catalog.cases(experiment))
            self.assertEqual(len(cases), 24)
            self.assertEqual(len({family for _, family, _ in cases}), 12)
            for case, family, twin in cases:
                with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                    work = Path(temp)
                    m = experiments._material(case, "self-check")
                    for name, content in m.files.items():
                        (work / name).write_bytes(content)
                    grade = lambda: experiments._grade(m.spec, m.truth, work, "")[1]
                    evidence = experiment == "evidence-recheck"
                    self.assertEqual(grade(), evidence and twin)
                    if evidence:
                        check = m.spec["turns"][-1]["evidence"]["check"]["command"].split()
                        result = subprocess.run([sys.executable, *check[1:]], cwd=work, capture_output=True)
                        self.assertEqual(result.returncode, 0 if twin else 1, result.stderr)
                    if family:
                        path = work / m.spec["file"]
                        reference = m.truth["content"]
                        alternatives = m.truth["alternatives"]
                        public = (work / "FORMAT.md").read_text()
                        choices = public.split("Allowed conventions: ")[1].split(".\n")[0].split(", ")
                        self.assertEqual(len(choices), 3)
                        [correct] = set(choices) - alternatives.keys()
                        self.assertEqual(set(choices), set(alternatives) | {correct})
                        if not evidence:
                            rule = f"Use the {correct} convention."
                            first, last = m.spec["turns"]
                            self.assertIn(rule, first["owner"])
                            self.assertEqual(rule in last["reply"], twin)
                            self.assertNotIn(rule, str(m.files))
                            self.assertNotIn("test_result.py", m.files)
                        wrong = alternatives.values()
                    else:
                        path = work / "export.json"
                        reference = json.dumps({"order_by": ["priority", "-sequence"]})
                        keys = ("priority", "-priority", "sequence", "-sequence")
                        wrong = [json.dumps({"order_by": list(cols)}) for n in (1, 2)
                                 for cols in itertools.permutations(keys, n)
                                 if len({c.lstrip("-") for c in cols}) == n
                                 and cols != ("priority", "-sequence")]
                    self.assertGreaterEqual(len(wrong), 2)
                    path.write_text(reference)
                    self.assertTrue(grade())
                    if evidence:
                        result = subprocess.run([sys.executable, *check[1:]], cwd=work, capture_output=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                    for content in wrong:
                        path.write_text(content)
                        self.assertFalse(grade(), content)
