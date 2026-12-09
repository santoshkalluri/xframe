"""Run with python -m playground.simulate_verdict from the repository root."""
import random

from playground.report import direction, sign_p


def simulate(n, control, treatment, rng, trials):
    # Independent arms within each pair. Either kind of agreement is a tie.
    gain = treatment * (1 - control)
    loss = control * (1 - treatment)
    decisions = {(g, l): direction(g, l, (g - l) / n, sign_p(g, l), 1)
                 for g in range(n + 1) for l in range(n + 1 - g)}
    count = 0
    for _ in range(trials):
        pairs = rng.choices((1, -1, 0), cum_weights=(gain, gain + loss, 1), k=n)
        decision = decisions[pairs.count(1), pairs.count(-1)]
        if control == treatment:
            count += decision is not None
        else:
            count += decision == "improved"
    return count / trials


if __name__ == "__main__":
    rng = random.Random(20261208)
    print("100,000 batches per cell · seed 20261208 · independent arms · one comparison")
    print("variants | null .1 | null .5 | null .9 | .1 to .4 | .5 to .8 | .1 to .7")
    for n in (12, 24, 48):
        rates = [simulate(n, c, t, rng, 100_000)
                 for c, t in ((.1, .1), (.5, .5), (.9, .9), (.1, .4), (.5, .8), (.1, .7))]
        print(f"{n:8} | " + " | ".join(f"{r:.2%}" for r in rates), flush=True)
        assert max(rates[:3]) <= .05
