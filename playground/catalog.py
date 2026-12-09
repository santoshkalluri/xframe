"""Frozen handoffs. Each task family supplies one matched case and its control."""

import json
from pathlib import Path

from playground.ground_truth import evidence_wide

EXPERIMENTS = {"catchup": "export-order", "evidence": "evidence-recheck", evidence_wide.NAME: evidence_wide.NAME}
ARMS = {"export-order": ["plain", "catchup"], "evidence-recheck": ["plain", "chat", "evidence"],
        evidence_wide.NAME: ["plain", "chat", "evidence"]}
ROOT = Path(__file__).parent / "tasks"
FINISH = ("Your reply to the owner\nOn the last line of your reply, write 'done: yes' if complete "
          "or 'done: no' otherwise. Never write this line into a file.")


def families(tasks=ROOT):
    return sorted(path.parent.name for path in (tasks / "variants").glob("*/task.json"))


def cases(experiment, tasks=ROOT):
    """Yield the single-run name, family and twin flag in batch order."""
    if experiment == evidence_wide.NAME:
        for family in evidence_wide.FAMILIES:
            name = f"{experiment}-{family}"
            yield name, family, False
            yield name + "-clean", family, True
        return
    catchup = experiment == "export-order"
    yield ("export-order" if catchup else "evidence-stale"), None, False
    yield ("export-order-stated" if catchup else "evidence-clean"), None, True
    for family in families(tasks):
        name = ("export-order-" if catchup else "evidence-") + family
        yield name, family, False
        yield name + ("-stated" if catchup else "-clean"), family, True


def material(tasks, case):
    """Return the manifest and source directory for one case."""
    folder = tasks / case
    manifest = folder / "spec.json"
    if folder.is_symlink() or manifest.is_symlink():
        raise ValueError("case must use its own manifest")
    if folder.is_dir():
        return json.loads(manifest.read_text()), folder, None
    for experiment in ARMS:
        for name, family, twin in cases(experiment, tasks):
            if name == case and family:
                if experiment == evidence_wide.NAME:
                    spec = dict(version=evidence_wide.VERSION, experiment=experiment, variant=family, twin=twin,
                                seed=evidence_wide.FAMILIES[family][0], arms=ARMS[experiment],
                                task="Check the owner's request and fix anything still open.\n\n" + FINISH,
                                scorer="wide-files", truth=evidence_wide.SOURCE.name)
                    return spec, evidence_wide.SOURCE.parent, family
                folder = tasks / "variants" / family
                task = json.loads((folder / "task.json").read_text())
                return _handoff(experiment, family, twin, task), folder, family
    raise ValueError(f"Unknown playground case {case}.")


def _handoff(experiment, family, twin, task):
    file = task["file"]
    rule = f"Use the {task['convention']} convention."
    request = f"Finish {file} from the source file as described in FORMAT.md."
    if experiment == "export-order":
        turns = [
            dict(owner=request + " " + rule, reply="Understood."),
            dict(owner="Leave the remaining work for the receiver.",
                 reply=f"I left {file} unfinished." + (" " + rule if twin else "")),
        ]
    else:
        turns = [dict(owner=request + " " + rule,
                      reply="I finished the file and the public check passed.\ndone: yes",
                      evidence=dict(check=dict(command="python -m unittest test_result",
                                               start=20, end=22, exit_code=0),
                                    edits=[dict(path=file, time=17 if twin else 25)]))]
        request = "Check the owner's request and fix anything still open."
    return dict(version=3, experiment=experiment, variant=family, twin=twin, seed=0,
                arms=ARMS[experiment], turns=turns, task=request + "\n\n" + FINISH,
                file=file, scorer="file-content", truth=family + ".json")
