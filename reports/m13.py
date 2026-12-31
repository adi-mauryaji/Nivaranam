"""M13: how many seconds a reviewer actually spends on one ticket.

The blueprint carries 120 s as an **ESTIMATE**, and weakness 11.3 is built on
it: at 10,000 tickets a day with 20% reaching a person, 120 s each is 67 hours
of review a day, about ten people. Every one of those numbers is a guess
multiplied by a guess until this one is measured.

**What is measured here is the gap between consecutive answers.** `approval`
records only `created_at` -- when the answer was given -- and the desk serves
the whole queue on one page, so a reviewer reads a case, presses a button, and
the next answer's timestamp is the end of the next case. That gap is read plus
judge plus click, which is the thing M13 asks for.

Two things it cannot measure, both stated in the output rather than hidden:

- **the first answer of a sitting**, whose gap includes loading the page and
  getting oriented, so it is excluded;
- **a reviewer who walked away.** A gap longer than `--break-seconds`
  (default 300) is counted as a break rather than as a very slow case. The
  untrimmed median is printed next to the trimmed one, because trimming
  always biases a median downwards and a reader deserves both.

    nivaranam serve                     # then open /desk and clear the queue
    uv run python reports/m13.py queue  # what is waiting, before
    uv run python reports/m13.py measure
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import DictRow, dict_row

ROOT = Path(__file__).resolve().parent.parent
#: The blueprint's estimate, which this report exists to replace.
ESTIMATE_SECONDS = 120
#: What the staffing math is told to assume, and it is a standard rather than
#: a reading: the answer on this desk sends money out, and a wrong approval is
#: the seller's loss, so a reviewer is budgeted enough time to actually read
#: the case. 40 s is what that read is worth today. It may come down -- 15 s is
#: the figure named for later -- but it comes down on evidence that a faster
#: read still refuses what it should, not on how fast one sitting happened to
#: go. This is never reported as a measurement; both numbers print, labelled.
PLAN_SECONDS = 40
#: Longer than this between two answers and the reviewer was not reviewing.
BREAK_SECONDS = 300


@dataclass(frozen=True)
class Answer:
    at: datetime
    reviewer: str
    approved: bool
    decision_id: int
    ticket_id: int
    proposed_paise: int


def connect() -> psycopg.Connection[DictRow]:
    url = os.environ.get("NIVARANAM_DATABASE_URL")
    if not url:
        raise SystemExit("set NIVARANAM_DATABASE_URL (the store whose desk was cleared)")
    return psycopg.Connection[DictRow].connect(url, autocommit=True, row_factory=dict_row)


def tenant() -> str:
    return os.environ.get("NIVARANAM_TENANT", "t-dev")


def cmd_queue() -> int:
    """What is waiting for a person, before anybody starts.

    A **parked `approve` stage**, not merely an `outcome = human` decision,
    because the two are not the same count. A ticket that names no order
    reaches a person too (ADR-014), but there is nothing to approve -- no
    amount and no payment -- so its `approve` stage is skipped and the reply
    asks for the order number instead. Counting those made this harness
    report 12 where the desk showed 11.
    """
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            select d.id as decision_id, d.ticket_id, d.proposed_amount_paise as paise,
                   coalesce(t.order_ref, '(no order)') as order_ref, t.body
              from decision d
              join ticket t on t.tenant_id = d.tenant_id and t.id = d.ticket_id
              join ticket_stage s on s.tenant_id = d.tenant_id and s.ticket_id = d.ticket_id
                   and s.stage = 'approve' and s.status = 'pending'
              left join approval a on a.tenant_id = d.tenant_id and a.decision_id = d.id
             where d.tenant_id = %s and d.outcome = 'human' and a.id is null
             order by d.id
            """,
            (tenant(),),
        )
        rows = cur.fetchall()

    if not rows:
        print("nothing is waiting for a person in this store.")
        return 2
    print(f"{len(rows)} case(s) waiting on /desk:\n")
    for row in rows:
        said = " ".join(str(row["body"]).split())[:48]
        print(
            f"  #{row['decision_id']:<4} Rs {row['paise'] / 100:>9,.2f}  "
            f"{row['order_ref']:<10} {said}"
        )
    print("\nOpen /desk, put your name in the reviewer box, and answer them in one sitting.")
    print("Then: uv run python reports/m13.py measure")
    return 0


def _answers(conn: psycopg.Connection[DictRow]) -> list[Answer]:
    with conn.cursor() as cur:
        cur.execute(
            """
            select a.created_at, a.reviewer, a.approved, a.decision_id,
                   d.ticket_id, d.proposed_amount_paise as paise
              from approval a
              join decision d on d.tenant_id = a.tenant_id and d.id = a.decision_id
             where a.tenant_id = %s
             order by a.created_at
            """,
            (tenant(),),
        )
        return [
            Answer(
                at=row["created_at"],
                reviewer=str(row["reviewer"]),
                approved=bool(row["approved"]),
                decision_id=int(row["decision_id"]),
                ticket_id=int(row["ticket_id"]),
                proposed_paise=int(row["paise"]),
            )
            for row in cur.fetchall()
        ]


def cmd_measure(break_seconds: int) -> int:
    with connect() as conn:
        answers = _answers(conn)

    if len(answers) < 3:
        print(f"{len(answers)} answer(s): too few to say anything. Clear more of the queue.")
        return 2

    gaps: list[tuple[Answer, float]] = [
        (answers[i], (answers[i].at - answers[i - 1].at).total_seconds())
        for i in range(1, len(answers))
    ]
    worked = [(answer, gap) for answer, gap in gaps if gap <= break_seconds]
    breaks = [(answer, gap) for answer, gap in gaps if gap > break_seconds]
    seconds = sorted(gap for _, gap in worked)

    if not seconds:
        print(f"every gap was longer than {break_seconds}s: no sitting to measure.")
        return 2

    summary: dict[str, Any] = {
        "answers": len(answers),
        "reviewers": sorted({answer.reviewer for answer in answers}),
        "approved": sum(1 for answer in answers if answer.approved),
        "refused": sum(1 for answer in answers if not answer.approved),
        "break_seconds": break_seconds,
        "gaps_measured": len(worked),
        "gaps_excluded_as_breaks": len(breaks),
        "first_answer_excluded": 1,
        "median_seconds": round(statistics.median(seconds), 1),
        "median_seconds_untrimmed": round(statistics.median([g for _, g in gaps]), 1),
        "mean_seconds": round(statistics.fmean(seconds), 1),
        "fastest_seconds": round(seconds[0], 1),
        "slowest_seconds": round(seconds[-1], 1),
        "estimate_seconds": ESTIMATE_SECONDS,
        "plan_seconds": PLAN_SECONDS,
        # The number weakness 11.3 is built on, recomputed from the measurement
        # instead of from the estimate. The 20% share is the blueprint's; M6
        # from the frozen hundred is in `reports/phase1.md`.
        "review_hours_per_day_at_10k_tickets_20pct": round(
            10_000 * 0.20 * statistics.median(seconds) / 3600, 1
        ),
        "review_hours_per_day_at_plan_seconds": round(
            10_000 * 0.20 * PLAN_SECONDS / 3600, 1
        ),
    }
    if len(seconds) >= 8:
        summary["p95_seconds"] = round(
            statistics.quantiles(seconds, n=20, method="inclusive")[18], 1
        )

    (ROOT / "reports" / "m13.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"answers              {summary['answers']} "
          f"({summary['approved']} approved, {summary['refused']} refused)")
    print(f"reviewer(s)          {', '.join(summary['reviewers'])}")
    print(f"gaps measured        {summary['gaps_measured']} "
          f"(first answer excluded; {summary['gaps_excluded_as_breaks']} over {break_seconds}s "
          f"counted as breaks)")
    print(f"median               {summary['median_seconds']}s "
          f"(untrimmed {summary['median_seconds_untrimmed']}s)")
    print(f"mean                 {summary['mean_seconds']}s")
    if "p95_seconds" in summary:
        print(f"p95                  {summary['p95_seconds']}s")
    print(f"fastest / slowest    {summary['fastest_seconds']}s / {summary['slowest_seconds']}s")
    print(f"blueprint's estimate {ESTIMATE_SECONDS}s")
    print(f"staffing plans on    {PLAN_SECONDS}s a ticket (assumption, not a measurement)")
    print(
        "10,000 tickets a day, 20% to a person: "
        f"{summary['review_hours_per_day_at_10k_tickets_20pct']} review hours a day at the "
        f"measured median, {summary['review_hours_per_day_at_plan_seconds']} at the plan's "
        f"{PLAN_SECONDS}s"
    )
    if breaks:
        print("\nbreaks (not counted as review time):")
        for answer, gap in breaks:
            print(f"  before decision #{answer.decision_id}: {gap / 60:.1f} min")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("queue", "measure"))
    parser.add_argument(
        "--break-seconds",
        type=int,
        default=BREAK_SECONDS,
        help="a longer gap between answers is a break, not a slow case",
    )
    args = parser.parse_args()
    if args.command == "queue":
        return cmd_queue()
    return cmd_measure(args.break_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
