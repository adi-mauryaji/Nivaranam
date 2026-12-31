"""What each stage leaves behind, so a decision can be explained later.

Every row here exists to answer "why did this happen?" months after the
store's own data has moved on. That is why `case_file.records` is the records
*as they were seen*, not a pointer to the store: re-reading the store later
answers a different question.

These are plain writes with no money in them. The one function that moves
money is `store.refunds.reserve_refund`, which is deliberately in its own
module with its own locks.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from nivaranam.store.db import DbConnection


@dataclass(frozen=True, slots=True)
class DecisionRow:
    id: int
    tenant_id: str
    ticket_id: int
    outcome: str
    amount_paise: int
    proposed_amount_paise: int
    currency: str
    money_mode: str
    policy_version: str
    reason: str
    findings: list[dict[str, Any]]
    line_item_ids: tuple[str, ...]
    payment_ref: str | None
    #: The records could not establish this claim. The refund written against
    #: this decision copies it, and S2's daily allowance is counted from those
    #: refund rows -- so this is the field that decides whether the money comes
    #: out of the allowance as well as out of the order.
    unprovable: bool
    created_at: datetime


@dataclass(frozen=True, slots=True)
class AssessmentRow:
    claim_type: str
    line_item_ids: tuple[str, ...]
    contradiction: bool
    needs_human: bool
    summary: str
    model_id: str
    prompt_version: str


def save_case_file(
    conn: DbConnection, tenant_id: str, ticket_id: int, records: dict[str, Any]
) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "insert into case_file (tenant_id, ticket_id, records) values (%s, %s, %s) "
            "returning id",
            (tenant_id, ticket_id, json.dumps(records, default=str)),
        )
        row = cur.fetchone()
    assert row is not None
    return int(row["id"])


def load_case_file(
    conn: DbConnection, tenant_id: str, ticket_id: int
) -> dict[str, Any] | None:
    """The most recent case file for a ticket.

    A retried `gather` writes a second one rather than overwriting: what the
    first attempt saw is part of the explanation too.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select records from case_file where tenant_id = %s and ticket_id = %s "
            "order by id desc limit 1",
            (tenant_id, ticket_id),
        )
        row = cur.fetchone()
    if row is None:
        return None
    records = row["records"]
    return records if isinstance(records, dict) else json.loads(records)


def save_assessment(
    conn: DbConnection,
    tenant_id: str,
    ticket_id: int,
    *,
    claim_type: str,
    line_item_ids: tuple[str, ...],
    contradiction: bool,
    needs_human: bool,
    summary: str,
    model_id: str,
    prompt_version: str,
    tokens_in: int = 0,
    tokens_out: int = 0,
    latency_ms: int = 0,
) -> int:
    """Record what the investigator said, with what it cost.

    `model_id` is `keyword_rules` for the no-model adapter rather than being
    left empty: M3 compares the model against that baseline, and a blank would
    make the two indistinguishable in the same column.
    """
    with conn.cursor() as cur:
        cur.execute(
            "insert into assessment (tenant_id, ticket_id, claim_type, line_item_ids, "
            "contradiction, needs_human, summary, model_id, prompt_version, tokens_in, "
            "tokens_out, latency_ms) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "returning id",
            (
                tenant_id,
                ticket_id,
                claim_type,
                list(line_item_ids),
                contradiction,
                needs_human,
                summary,
                model_id,
                prompt_version,
                tokens_in,
                tokens_out,
                latency_ms,
            ),
        )
        row = cur.fetchone()
    assert row is not None
    return int(row["id"])


def load_assessment(
    conn: DbConnection, tenant_id: str, ticket_id: int
) -> AssessmentRow | None:
    with conn.cursor() as cur:
        cur.execute(
            "select claim_type, line_item_ids, contradiction, needs_human, summary, "
            "model_id, prompt_version from assessment "
            "where tenant_id = %s and ticket_id = %s order by id desc limit 1",
            (tenant_id, ticket_id),
        )
        row = cur.fetchone()
    if row is None:
        return None
    return AssessmentRow(
        claim_type=str(row["claim_type"]),
        line_item_ids=tuple(row["line_item_ids"]),
        contradiction=bool(row["contradiction"]),
        needs_human=bool(row["needs_human"]),
        summary=str(row["summary"]),
        model_id=str(row["model_id"]),
        prompt_version=str(row["prompt_version"]),
    )


def save_decision(
    conn: DbConnection,
    tenant_id: str,
    ticket_id: int,
    *,
    outcome: str,
    amount_paise: int,
    proposed_amount_paise: int,
    currency: str,
    money_mode: str,
    policy_version: str,
    reason: str,
    findings: list[dict[str, str]],
    line_item_ids: tuple[str, ...],
    payment_ref: str | None,
    unprovable: bool,
) -> int:
    """Write the decision.

    The table's own CHECK constraints are the second half of H5: an outcome
    other than `refund` carrying money, or a refund naming none, is rejected
    by the database and not by this function. Nothing here re-checks them --
    a second check in Python would be a second place for the rule to be
    wrong, and the database's is the one that cannot be bypassed.
    """
    with conn.cursor() as cur:
        cur.execute(
            "insert into decision (tenant_id, ticket_id, outcome, amount_paise, "
            "proposed_amount_paise, currency, money_mode, policy_version, reason, findings, "
            "line_item_ids, payment_ref, unprovable) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
            (
                tenant_id,
                ticket_id,
                outcome,
                amount_paise,
                proposed_amount_paise,
                currency,
                money_mode,
                policy_version,
                reason,
                json.dumps(findings),
                list(line_item_ids),
                payment_ref,
                unprovable,
            ),
        )
        row = cur.fetchone()
    assert row is not None
    return int(row["id"])


def _decision_from(row: dict[str, Any]) -> DecisionRow:
    findings = row["findings"]
    return DecisionRow(
        id=int(row["id"]),
        tenant_id=str(row["tenant_id"]),
        ticket_id=int(row["ticket_id"]),
        outcome=str(row["outcome"]),
        amount_paise=int(row["amount_paise"]),
        proposed_amount_paise=int(row["proposed_amount_paise"]),
        currency=str(row["currency"]),
        money_mode=str(row["money_mode"]),
        policy_version=str(row["policy_version"]),
        reason=str(row["reason"]),
        findings=findings if isinstance(findings, list) else json.loads(findings),
        line_item_ids=tuple(row["line_item_ids"]),
        payment_ref=None if row["payment_ref"] is None else str(row["payment_ref"]),
        unprovable=bool(row["unprovable"]),
        created_at=row["created_at"],
    )


def load_decision(conn: DbConnection, tenant_id: str, ticket_id: int) -> DecisionRow | None:
    """The latest decision for a ticket.

    A ticket can have two: the `human` one a reviewer was shown, and the
    `refund` one their approval produced. The latest is the one that counts,
    which is why the refund stage can simply ask "does the current decision
    say refund?" and never has to reason about approvals.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select * from decision where tenant_id = %s and ticket_id = %s "
            "order by id desc limit 1",
            (tenant_id, ticket_id),
        )
        row = cur.fetchone()
    return None if row is None else _decision_from(row)


def load_decision_by_id(conn: DbConnection, tenant_id: str, decision_id: int) -> DecisionRow | None:
    with conn.cursor() as cur:
        cur.execute(
            "select * from decision where tenant_id = %s and id = %s", (tenant_id, decision_id)
        )
        row = cur.fetchone()
    return None if row is None else _decision_from(row)


def save_approval(
    conn: DbConnection,
    tenant_id: str,
    decision_id: int,
    *,
    reviewer: str,
    approved: bool,
    note: str = "",
    reviewer_id: int | None = None,
) -> bool:
    """Record a reviewer's answer. `False` means this decision already had one.

    `approval_one_per_decision` makes a second answer impossible rather than
    last-one-wins: two reviewers clicking at once is an ordinary event, and
    which of them won should not decide whether money moves.

    `reviewer` is the name the row reads as; `reviewer_id` is the account that
    was signed in when it was recorded (migration 0007). The web layer copies
    the name off that account, so the two agree by construction -- the id is
    what makes the name checkable after somebody is renamed, and `None` is
    what the rows written before there were accounts honestly say.
    """
    with conn.cursor() as cur:
        cur.execute(
            "insert into approval (tenant_id, decision_id, reviewer, approved, note, reviewer_id) "
            "values (%s, %s, %s, %s, %s, %s) on conflict (decision_id) do nothing returning id",
            (tenant_id, decision_id, reviewer, approved, note, reviewer_id),
        )
        return cur.fetchone() is not None


def load_approval(conn: DbConnection, tenant_id: str, decision_id: int) -> tuple[bool, str] | None:
    with conn.cursor() as cur:
        cur.execute(
            "select approved, reviewer from approval where tenant_id = %s and decision_id = %s",
            (tenant_id, decision_id),
        )
        row = cur.fetchone()
    return None if row is None else (bool(row["approved"]), str(row["reviewer"]))


def save_reply(
    conn: DbConnection,
    tenant_id: str,
    ticket_id: int,
    *,
    template: str,
    body: str,
    dedupe_key: str,
    delivered: bool,
) -> int:
    """Record the message, before or after the channel accepted it.

    Written before sending and updated after, so a crash in between leaves a
    row saying a message may have gone out. The channel de-duplicates on the
    same key, so the retry is safe either way.
    """
    with conn.cursor() as cur:
        cur.execute(
            "insert into reply (tenant_id, ticket_id, template, body, dedupe_key, delivered) "
            "values (%s, %s, %s, %s, %s, %s) "
            "on conflict (tenant_id, dedupe_key) do update set delivered = excluded.delivered "
            "returning id",
            (tenant_id, ticket_id, template, body, dedupe_key, delivered),
        )
        row = cur.fetchone()
    assert row is not None
    return int(row["id"])


def record_event(
    conn: DbConnection,
    tenant_id: str,
    *,
    kind: str,
    ticket_id: int | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    """An append-only note of something worth finding later.

    Never read by any decision. If anything started branching on these, the
    counters they duplicate would become a second source of truth, which is
    what `rebuild` exists to prevent.
    """
    with conn.cursor() as cur:
        cur.execute(
            "insert into event (tenant_id, ticket_id, kind, payload) values (%s, %s, %s, %s)",
            (tenant_id, ticket_id, kind, json.dumps(payload or {}, default=str)),
        )
