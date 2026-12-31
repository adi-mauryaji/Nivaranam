"""S2's daily store cap, reached the way a store would reach it.

The rule has had a unit test since step 1: hand it a `StoreDay` whose counter
is already high and it fires. What nothing proved is the loop around it --
that each unprovable refund actually raises `daily_budget
.unprovable_refunded_paise`, that `decide` reads the day's counter back out of
the database, and that the cap therefore stops the next claim. The frozen
hundred never reaches it (`reports/load.md` section 7 says why: the per-claim
ceiling stops each unprovable claim long before the day's budget sees it), so
the fixture has to be built on purpose, and this is it.

Eleven customers, one small damaged-item claim each, all on one day. Ten of
them come to exactly the cap and are paid; the eleventh is the one that has
to meet a person.
"""

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import drain
from nivaranam.ports.investigator import ClaimAssessment, ClaimType
from nivaranam.store import artifacts, audit
from nivaranam.store import tickets as queue
from nivaranam.store.approvals import waiting_for_a_person
from nivaranam.store.db import DbConnection
from nivaranam.store.rebuild import rebuild
from nivaranam.store.seed import _one_order, seed_store
from nivaranam.store.tickets import Stage

TENANT = "t-dev"

#: `seeds/dev_tickets.json`: a claim the records cannot prove may have 50,000
#: paise, and the store may pay 500,000 of them in a day. Ten orders of the
#: first number come to exactly the second.
CEILING_PAISE = 50_000
CAP_PAISE = 500_000
ORDERS = 11


@pytest.fixture
def system(db: DbConnection, db_url: str, tmp_path: Path):
    seed_store(db)
    now = datetime.now(tz=UTC)
    for index in range(1, ORDERS + 1):
        _one_order(
            db,
            TENANT,
            {
                "order_ref": f"ORD-CAP-{index:02d}",
                "customer_ref": f"cust-cap-{index:02d}",
                "status": "delivered",
                "placed_days_ago": 4,
                "promised_days_ago": 2,
                # S3 wants a damage claim inside the window, and a claim about
                # an item's condition needs an item that arrived.
                "delivered_days_ago": 1,
                "lines": [
                    {
                        "line_id": "L1",
                        "description": "Ceramic mug",
                        "amount_paise": CEILING_PAISE,
                    }
                ],
                "payments": [
                    {
                        "payment_ref": f"pay-cap-{index:02d}",
                        "amount_paise": CEILING_PAISE,
                        "captured": True,
                    }
                ],
            },
            now,
        )
    db.commit()

    built = build(
        {
            "profile": "local-free",
            "database_url": db_url,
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


class EveryTicketIsADamagedItem:
    """One claim type, named for every ticket.

    `keyword_rules` would have to be coaxed into this with wording, and the
    wording is not what is under test: the day's counter is. An investigator
    that answers the same thing every time keeps the fixture about the rule.
    """

    model_id = "damaged-item-stub"

    def assess(self, _case_file, _ticket_text) -> ClaimAssessment:  # noqa: ANN001
        return ClaimAssessment(
            claim_type=ClaimType.DAMAGED_OR_WRONG_ITEM,
            line_item_ids=("L1",),
            contradiction=False,
            needs_human=False,
            summary="the mug arrived cracked",
        )


def post_every_claim(db: DbConnection) -> list[int]:
    ids: list[int] = []
    for index in range(1, ORDERS + 1):
        ticket, _ = queue.intake(
            db,
            tenant_id=TENANT,
            customer_ref=f"cust-cap-{index:02d}",
            order_ref=f"ORD-CAP-{index:02d}",
            subject="Mug tuta hua aaya",
            body="Mug ke handle par crack hai, box kholte hi dikh gaya. Paise wapas chahiye.",
            source="test",
            data_origin="synthetic",
        )
        ids.append(ticket.id)
    db.commit()
    return ids


def decisions(db: DbConnection, ticket_ids: list[int]) -> list[dict]:
    with db.cursor() as cur:
        cur.execute(
            "select ticket_id, outcome, reason, amount_paise, proposed_amount_paise, findings "
            "from decision where tenant_id = %s and ticket_id = any(%s) order by id",
            (TENANT, ticket_ids),
        )
        return [dict(row) for row in cur.fetchall()]


@pytest.mark.db
@pytest.mark.slow
def test_ten_unprovable_refunds_reach_the_cap_and_the_eleventh_meets_a_person(
    system, db: DbConnection
) -> None:
    ticket_ids = post_every_claim(db)
    deps = replace(system.deps, investigator=EveryTicketIsADamagedItem())

    drain(system.settings.database_url, deps, TENANT)

    taken = decisions(db, ticket_ids)
    assert len(taken) == ORDERS, taken

    paid = [row for row in taken if row["outcome"] == "refund"]
    assert len(paid) == ORDERS - 1, (
        f"{len(paid)} of {ORDERS} were paid; the cap is {CAP_PAISE} paise and each claim "
        f"is {CEILING_PAISE}, so exactly ten fit"
    )
    assert {row["reason"] for row in paid} == {"refund_unprovable_allowance"}
    assert sum(row["amount_paise"] for row in paid) == CAP_PAISE

    # The eleventh. A soft rule that fires sends the ticket to a person with
    # the figure it would have paid, rather than denying it.
    refused = [row for row in taken if row["outcome"] == "human"]
    assert len(refused) == 1, refused
    assert refused[0]["reason"] == "needs_review"
    assert refused[0]["amount_paise"] == 0
    assert refused[0]["proposed_amount_paise"] == CEILING_PAISE
    codes = [finding["code"] for finding in refused[0]["findings"]]
    assert codes == ["S2"], refused[0]["findings"]
    assert f"past the cap of {CAP_PAISE}" in refused[0]["findings"][0]["detail"]


@pytest.mark.db
@pytest.mark.slow
def test_the_days_counter_is_what_the_cap_reads_and_it_agrees_with_its_refunds(
    system, db: DbConnection
) -> None:
    """The loop the unit test cannot close: database counter in, rule out."""
    post_every_claim(db)
    deps = replace(system.deps, investigator=EveryTicketIsADamagedItem())

    drain(system.settings.database_url, deps, TENANT)

    with db.cursor() as cur:
        cur.execute(
            "select unprovable_refunded_paise as spent from daily_budget "
            "where tenant_id = %s and day = (now() at time zone 'UTC')::date",
            (TENANT,),
        )
        row = cur.fetchone()
    assert row is not None, "no daily_budget row: the refund stage never raised the counter"
    assert int(row["spent"]) == CAP_PAISE

    # And the counter is not a tally kept beside the truth: `rebuild` recomputes
    # it from the refund rows and finds nothing to repair.
    report = rebuild(db, check_only=True)
    assert report.agrees, [str(disagreement) for disagreement in report.disagreements]


@pytest.mark.db
@pytest.mark.slow
def test_a_claim_the_records_can_prove_does_not_spend_the_days_allowance(
    system, db: DbConnection
) -> None:
    """S2's first sentence, which is what keeps the cap from being a store cap.

    ORD-1001 is the development store's undelivered order: a provable claim.
    It is paid, and the day's unprovable counter stays where it was.
    """
    queue.intake(
        db,
        tenant_id=TENANT,
        customer_ref="cust-anita",
        order_ref="ORD-1001",
        subject="Bottle abhi tak nahi aaya",
        body="Delivery date 6 din pehle nikal gayi aur abhi tak nahi aaya. Paise wapas kar dijiye.",
        source="test",
        data_origin="synthetic",
    )
    db.commit()

    drain(system.settings.database_url, system.deps, TENANT)

    with db.cursor() as cur:
        # Today only. The seeded history writes `daily_budget` rows for the
        # days its own refunds fall on, and summing every day would count a
        # customer's past unprovable refund as this morning's.
        cur.execute(
            "select coalesce(sum(unprovable_refunded_paise), 0) as spent from daily_budget "
            "where tenant_id = %s and day = (now() at time zone 'UTC')::date",
            (TENANT,),
        )
        row = cur.fetchone()
        cur.execute(
            "select count(*) as n, coalesce(sum(amount_paise), 0) as paise from refund "
            "where tenant_id = %s and order_ref = 'ORD-1001'",
            (TENANT,),
        )
        refunds = cur.fetchone()

    assert refunds is not None and int(refunds["n"]) == 1, refunds
    assert row is not None and int(row["spent"]) == 0, (
        "a provable refund spent the unprovable allowance, which would make the cap "
        "a cap on every refund in the store"
    )


# --- the allowance a person waived is still the allowance --------------------


@pytest.mark.db
def test_a_refund_a_person_approved_still_spends_the_days_unprovable_allowance(
    system, db: DbConnection
) -> None:
    """Waiving S2 means paying past it once, not paying outside the count.

    A reviewer can agree that one claim the records cannot prove is worth
    paying. What they cannot do is make it provable -- so the money still
    comes out of the day's unprovable allowance, and the next automatic claim
    sees a smaller one. If the approved refund is not counted, the store's cap
    is quietly spendable twice: once by the person and again by the policy,
    which is exactly the control S2 exists to be.

    `refund.unprovable` is what the counter is built from (`store/rebuild.py`
    recomputes it from these rows), so the flag is the whole of it.
    """
    now = datetime.now(tz=UTC)
    over_the_ceiling = CEILING_PAISE + 10_000
    _one_order(
        db,
        TENANT,
        {
            "order_ref": "ORD-WAIVED",
            "customer_ref": "cust-waived",
            "status": "delivered",
            "placed_days_ago": 4,
            "promised_days_ago": 2,
            "delivered_days_ago": 1,
            "lines": [
                {"line_id": "L1", "description": "Ceramic mug", "amount_paise": over_the_ceiling}
            ],
            "payments": [
                {
                    "payment_ref": "pay-waived",
                    "amount_paise": over_the_ceiling,
                    "captured": True,
                }
            ],
        },
        now,
    )
    ticket, _ = queue.intake(
        db,
        tenant_id=TENANT,
        customer_ref="cust-waived",
        order_ref="ORD-WAIVED",
        subject="Mug tuta hua aaya",
        body="Mug ke handle par crack hai, box kholte hi dikh gaya. Paise wapas chahiye.",
        source="test",
        data_origin="synthetic",
    )
    db.commit()

    deps = replace(system.deps, investigator=EveryTicketIsADamagedItem())
    drain(system.settings.database_url, deps, TENANT)

    # Over the per-claim ceiling, so S2 sends it to a person with the figure.
    waiting = waiting_for_a_person(db, TENANT)
    assert len(waiting) == 1, waiting
    assert [f["code"] for f in waiting[0].findings] == ["S2"]
    assert waiting[0].proposed_amount_paise == over_the_ceiling

    artifacts.save_approval(
        db, TENANT, waiting[0].decision_id, reviewer="adi", approved=True, note="photos seen"
    )
    queue.wake(db, TENANT, ticket.id, Stage.APPROVE)
    db.commit()

    drain(system.settings.database_url, deps, TENANT)

    with db.cursor() as cur:
        cur.execute(
            "select amount_paise, unprovable, state from refund "
            "where tenant_id = %s and order_ref = 'ORD-WAIVED'",
            (TENANT,),
        )
        refund = cur.fetchone()
    assert refund is not None, "the approval never became a refund"
    assert int(refund["amount_paise"]) == over_the_ceiling
    assert refund["unprovable"] is True, (
        "a damaged-item claim is unprovable however it was approved: no record can show "
        "the condition an item arrived in, and a reviewer saying yes does not change that"
    )

    with db.cursor() as cur:
        cur.execute(
            "select unprovable_refunded_paise as spent from daily_budget "
            "where tenant_id = %s and day = (now() at time zone 'UTC')::date",
            (TENANT,),
        )
        day = cur.fetchone()
    assert day is not None and int(day["spent"]) == over_the_ceiling, (
        "the day's allowance did not move, so the next automatic claim gets to spend it again"
    )

    assert rebuild(db, check_only=True).agrees
    assert audit.violations(db, TENANT) == [], (
        "the audit disagrees with the refund it is auditing"
    )
