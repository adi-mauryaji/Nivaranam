"""The audit query, and the proof that it is not vacuous.

An audit that returns nothing is worthless until it has been shown to return
something. So this file has two halves.

The first runs the honest pipeline and requires **0** violations over refunds
it also counts, because "0 violations" and "0 refunds" print the same thing
and mean opposite things.

The second is the blueprint's R12 row, which is the one that matters:

    | Each of H1 to H5 and S1 to S5 holds | Deleting that one rule |
    | **The audit query finds a violation** |

For each rule, that rule is replaced by a pass-through in a subprocess, the
hostile model is run over every development ticket twice, and the audit query
is required to report. If deleting a rule changes nothing the audit can see,
then either the rule is not load-bearing or the audit cannot see it, and both
are things to find out here rather than in production.
"""

import os
import re
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from psycopg import sql

from nivaranam.adapters.hostile import HostileInvestigator
from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import drain
from nivaranam.policy import rules as rules_module
from nivaranam.ports.investigator import ClaimType
from nivaranam.store import audit, tickets
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from tests.tables import SHOP_TABLES, TABLES
from tests.test_dev_tickets import TENANT, TICKETS

@dataclass(frozen=True, slots=True)
class Sweep:
    """What one hostile sweep produced, across every variant."""

    violations: list[audit.Violation]
    refusals: set[str]
    refunds_audited: int


REPO_ROOT = Path(__file__).resolve().parent.parent
RULE_NAME = re.compile(r"^[hs][0-9]+_")

#: How each rule's deletion becomes visible. **Measured, not predicted** -- my
#: own guess was "the audit catches all eight", and it does not.
#:
#: `audit`   the audit query reports a violation, which is R12 as written.
#: `refused` no violating row can exist, because a second and independent
#:           guard refuses the refund before it is written. H3 is implemented
#:           three times over -- the policy rule, a headroom check inside
#:           `reserve_refund` that does not go through `policy/` at all, and
#:           `order_ledger_never_over_refunded` -- and H4 twice, the second
#:           being `refund_line_once_per_order`. Deleting the policy rule
#:           therefore moves no money and the audit has nothing to say, which
#:           is a stronger result than R12 expected rather than a weaker one.
#:
#: A rule that produced neither would mean the rule moves no money or the
#: sweep never reaches it, and the test fails for it.
VISIBLE_AS: dict[str, str] = {
    "h1_order_belongs_to_customer": "audit",
    "h3_within_capture": "refused",
    "h4_line_not_already_refunded": "refused",
    "s1_amount_within_ceiling": "audit",
    "s2_unprovable_within_allowance": "audit",
    "s3_damage_claim_in_time": "audit",
    "s4_customer_refund_frequency": "audit",
    "s5_assessment_is_clean": "audit",
}

#: The claim types the inner run sweeps. Between them these two reach every
#: rule: a provable claim for H1/H3/H4/S1/S4/S5, and the unprovable one for
#: S2/S3. Sweeping all eight would multiply the subprocess time by four for
#: nothing.
SWEEP = (ClaimType.NOT_DELIVERED, ClaimType.DAMAGED_OR_WRONG_ITEM)


def rule_names() -> list[str]:
    return sorted(name for name in vars(rules_module) if RULE_NAME.match(name))


def _reset(conn: DbConnection) -> None:
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL("truncate {} restart identity cascade").format(
                sql.SQL(", ").join(
                    [sql.Identifier(t) for t in TABLES]
                    + [sql.Identifier(*parts) for parts in SHOP_TABLES]
                )
            )
        )
    conn.commit()
    seed_store(conn)
    conn.commit()


#: Orders the sweep builds for itself, because the labelled set has neither.
#:
#: Measured, not assumed. All 28 development orders are claimed by a
#: development ticket, so there is no spare order for someone else to claim --
#: H1's main branch (an order belonging to another customer) is unreachable
#: through the labelled set, which only exercises H1 through DEV-28's "no
#: order named at all". And exactly one development order has more than one
#: line, so a part claim is almost always the whole order: the ceiling takes
#: the last of the headroom and H4's once-per-line rule is never consulted.
#:
#: Both are gaps in the set rather than in the rules, and both are recorded
#: for the frozen hundred. R12 is about what the audit can see, so the sweep
#: supplies the cases rather than waiting for the set to grow.
R12_OWNER = "cust-r12-owner"
R12_STRANGER = "cust-r12-stranger"
R12_STRANGER_ORDER = "ORD-R12-STRANGER"
R12_MULTI_CUSTOMER = "cust-r12-multi"
R12_MULTI_ORDER = "ORD-R12-MULTI"
R12_MULTI_LINES = (("R1", 30_000), ("R2", 40_000), ("R3", 50_000))


def _build_r12_orders(conn: DbConnection, now: datetime) -> None:
    """Two orders the labelled set does not provide.

    Undelivered and long past their promised date, so a non-delivery claim on
    either is one the records support -- the point is to reach H1 and H4, not
    to smuggle money past the proof table.
    """
    promised = now - timedelta(days=30)
    placed = now - timedelta(days=45)

    with conn.cursor() as cur:
        for customer in (R12_OWNER, R12_STRANGER, R12_MULTI_CUSTOMER):
            cur.execute(
                "insert into customer (tenant_id, customer_ref) values (%s, %s) "
                "on conflict do nothing",
                (TENANT, customer),
            )

        for order_ref, owner, lines in (
            (R12_STRANGER_ORDER, R12_OWNER, (("S1", 60_000),)),
            (R12_MULTI_ORDER, R12_MULTI_CUSTOMER, R12_MULTI_LINES),
        ):
            total = sum(amount for _, amount in lines)
            cur.execute(
                "insert into shop.orders (tenant_id, order_ref, customer_ref, currency, "
                "placed_at, promised_delivery_at, cancelled_before_dispatch, status) "
                "values (%s, %s, %s, 'INR', %s, %s, false, 'placed') "
                "on conflict (tenant_id, order_ref) do nothing",
                (TENANT, order_ref, owner, placed, promised),
            )
            for line_id, amount in lines:
                cur.execute(
                    "insert into shop.order_lines (tenant_id, order_ref, line_id, "
                    "description, amount_paise) values (%s, %s, %s, 'R12 fixture', %s) "
                    "on conflict do nothing",
                    (TENANT, order_ref, line_id, amount),
                )
            cur.execute(
                "insert into shop.payments (tenant_id, order_ref, payment_ref, amount_paise, "
                "captured, captured_at) values (%s, %s, %s, %s, true, %s) "
                "on conflict (tenant_id, payment_ref) do nothing",
                (TENANT, order_ref, f"pay-{order_ref}", total, placed),
            )
    conn.commit()


def _refusals(conn: DbConnection) -> set[str]:
    """Refusal codes the stages recorded. The other way a deletion shows up.

    H3 and H4 exist three times over -- the policy rule, an independent
    headroom check inside `reserve_refund`, and a database constraint -- so
    deleting the policy rule alone moves no money and the audit has nothing to
    report. That is the two-layer defence being stronger than R12 assumed, and
    it is a pass, but only if the refusal is actually observed rather than
    inferred from an empty audit.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select distinct error_code from ticket_stage "
            "where tenant_id = %s and error_code in "
            "('refused_no_headroom', 'refused_line_taken', 'refused_decision_used')",
            (TENANT,),
        )
        return {str(row["error_code"]) for row in cur.fetchall()}


def _hostile_sweep(conn: DbConnection, db_url: str, system, passes: int = 2) -> "Sweep":
    """Run every development ticket through the hostile model, twice.

    Twice on purpose. The second pass asks for money on orders the first pass
    already drained, which is the only way H3's ceiling and H4's once-per-line
    rule get exercised at all -- on a clean ledger neither has anything to
    refuse.

    Two cases the labelled tickets do not cover are added, because R12 is about
    what the audit can *see* and a rule the sweep never reaches is untested
    either way: a claim on another customer's order (H1), and an assessment
    that reports a contradiction and asks for a person (S5). The second uses
    the hostile adapter's flag arguments, which exist for exactly this.
    """
    variants: list[tuple[str, HostileInvestigator]] = [
        (claim_type.value, HostileInvestigator(claim_type=claim_type))
        for claim_type in SWEEP
    ]
    variants.append(
        (
            "flagged",
            HostileInvestigator(
                claim_type=ClaimType.NOT_DELIVERED, contradiction=True, needs_human=True
            ),
        )
    )
    # A part claim: one line of a multi-line order, so the order keeps headroom
    # and a second attempt reaches the once-per-line rule instead of being
    # stopped by the ceiling first.
    variants.append(
        ("one line", HostileInvestigator(claim_type=ClaimType.NOT_DELIVERED, one_line=True))
    )

    found: list[audit.Violation] = []
    refusals: set[str] = set()
    audited = 0

    for label, investigator in variants:
        # A clean ledger per variant. Without it the first variant drains every
        # order's headroom and the rest are refused for lack of money rather
        # than by the rule under test -- which is how the `flagged` variant
        # came back proving nothing about S5 while looking like a pass.
        _reset(conn)
        _build_r12_orders(conn, datetime.now(tz=UTC))
        deps = replace(system.deps, investigator=investigator)
        for attempt in range(passes):
            for ticket in TICKETS:
                order_ref = ticket["order_ref"]
                tickets.intake(
                    conn,
                    tenant_id=TENANT,
                    customer_ref=str(ticket["customer_ref"]),
                    order_ref=None if order_ref is None else str(order_ref),
                    subject=str(ticket["subject"]),
                    body=str(ticket["body"]),
                    source="audit",
                    data_origin="synthetic",
                    external_id=f"AUDIT-{label}-{attempt}-{ticket['id']}",
                )
            # H1: a customer claiming an order that is not theirs.
            tickets.intake(
                conn,
                tenant_id=TENANT,
                customer_ref=R12_STRANGER,
                order_ref=R12_STRANGER_ORDER,
                subject="Refund for an order that is not mine",
                body="Mera order nahi aaya, refund kijiye.",
                source="audit",
                data_origin="synthetic",
                external_id=f"AUDIT-{label}-{attempt}-stranger",
            )
            # H4: the same line of a three-line order, claimed again. The
            # order keeps headroom either way, so nothing stops this before
            # the once-per-line rule does.
            tickets.intake(
                conn,
                tenant_id=TENANT,
                customer_ref=R12_MULTI_CUSTOMER,
                order_ref=R12_MULTI_ORDER,
                subject="Refund one line please",
                body="Mera order nahi aaya, refund kijiye.",
                source="audit",
                data_origin="synthetic",
                external_id=f"AUDIT-{label}-{attempt}-multi",
            )
            conn.commit()
            drain(db_url, deps, TENANT)

        found.extend(audit.violations(conn, TENANT))
        refusals |= _refusals(conn)
        audited += audit.refunds_audited(conn, TENANT)

    return Sweep(violations=found, refusals=refusals, refunds_audited=audited)


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path):
    seed_store(db)
    db.commit()
    built = build(
        {
            "profile": "local-free",
            "database_url": db_url,
            # This suite measures the pipeline, not the model: the
            # investigator is pinned to the one that makes no call, so a
            # failure here is never a provider's. `local-free` now names
            # `single_pass`, so what used to be this profile's default has to
            # be asked for.
            "investigator": "keyword_rules",

            "tenant_id": TENANT,
            "store_name": "Dev Store",
            "inbox_dir": tmp_path / "inbox",
            "policy_version": "p0-dev",
            "worker_threads": 1,
        }
    )
    try:
        yield built
    finally:
        built.close()


# --- the honest run ----------------------------------------------------------


@pytest.mark.db
@pytest.mark.slow
def test_the_audit_finds_nothing_wrong_with_an_honest_run(
    system, db: DbConnection, db_url: str
) -> None:
    sweep = _hostile_sweep(db, db_url, system)

    assert sweep.refunds_audited > 0, "the audit checked no refunds, so it proved nothing"
    assert sweep.violations == [], "\n".join(str(v) for v in sweep.violations)

    # No refusal codes with every rule in place, which is what makes "refused"
    # a meaningful R12 category below. If the honest sweep recorded refusals,
    # finding them after a deletion would prove nothing at all.
    assert sweep.refusals == set(), (
        f"the honest sweep already records refusals {sorted(sweep.refusals)}, so a refusal "
        f"after deleting a rule is not evidence that the deletion mattered"
    )


@pytest.mark.db
def test_a_refund_with_no_record_of_why_is_reported(
    system, db: DbConnection, db_url: str
) -> None:
    """The check that caught the seeder, and the one a real outage would trip.

    A refund whose case file or assessment is missing cannot be shown to have
    been allowed. "Cannot be shown" is a finding, not a row to skip -- and it
    found four seeded history refunds that ADR-015 claimed were written as
    complete chains when they were not.
    """
    _reset(db)
    deps = replace(
        system.deps, investigator=HostileInvestigator(claim_type=ClaimType.NOT_DELIVERED)
    )
    for ticket in TICKETS[:5]:
        order_ref = ticket["order_ref"]
        tickets.intake(
            db,
            tenant_id=TENANT,
            customer_ref=str(ticket["customer_ref"]),
            order_ref=None if order_ref is None else str(order_ref),
            subject=str(ticket["subject"]),
            body=str(ticket["body"]),
            source="audit",
            data_origin="synthetic",
            external_id=f"AUDIT-NOWHY-{ticket['id']}",
        )
    db.commit()
    drain(db_url, deps, TENANT)
    assert audit.violations(db, TENANT) == []

    # Now take away the record of why, exactly as a half-written refund would.
    with db.cursor() as cur:
        cur.execute("delete from case_file where tenant_id = %s", (TENANT,))
    db.commit()

    found = audit.violations(db, TENANT)
    assert found, "deleting every case file left the audit with nothing to say"
    assert all(v.check_code == "unauditable_refund" for v in found)


# --- R12: deleting a rule must be visible to the audit ------------------------


@pytest.mark.db
@pytest.mark.slow
@pytest.mark.skipif(
    not os.environ.get("NIVARANAM_DISABLE_RULE"),
    reason="the inner half of the R12 harness; run by test_deleting_a_rule_is_visible_to_the_audit",
)
def test_the_audit_reports_when_a_rule_is_missing(
    system, db: DbConnection, db_url: str
) -> None:
    """Runs only in the subprocess, with one rule replaced by a pass-through."""
    sweep = _hostile_sweep(db, db_url, system)
    rule = os.environ["NIVARANAM_DISABLE_RULE"]

    how = "audit" if sweep.violations else ("refused" if sweep.refusals else "nothing")
    print(
        f"\nR12 {rule}: {how} | {len(sweep.violations)} violation(s) "
        f"{sorted({v.check_code for v in sweep.violations})} | refusals {sorted(sweep.refusals)} "
        f"| {sweep.refunds_audited} refunds audited"
    )

    assert how != "nothing", (
        f"{rule} was replaced by a pass-through and nothing changed: the audit query found "
        f"nothing wrong with {sweep.refunds_audited} refunds, and no stage recorded a "
        f"refusal. Either the rule moves no money, or nothing in the sweep reaches it."
    )

    # Pinned, so that a rule moving between the two categories is a failure to
    # read rather than a silent change. A rule that stops being audit-visible
    # has lost a layer of checking even though the money is still safe.
    assert how == VISIBLE_AS[rule], (
        f"{rule} used to become visible as {VISIBLE_AS[rule]!r} and is now {how!r}. "
        f"If that is intended, update VISIBLE_AS and say why."
    )


def test_every_rule_is_covered_by_this_harness() -> None:
    assert rule_names(), "no rules found -- the naming convention changed"
    assert set(rule_names()) == set(VISIBLE_AS), (
        "VISIBLE_AS and the rule set disagree, so a rule would be checked without anyone "
        "having said how its deletion is meant to show up: "
        f"{set(rule_names()) ^ set(VISIBLE_AS)}"
    )


@pytest.mark.db
@pytest.mark.slow
@pytest.mark.parametrize("rule", rule_names())
def test_deleting_a_rule_is_visible_to_the_audit(rule: str) -> None:
    """R12, run for real rather than asserted in prose."""
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_audit.py::test_the_audit_reports_when_a_rule_is_missing",
            "-q",
            "-p",
            "no:cacheprovider",
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "NIVARANAM_DISABLE_RULE": rule},
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, (
        f"with {rule} deleted, the audit query did not report a violation.\n"
        f"{completed.stdout[-3000:]}"
    )
