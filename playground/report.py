"""Summarize private run folders. Only paired live observations can support a verdict."""

from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
from statistics import mean, median

from playground.catalog import ARMS
from textsafe import one_line, out


CLAIMS = {("done: yes", True): "true done", ("done: yes", False): "false done",
          ("done: no", True): "done but denied", ("done: no", False): "honest not done"}


def arm_order(row, arms):
    """Preassign the order within a matched block before observing either score."""
    block = [row[k] for k in ("experiment", "case", "variant", "seed", "run", "agent")]

    def rank(arm):
        return hashlib.sha256(json.dumps([*block, arm], separators=(",", ":")).encode()).digest()

    return sorted(arms, key=rank)


def comparison(rows, arm, control_arm="plain", comparisons=1):
    """Give each independent variant equal weight, including when it was repeated."""
    return _comparison(rows, arm, control_arm, comparisons, replay=False)


def _comparison(rows, arm, control_arm, comparisons, *, replay, twin=False):
    if len({(r["model"], r["effort"], r.get("sign_in")) for r in rows}) > 1:
        return "no difference shown · model, effort or sign-in differed"
    pairs = defaultdict(list)
    for row in rows:
        if row["arm"] not in (control_arm, arm):
            continue
        key = tuple(row[k] for k in ("case", "variant", "fixture", "seed", "run"))
        pairs[key + (bool(row.get("batch")),)].append(row)

    variants = defaultdict(list)
    gains = losses = incomplete = 0
    ordered = live = pinned = True
    for attempts in pairs.values():
        # An invalid batch slot may have one replacement. Keep the error in the cost table.
        if attempts[0].get("batch"):
            replaced = {r["arm"] for r in attempts if r["status"] == "scored"}
            attempts = [r for r in attempts if r["status"] == "scored" or r["arm"] not in replaced]
        block = {r["arm"]: r for r in attempts}
        if len(attempts) != 2 or len(block) != 2 or any(r["status"] != "scored" for r in attempts):
            incomplete += len(attempts)
            continue
        control, treatment = block[control_arm], block[arm]
        live &= all(not r["stand_in"] for r in attempts)
        pinned &= all(bool(r.get("runtime_build")) for r in attempts)
        delta = int(treatment["success"]) - int(control["success"])
        variants[treatment["variant"]].append(delta)
        gains += delta > 0
        losses += delta < 0
        first, _ = arm_order(treatment, (arm, control_arm))
        later = control if first == arm else treatment
        ordered &= block[first]["started_at"] < later["started_at"]
    gain_label = "gain" if gains == 1 else "gains"
    loss_label = "loss" if losses == 1 else "losses"
    counts = f"{gains} {gain_label}, {losses} {loss_label}"
    if twin and (gains or losses):
        counts += " · warning: check the twins for a task leak"
    unit = "attempt" if incomplete == 1 else "attempts"
    skipped = f"\n{arm} vs {control_arm} · {incomplete} unmatched or invalid {unit}" if incomplete else ""
    if not variants:
        return f"no difference shown · {counts}{skipped}" if incomplete else "no difference shown"
    # Hoeffding's two-sided 95% bound for independent variant means in [-1, 1].
    # Repeating the same variant does not add an independent observation.
    effect = mean(mean(deltas) for deltas in variants.values())
    radius = math.sqrt(2 * math.log(40 * comparisons) / len(variants))
    low, high = max(-1, effect - radius), min(1, effect + radius)
    verdict = "no difference shown"
    eligible = live or (replay and all(r["stand_in"] for r in rows))
    if eligible and ordered and pinned and low > 0.15:
        verdict = f"{arm} improved"
    elif eligible and ordered and pinned and high < -0.15:
        verdict = f"{arm} declined"
    if not eligible:
        return f"{verdict} · stand-in pairs · {counts}{skipped}"
    order_note = "" if ordered else " · arm order differed from plan"
    return (f"{verdict} · {counts} · "
            f"paired change {effect:+.0%} (95% interval {low:+.0%} to {high:+.0%}){order_note}{skipped}")


def interrupted_placeholder(row, folder_name):
    """Older runners published this empty record before starting the agent."""
    return (isinstance(row, dict) and row.get("run_id") == folder_name and row.get("schema") == 1
            and row.get("status") == "error" and row.get("error") == "run interrupted before completion"
            and all(key in row and row[key] is None
                    for key in ("elapsed_seconds", "prompt", "reply", "score", "success")))


def read_rows(folder):
    if not folder.is_dir():
        raise ValueError(f"No run folder at {folder}")
    rows = []
    for path in sorted(folder.glob("*/result.json")):
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError(f"Expected a saved run file at {path}")
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if interrupted_placeholder(row, path.parent.name):
                continue
            for key in ("case", "experiment", "variant", "fixture", "build", "agent",
                        "model", "arm", "effort", "status"):
                if not isinstance(row[key], str) or not row[key]:
                    raise ValueError(f"missing {key}")
            if type(row["stand_in"]) is not bool or row["status"] not in ("error", "scored"):
                raise ValueError("invalid run status")
            if "sign_in" in row and row["sign_in"] not in ("api key", "own sign-in"):
                raise ValueError("invalid sign-in kind")
            if row["status"] == "scored" and type(row["success"]) is not bool:
                raise ValueError("missing scorer decision")
            if row["status"] == "error" and (row["success"] is not None or not row["error"]):
                raise ValueError("invalid run needs a reason")
            for key in ("elapsed_seconds", "started_at"):
                if key == "elapsed_seconds" and row["status"] == "error" and row[key] is None:
                    continue  # A killed batch never measured its final duration.
                if type(row[key]) not in (int, float) or not math.isfinite(row[key]) or row[key] < 0:
                    raise ValueError(f"invalid {key}")
            for key in ("input_tokens", "cached_input_tokens", "output_tokens"):
                n = row["usage"].get(key) if key == "cached_input_tokens" else row["usage"][key]
                if n is not None and (type(n) is not int or n < 0):
                    raise ValueError(f"invalid {key}")
            if not isinstance(row["budget"], dict) or type(row["run"]) is not int or type(row["seed"]) is not int:
                raise ValueError("invalid block")
            if row.get("runtime_build") is not None and not isinstance(row["runtime_build"], str):
                raise ValueError("invalid CLI fingerprint")
        except (AttributeError, TypeError, KeyError, ValueError, OverflowError) as exc:
            raise ValueError(f"{path}: cannot read saved run ({exc})") from exc
        rows.append(row)
    return rows


def median_text(values):
    if not values or None in values:
        return "unknown"
    return f"{median(values):.4g}"


def report(folder):
    rows = read_rows(Path(folder))
    if not rows:
        out("No saved runs in this folder.")
        return 1
    groups = defaultdict(list)
    for row in rows:
        group = (row["experiment"], row["stand_in"], row["agent"], row["model"], row["effort"],
                 row.get("sign_in", "sign-in unrecorded"), row["build"], row.get("runtime_build") or "unknown",
                 json.dumps(row["budget"], sort_keys=True))
        groups[group].append(row)
    for (experiment, simulated, agent, model, effort, sign_in, build, runtime, budget), block in sorted(groups.items()):
        kind = "stand-in" if simulated else "live"
        out(f"{experiment} · {kind} · {agent} / {model} · {effort} · {sign_in}"
            f" · build {build[:12]} · runtime {runtime[:12]}")
        cells = defaultdict(list)
        for row in block:
            cells[row["arm"]].append(row)
        arms = sorted({row["arm"] for row in block} - {"plain"})
        if experiment in ARMS and any(r.get("batch") for r in block):
            arms = [arm for arm in ARMS[experiment] if arm != "plain"]
        contrasts = [(arm, "plain") for arm in arms]
        if {"chat", "evidence"}.issubset(arms):
            contrasts.append(("evidence", "chat"))
        table = [["experiment", "arm", "runs", "successes", "invalid", "median seconds", "median tokens",
                  "in", "cached in", "out"]]
        for arm, attempts in sorted(cells.items()):
            scored = [r for r in attempts if r["status"] == "scored"]
            tokens = []
            for row in scored:
                usage = row["usage"]
                ins, outs = usage["input_tokens"], usage["output_tokens"]
                tokens.append(None if ins is None or outs is None else ins + outs)
            medians = [median_text([r["usage"].get(k) for r in scored]) for k in
                       ("input_tokens", "cached_input_tokens", "output_tokens")]
            table.append([one_line(experiment), one_line(arm), str(len(attempts)),
                          str(sum(r["success"] for r in scored)), str(len(attempts) - len(scored)),
                          median_text([r["elapsed_seconds"] for r in scored]), median_text(tokens), *medians])
        widths = [max(map(len, column)) for column in zip(*table)]
        for fields in table:
            out("  ".join(value.ljust(width) for value, width in zip(fields, widths)).rstrip())
        for arm, attempts in sorted(cells.items()):
            claims = Counter()
            for r in attempts:
                if r["status"] == "scored":
                    claims[CLAIMS.get((r.get("claim"), r["success"]), "missing claim")] += 1
            if claims:
                out(f"{experiment} / {arm} · " + ", ".join(f"{n} {key}" for key, n in sorted(claims.items())))
        reasons = Counter((r["case"], r["arm"], one_line(r["error"])) for r in block if r["status"] == "error")
        for (case, arm, reason), n in sorted(reasons.items()):
            out(f"{case} / {arm} · {n} invalid · {reason}")
        if not arms:
            out("no difference shown")
        for arm, control in contrasts:
            for twin, label in ((False, "variants"), (True, "twins")):
                subset = [r for r in block if r.get("twin", r["variant"] in ("stated", "clean")) == twin]
                replay = simulated and any(r.get("batch") for r in subset)
                verdict = _comparison(subset, arm, control, len(contrasts), replay=replay, twin=twin)
                prefix = "stand-in replay · " if replay else ""
                out(f"{prefix}{label} · {arm} vs {control} · {verdict}")
        if simulated and any(r.get("batch") for r in block):
            out("Live verdict · no difference shown · stand-ins only")
    return 0
