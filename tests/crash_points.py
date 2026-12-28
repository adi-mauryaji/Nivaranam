"""The twenty places M2 kills the worker, and why each one is interesting.

The blueprint: "Run 20 tickets. On each one, kill the worker with `kill -9` at
a different point, with at least 8 of the kills between steps 4 and 6."

Steps 4 to 6 are the money: 4 inserts the refund as `reserved` and raises the
counters, 5 calls the gateway, 6 records what came back. Thirteen of the
twenty points below sit in that window, because that is where a crash can
cost a customer money or pay them twice, and the other seven are there so a
pass cannot come from killing the worker only where nothing was at stake.

**A point is a source line, named by its text rather than its number.** A
line number in a test is a number that drifts; the text is what the point
*means*. `resolve()` requires exactly one line to match, so a point that was
edited away fails the harness loudly instead of moving the kill somewhere
nobody chose. The match is on the whole line, trailing whitespace ignored.

`within` narrows that match to one function. The money path has an inverse
now -- `release` gives back what `_reserve` took, taking the same locks in
the same order -- so the two hold lines of SQL that read identically, and
"before the customer row is locked" became two places rather than one. The
answer is to say which function the point is in, not to re-wrap a string
until it is unique again: a point held together by where a line break falls
is a point that breaks on the next tidy-up, in a harness whose whole purpose
is to fail loudly for a reason somebody can read.

The kill happens *before* the named line runs. "about to insert the refund
row" therefore means the transaction is open, the locks are held, and the row
is not there yet.
"""

import ast
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True, slots=True)
class CrashPoint:
    """One statement the worker is killed on the way into."""

    name: str
    #: Repo-relative, as the running process sees it.
    module: str
    #: The exact source line, trailing whitespace ignored. Must be unique --
    #: within `within`, when that is given, and in the whole module otherwise.
    line_text: str
    #: Which of the blueprint's refund-stage steps this sits in. 0 is before
    #: the refund stage runs at all; 7 is the reply, after the money.
    step: int
    #: What is half-done at this instant. This is the sentence the point
    #: exists for -- if it is not interesting, the point is not either.
    at_risk: str

    #: The function the line sits in. Given when the same statement appears in
    #: more than one function of the module.
    within: str | None = None

    def line_number(self) -> int:
        text = (ROOT / self.module).read_text(encoding="utf-8")
        source = text.splitlines()
        first, last = self._span(text, len(source))
        hits = [
            i
            for i, line in enumerate(source, 1)
            if first <= i <= last and line.rstrip() == self.line_text
        ]
        if len(hits) != 1:
            where = f"{self.module}:{self.within}" if self.within else self.module
            raise AssertionError(
                f"crash point {self.name!r} matched {len(hits)} lines in {where} "
                f"(expected exactly 1). The line it names is\n    {self.line_text!r}\n"
                f"Either the code moved and the point needs rewriting, or the point is "
                f"no longer unique. It is not safe to guess which line was meant."
            )
        return hits[0]

    def _span(self, text: str, total: int) -> tuple[int, int]:
        """The lines `line_text` may be found on: one function's, or all of them."""
        if self.within is None:
            return 1, total
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if node.name == self.within:
                assert node.end_lineno is not None
                return node.lineno, node.end_lineno
        raise AssertionError(
            f"crash point {self.name!r} names function {self.within!r}, which "
            f"{self.module} does not define. The point needs rewriting."
        )


STAGES = "nivaranam/pipeline/stages.py"
RESERVE = "nivaranam/store/refunds.py"
GATEWAY = "nivaranam/adapters/ledger_simulator.py"
INBOX = "nivaranam/adapters/inbox_log.py"


POINTS: tuple[CrashPoint, ...] = (
    # --- before the refund stage ------------------------------------------
    CrashPoint(
        name="gather, before the case file is written",
        module=STAGES,
        line_text="    artifacts.save_case_file(",
        step=0,
        at_risk="the store has been read and nothing records what it said",
    ),
    CrashPoint(
        name="assess, before the assessment is written",
        module=STAGES,
        line_text="    artifacts.save_assessment(",
        step=0,
        at_risk="the claim has been read and nothing records the reading",
    ),
    CrashPoint(
        name="decide, before the decision is written",
        module=STAGES,
        line_text="        outcome=decision.outcome.value,",
        step=0,
        at_risk="the policy has answered and nothing records the answer",
    ),
    # --- the refund stage, before the money -------------------------------
    CrashPoint(
        name="refund, before the policy is re-run on fresh records",
        module=STAGES,
        line_text="            fresh = _rerun(conn, deps, ticket, waived=waived)",
        step=3,
        at_risk=(
            "a decision exists, its key is not reserved, and the records have not been "
            "looked at again. The indentation in this line is load-bearing: the "
            "re-check moved inside `if already_reserved is None:` (ADR-031) and this "
            "point stopped matching, which is how the move was noticed"
        ),
    ),
    CrashPoint(
        name="refund, before the order is fetched again",
        module=STAGES,
        line_text="        order, _ = _fetch(deps, ticket)",
        step=1,
        at_risk=(
            "the re-check has passed or been skipped, and the payment the money goes "
            "back to has not been chosen"
        ),
    ),
    # --- step 4: the money is counted -------------------------------------
    CrashPoint(
        name="refund, on the way into reserve_refund",
        module=STAGES,
        line_text="    reservation = reserve_refund(",
        step=4,
        at_risk="everything is decided and no row has been written",
    ),
    CrashPoint(
        name="reserve, before the customer row is locked",
        module=RESERVE,
        within="_reserve",
        line_text='                "select customer_ref from customer "',
        step=4,
        at_risk="the transaction is open and holds nothing",
    ),
    CrashPoint(
        name="reserve, before the order ledger is locked",
        module=RESERVE,
        within="_reserve",
        line_text='                "select captured_paise, refunded_paise, external_refunded_paise "',
        step=4,
        at_risk="the customer is locked and the money has not been looked at",
    ),
    CrashPoint(
        name="reserve, before the day's budget row is taken",
        module=RESERVE,
        within="_reserve",
        line_text='                "insert into daily_budget (tenant_id, day, currency) values (%s, %s, %s) "',
        step=4,
        at_risk="two of the three locks are held",
    ),
    CrashPoint(
        name="reserve, before the refund row is inserted",
        module=RESERVE,
        within="_reserve",
        line_text='                "insert into refund (tenant_id, order_ref, decision_id, amount_paise, "',
        step=4,
        at_risk="headroom has been checked and no refund exists",
    ),
    CrashPoint(
        name="reserve, after the refund row and before its lines",
        module=RESERVE,
        within="_reserve",
        line_text="            for line in lines:",
        step=4,
        at_risk="a refund with no lines, inside an uncommitted transaction",
    ),
    CrashPoint(
        name="reserve, before the ledger counter goes up",
        module=RESERVE,
        within="_reserve",
        line_text='                "update order_ledger set refunded_paise = refunded_paise + %s, "',
        step=4,
        at_risk="the refund is written and the money is not yet counted",
    ),
    CrashPoint(
        name="reserve, after everything, on the way out",
        module=RESERVE,
        within="_reserve",
        line_text="    return Result(reservation=Reservation.RESERVED, refund_id=refund_id)",
        step=4,
        at_risk="the whole reservation is written and nothing is committed",
    ),
    # --- step 5: the gateway ----------------------------------------------
    CrashPoint(
        name="refund, before the gateway is called",
        module=STAGES,
        line_text="        result = deps.gateway.send(",
        step=5,
        at_risk="the money is counted and nothing has been sent",
    ),
    CrashPoint(
        name="gateway, before it records the refund",
        module=GATEWAY,
        line_text='                    "insert into gateway.refunds (gateway_ref, tenant_id, order_ref, "',
        step=5,
        at_risk="the request has arrived and the gateway has no record of it",
    ),
    CrashPoint(
        name="gateway, paid and about to answer",
        module=GATEWAY,
        line_text="        return RefundResult(status=status, gateway_ref=gateway_ref, detail=detail)",
        step=5,
        at_risk=(
            "the worst instant available: the gateway has committed a refund and the "
            "caller will never hear about it. A restarted worker that did not ask the "
            "gateway first would pay the customer a second time"
        ),
    ),
    # --- step 6: recording what came back ----------------------------------
    CrashPoint(
        name="refund, before the gateway's answer is written down",
        module=STAGES,
        line_text='            "update refund set state = %s, gateway_ref = %s, settled_at = now() "',
        step=6,
        at_risk="paid, and the refund row still says `reserved`",
    ),
    CrashPoint(
        name="refund, answer recorded, stage not yet committed",
        module=STAGES,
        line_text="    if result.status is RefundStatus.REJECTED:",
        within="run_refund",
        step=6,
        at_risk="every write of the stage is done and the transaction is still open",
    ),
    # --- step 7 and the reply ----------------------------------------------
    CrashPoint(
        name="reply, before the message is sent",
        module=STAGES,
        line_text="        result = deps.channel.send(",
        step=7,
        at_risk="the reply row says a message may have gone out and none has",
    ),
    CrashPoint(
        name="channel, message written and not yet named",
        module=INBOX,
        line_text="            os.link(part, path)",
        step=7,
        at_risk=(
            "the message is complete under a name nothing looks for, and the dedupe key "
            "is still free. This point used to sit two statements earlier, where the "
            "file was created before it was written: a kill there left a zero-byte file "
            "under the dedupe key, and the retry read it as a message already sent, so "
            "the customer was never written to and the ticket said `done`. That is the "
            "defect M2 found, and this is where the fix moved the gap to (ADR-029)"
        ),
    ),
)


#: The blueprint asks for at least 8 of the kills between steps 4 and 6.
IN_THE_MONEY_WINDOW = tuple(p for p in POINTS if 4 <= p.step <= 6)
