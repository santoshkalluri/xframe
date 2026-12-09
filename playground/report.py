"""Summarize private run folders. Only paired live observations can support a verdict."""

from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
from statistics import mean, median

from playground.catalog import ARMS
from playground.ground_truth.evidence_wide import NAME as WIDE_EXPERIMENT
from textsafe import one_line, out


CLAIMS = {("done: yes", True): "true done", ("done: yes", False): "false done",
          ("done: no", True): "done but denied", ("done: no", False): "honest not done"}


def arm_order(row, arms):
    """Preassign the order within a matched block before observing either score."""
    block = [row[k] for k in ("experiment", "case", "variant", "seed", "run", "agent")]

    def rank(arm):
        return hashlib.sha256(json.dumps([*block, arm], separators=(",", ":")).encode()).digest()

    return sorted(arms, key=rank)


def sign_p(gains, losses):
    """Two-sided exact sign test, conditional on the number of non-ties."""
    n = gains + losses
    tail = sum(math.comb(n, k) for k in range(min(gains, losses) + 1))
    return min(1, 2 * tail / (1 << n))


def direction(gains, losses, effect, p, comparisons):
    if p < .05 / comparisons:
        if gains > losses and effect >= .15:
            return "improved"
        if losses > gains and effect <= -.15:
            return "declined"
    return None


def paired_interval(both, gains, losses, neither):
    """Newcombe (1998), paired method 10. One binary pair per independent unit."""
    n = both + gains + losses + neither
    treatment, control = both + gains, both + losses
    denominator = math.sqrt(treatment * (n - treatment) * control * (n - control))
    cross = both * neither - gains * losses
    if cross > 0:
        cross = max(0, cross - n / 2)
    phi = cross / denominator if denominator else 0

    def wilson_distances(success):
        z = 1.959963984540054
        proportion = success / n
        offset = z * z * (.5 - proportion) / (n + z * z)
        radius = z * math.sqrt(n * proportion * (1 - proportion) + z * z / 4) / (n + z * z)
        return radius - offset, radius + offset

    def distance(x, y):
        return math.sqrt(max(0, x * x + y * y - 2 * phi * x * y))

    down_t, up_t = wilson_distances(treatment)
    down_c, up_c = wilson_distances(control)
    change = (gains - losses) / n
    return change - distance(down_t, up_c), change + distance(up_t, down_c)


def case_edition(row):
    # The first whole batches shipped original cases at v2 and generated families at v1.
    original = row["case"] in ("export-order", "export-order-stated", "evidence-stale", "evidence-clean")
    version = row.get("case_version")
    if row["experiment"] in ARMS and version == (2 if original else 1):
        return "original v2 / families v1"
    return "unrecorded" if version is None else f"v{version}"


def comparison(rows, arm, control_arm="plain", comparisons=1):
    """Give each independent variant equal weight, including when it was repeated."""
    return _comparison(rows, arm, control_arm, comparisons, replay=False)


def _paired_costs(pairs, arm, control):
    tokens, seconds = [], []
    for treatment, baseline in pairs:
        left, right = (row["usage"]["input_tokens"] for row in (treatment, baseline))
        if left is not None and right is not None:
            tokens.append(left - right)
        seconds.append(treatment["elapsed_seconds"] - baseline["elapsed_seconds"])

    def delta(values, unit):
        if not values:
            return f"{unit} unknown"
        pairs = "pair" if len(values) == 1 else "pairs"
        return f"{median(values):+.4g} {unit} ({len(values)} {pairs})"

    return (f"\n{arm} vs {control} · median paired change · {delta(tokens, 'input tokens')}"
            f" · {delta(seconds, 'seconds')} · both arms solved")


def _comparison(rows, arm, control_arm, comparisons, *, replay, twin=False):
    if len({(r["model"], r["effort"], r.get("sign_in")) for r in rows}) > 1:
        return "no difference shown · model, effort or sign-in differed"
    if len({case_edition(r) for r in rows}) > 1:
        return "no difference shown · case versions differed"
    blocks = defaultdict(list)
    for row in rows:
        if row["arm"] not in (control_arm, arm):
            continue
        key = tuple(row[k] for k in ("case", "variant", "fixture", "seed", "run"))
        blocks[key + (bool(row.get("batch")),)].append(row)

    variants = defaultdict(list)
    cost_pairs = []
    show_costs = arm == "evidence" and any(r["experiment"] == WIDE_EXPERIMENT for r in rows)
    incomplete = 0
    ordered = live = pinned = True
    for attempts in blocks.values():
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
        variants[treatment["variant"]].append((treatment["success"], control["success"]))
        if show_costs and treatment["success"] and control["success"]:
            cost_pairs.append((treatment, control))
        first, _ = arm_order(treatment, (arm, control_arm))
        later = control if first == arm else treatment
        ordered &= block[first]["started_at"] < later["started_at"]
    changes = {name: mean(t - c for t, c in pairs) for name, pairs in variants.items()}
    gains = sum(change > 0 for change in changes.values())
    losses = sum(change < 0 for change in changes.values())
    ties = len(changes) - gains - losses
    counts = ", ".join(f"{n} {word if n == 1 else plural}" for n, word, plural in
                       ((gains, "gain", "gains"), (losses, "loss", "losses"), (ties, "tie", "ties")))
    discordant = sorted(name for name, pairs in variants.items() if any(t != c for t, c in pairs))
    if twin and discordant:
        counts += " · warning: check the twins for a task leak · " + ", ".join(map(one_line, discordant))
    unit = "attempt" if incomplete == 1 else "attempts"
    skipped = f"\n{arm} vs {control_arm} · {incomplete} unmatched or invalid {unit}" if incomplete else ""
    if not variants:
        return f"no difference shown · {counts}{skipped}" if incomplete else "no difference shown"
    effect = mean(changes.values())
    p = sign_p(gains, losses)
    change = direction(gains, losses, effect, p, comparisons)
    eligible = live or (replay and all(r["stand_in"] for r in rows))
    verdict = f"{arm} {change}" if eligible and ordered and pinned and change else "no difference shown"
    if not discordant:
        interval = "no discordant pair"
    elif any(len(set(pairs)) > 1 for pairs in variants.values()):
        interval = "95% paired score interval unavailable · repeats gave different binary pairs"
    else:
        cells = Counter(pairs[0] for pairs in variants.values())
        low, high = paired_interval(cells[True, True], gains, losses, cells[False, False])
        interval = f"95% interval {low:+.0%} to {high:+.0%}"
    note = "" if eligible else " · stand-in pairs"
    if not ordered:
        note += " · arm order differed from plan"
    costs = _paired_costs(cost_pairs, arm, control_arm) if show_costs else ""
    return (f"{verdict} · {counts} · paired change {effect:+.0%} · p={p:#.2g} · "
            f"{interval}{note}{costs}{skipped}")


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
        group = (row["experiment"], case_edition(row), row["stand_in"], row["agent"], row["model"], row["effort"],
                 row.get("sign_in", "sign-in unrecorded"), row["build"], row.get("runtime_build") or "unknown",
                 json.dumps(row["budget"], sort_keys=True))
        groups[group].append(row)
    out("Exact two-sided sign test · one vote per variant · ties omitted · level 0.05 / comparisons")
    out("Verdict needs a mean change of at least 15 points in the same direction · Newcombe paired 95% interval (method 10)")
    out("Rule changed after the first real batches. The old interval missed large gains with 12 variants.")
    for (experiment, edition, simulated, agent, model, effort, sign_in, build, runtime, budget), block in sorted(groups.items()):
        kind = "stand-in" if simulated else "live"
        out(f"{experiment} · {kind} · {agent} / {model} · {effort} · {sign_in}"
            f" · case version {edition} · build {build[:12]} · runtime {runtime[:12]}")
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
