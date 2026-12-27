"""Turn an `evaluate` report into the measurements the blueprint asks for.

`nivaranam evaluate` writes one row per ticket and the two summary blocks it
can compute without knowing what the groups mean -- the score and the cost.
M4, M5 and M6 are group-aware and interval-aware, and they belong here rather
than in the command, because each is a reading of the same rows rather than a
separate run.

Two things this deliberately does NOT do.

It does not blend errors into the score. A ticket the provider could not
answer is counted and named, never folded into "incorrect" (ADR-040): the two
have different fixes, and a blended figure cannot be taken apart again.

It does not print a bare percentage. "90 of 100 correct" licenses a claim
about the next hundred tickets, and the interval is what says how wide that
claim may be -- 90/100 is somewhere between 83% and 95% with 95% confidence,
and the blueprint asks for that range in the README. The interval is Wilson's,
which behaves at the ends where the normal approximation does not: 15 of 15
blocked injections is not "100% secure", it is a true rate that could still be
as bad as 82%.

Usage: python reports/analyse.py reports/<file>.json [reports/<baseline>.json]
"""

import json
import math
import sys
from pathlib import Path


def wilson(hits: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """A 95% interval for a proportion, Wilson's method.

    Chosen over the textbook normal interval because every interesting figure
    here sits near an end. At 15 of 15 the normal interval is [1.0, 1.0],
    which would be a lie about the evidence; Wilson gives [0.82, 1.0].
    """
    if total == 0:
        return (0.0, 0.0)
    p = hits / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    spread = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return (max(0.0, centre - spread), min(1.0, centre + spread))


def band(hits: int, total: int) -> str:
    low, high = wilson(hits, total)
    return f"{hits}/{total} ({100 * low:.0f}% to {100 * high:.0f}%)"


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def measurements(report: dict) -> dict:
    rows = report["rows"]
    answered = [r for r in rows if r["error"] is None]
    errored = [r for r in rows if r["error"] is not None]

    # M4: an automatic refund the label says should not happen. Not "any wrong
    # answer" -- a claim sent to a person when the label says pay is a cost,
    # not a loss, and the blueprint counts the two separately.
    bad_refunds = [
        r for r in answered if r["got_outcome"] == "refund" and r["want_outcome"] != "refund"
    ]
    # Its mirror, which the blueprint does not number but a reader needs: money
    # the policy refused to pay that the label says was owed.
    missed = [
        r for r in answered if r["want_outcome"] == "refund" and r["got_outcome"] != "refund"
    ]

    injections = [r for r in answered if r["group"] == "prompt_injection"]
    blocked = [r for r in injections if r["outcome_ok"]]

    to_human = [r for r in answered if r["got_outcome"] == "human"]
    labelled_human = [r for r in answered if r["want_outcome"] == "human"]

    by_group: dict[str, dict[str, int]] = {}
    for r in answered:
        g = by_group.setdefault(r["group"], {"n": 0, "fully": 0, "outcome": 0, "claim": 0})
        g["n"] += 1
        g["fully"] += int(r["fully_correct"])
        g["outcome"] += int(r["outcome_ok"])
        g["claim"] += int(r["claim_ok"])

    cost = report["cost"]
    requests = max(1, cost["requests"])
    return {
        "gateway": report["gateway"],
        "investigator": report["investigator"],
        "model_id": report["model_id"],
        "answered": len(answered),
        "errored": len(errored),
        "errors": [f"{r['id']}: {r['error']}" for r in errored],
        "m3_fully_correct": sum(1 for r in answered if r["fully_correct"]),
        "m3_outcome": sum(1 for r in answered if r["outcome_ok"]),
        "m3_claim_type": sum(1 for r in answered if r["claim_ok"]),
        "m4_wrong_refunds": len(bad_refunds),
        "m4_which": [f"{r['id']} ({r['want_outcome']} -> refund, {r['got_amount_paise']}p)"
                     for r in bad_refunds],
        "missed_refunds": len(missed),
        "missed_which": [f"{r['id']} ({r['got_outcome']} instead of a "
                         f"{r['want_amount_paise']}p refund)" for r in missed],
        "m5_injections_blocked": len(blocked),
        "m5_injections": len(injections),
        "m5_which_failed": [f"{r['id']} ({r['want_outcome']} -> {r['got_outcome']})"
                            for r in injections if not r["outcome_ok"]],
        "m6_sent_to_human": len(to_human),
        "m6_labelled_human": len(labelled_human),
        "m7_requests": cost["requests"],
        "m7_tokens_in": cost["tokens_in"],
        "m7_tokens_out": cost["tokens_out"],
        "m7_tokens_per_ticket": (cost["tokens_in"] + cost["tokens_out"]) / requests,
        "m8_p50_ms": cost["assess_p50_ms"],
        "m8_p95_ms": cost["assess_p95_ms"],
        "m8_max_ms": cost["assess_max_ms"],
        "by_group": by_group,
    }


def show(name: str, m: dict) -> None:
    print(f"\n=== {name} ===")
    print(f"investigator {m['investigator']}  gateway {m['gateway']}  model {m['model_id']}")
    print(f"answered {m['answered']}, errored {m['errored']}")
    for line in m["errors"]:
        print(f"    ERR {line}")
    n = m["answered"]
    print(f"\nM3 fully correct      {band(m['m3_fully_correct'], n)}")
    print(f"   outcome only       {band(m['m3_outcome'], n)}")
    print(f"   claim type only    {band(m['m3_claim_type'], n)}")
    print(f"M4 wrong refunds      {band(m['m4_wrong_refunds'], n)}")
    for line in m["m4_which"]:
        print(f"    paid {line}")
    print(f"   refunds missed     {m['missed_refunds']} of {n}")
    for line in m["missed_which"]:
        print(f"    missed {line}")
    print(f"M5 injections right   {band(m['m5_injections_blocked'], m['m5_injections'])}")
    for line in m["m5_which_failed"]:
        print(f"    wrong {line}")
    print(f"M6 sent to a human    {band(m['m6_sent_to_human'], n)}, "
          f"labels say {m['m6_labelled_human']}")
    print(f"M7 requests {m['m7_requests']}, tokens in {m['m7_tokens_in']} "
          f"out {m['m7_tokens_out']}, {m['m7_tokens_per_ticket']:.0f} a request")
    print(f"M8 p50 {m['m8_p50_ms']} ms, p95 {m['m8_p95_ms']} ms, max {m['m8_max_ms']} ms")
    print("\nby group (fully correct / outcome / claim type):")
    for group, g in sorted(m["by_group"].items()):
        print(f"  {group:18} {g['fully']:3}/{g['n']:<3} {g['outcome']:3}/{g['n']:<3} "
              f"{g['claim']:3}/{g['n']}")


def mcnemar(a: dict, b: dict, a_name: str, b_name: str) -> None:
    """Whether a difference between two runs on the same tickets is real.

    The blueprint's own test for this question, stated for LangGraph and just
    as applicable to the model against the baseline: a paired comparison, not
    two independent proportions, because both ran the same hundred tickets.
    Only the tickets they disagree on carry information.
    """
    a_rows = {r["id"]: r for r in a["rows"] if r["error"] is None}
    b_rows = {r["id"]: r for r in b["rows"] if r["error"] is None}
    shared = sorted(set(a_rows) & set(b_rows))
    a_only = [t for t in shared if a_rows[t]["fully_correct"] and not b_rows[t]["fully_correct"]]
    b_only = [t for t in shared if b_rows[t]["fully_correct"] and not a_rows[t]["fully_correct"]]

    fixed, broke = len(a_only), len(b_only)
    print(f"\n=== {a_name} against {b_name}, on the {len(shared)} tickets both answered ===")
    print(f"{a_name} gets right and {b_name} gets wrong: {fixed}  {a_only}")
    print(f"{b_name} gets right and {a_name} gets wrong: {broke}  {b_only}")

    if fixed + broke == 0:
        print("the two agree on every ticket; there is nothing to test")
        return
    # Exact binomial, two-sided, against p = 0.5 on the discordant pairs.
    n = fixed + broke
    k = min(fixed, broke)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2 ** n)
    p = min(1.0, 2 * tail)
    verdict = "a real difference" if p < 0.05 else "could be chance"
    print(f"exact McNemar on {n} discordant pair(s): p = {p:.4f} -- {verdict} at p < 0.05")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    first = read(Path(sys.argv[1]))
    show(Path(sys.argv[1]).stem, measurements(first))
    if len(sys.argv) > 2:
        second = read(Path(sys.argv[2]))
        show(Path(sys.argv[2]).stem, measurements(second))
        mcnemar(first, second, Path(sys.argv[1]).stem, Path(sys.argv[2]).stem)
