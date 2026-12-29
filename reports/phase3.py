"""Phase 3's evidence: refunds that actually went through Razorpay's sandbox.

The `razorpay` adapter has had tests since it was written, and every one of
them answered a fake HTTP server in this repository (`tests/razorpay_fake.py`).
That proves the adapter against the fake's idea of Razorpay. `profiles.toml`
has therefore kept `sandbox-payments` at `built = false` with a note saying
what was missing: an account, its test keys, and *payments for refunds to go
back to*, because a refund needs a payment and nothing here can create one.

Two of those three arrived. This harness is the third, and the part a person
still has to do is named out loud: **Razorpay will not create a payment from a
server on this account** -- `POST /v1/payments/create/json` answers "The
requested URL was not found", which is how it says server-to-server payments
are not enabled -- so the payments are made by opening five Payment Links in a
browser and paying them with a test card.

Nothing here costs money. The keys are `rzp_test_`, the adapter refuses a
`rzp_live_` key under `money_mode = test` and the other way round, and Test
Mode payments are Razorpay's own simulation.

    uv run python reports/phase3.py links      # create the five links
    uv run python reports/phase3.py status     # who has paid
    uv run python reports/phase3.py collect    # payment ids -> CSVs for `import`
    uv run python reports/phase3.py probe      # the two cases the CLI cannot show

`collect` writes the CSVs `nivaranam import` reads, so the store is built the
way the blueprint says a small seller builds one, not by a seeding script
written for this report.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

API = "https://api.razorpay.com/v1/"
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
#: Not in git: it holds ids from somebody's account, and the report quotes
#: what matters out of it.
RUNS = ROOT / "var" / "sandbox"
TENANT = "t-sandbox"


@dataclass(frozen=True)
class Case:
    """One payment, and the one thing its refund is meant to prove."""

    ref: str
    #: What the customer pays. The line below is what the order says the goods
    #: cost, and the two differ on purpose in SB-02.
    paid_paise: int
    line_paise: int
    proves: str


CASES: tuple[Case, ...] = (
    Case("NIV-SB-01", 30_000, 30_000, "a full refund, automatic, end to end"),
    Case(
        "NIV-SB-02",
        50_000,
        30_000,
        "a partial refund: the goods are refunded, the shipping is not",
    ),
    Case("NIV-SB-03", 25_000, 25_000, "the same refund asked for twice pays once"),
    Case("NIV-SB-04", 15_000, 15_000, "more than was captured is refused"),
    Case("NIV-SB-05", 250_000, 250_000, "past the auto ceiling: a person approves, then it pays"),
)
BY_REF = {case.ref: case for case in CASES}


def auth() -> tuple[str, str]:
    key_id = os.environ.get("RAZORPAY_KEY_ID") or os.environ.get("NIVARANAM_RAZORPAY_KEY_ID")
    secret = os.environ.get("RAZORPAY_KEY_SECRET") or os.environ.get(
        "NIVARANAM_RAZORPAY_KEY_SECRET"
    )
    if not key_id or not secret:
        sys.exit("set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET (set -a && . ./.env && set +a)")
    if not key_id.startswith("rzp_test_"):
        # The same refusal `bootstrap.refuse_bad_combinations` makes, for the
        # same reason: a live key here would spend real money while its
        # operator read the word "test" in a filename.
        sys.exit(f"refusing: {key_id[:9]}... is not a test key, and this harness only tests")
    return (key_id, secret)


def client() -> httpx.Client:
    return httpx.Client(base_url=API, auth=auth(), timeout=40.0)


def _links(http: httpx.Client, *, with_payments: bool = False) -> dict[str, dict[str, Any]]:
    """Every link this harness has made, by its reference id.

    Read from Razorpay rather than from a local file, so a second run after a
    crash, or on another machine, sees what is actually there.

    **The listing does not carry the payments.** It reports `status: paid` and
    `amount_paid`, and its `payments` key is absent -- only fetching a link
    one at a time returns the array with the `pay_...` ids in it. Asking the
    listing for them is how this harness first read five paid links as none
    paid.
    """
    response = http.get("payment_links", params={"count": 100})
    response.raise_for_status()
    found: dict[str, dict[str, Any]] = {}
    for link in response.json().get("payment_links", []):
        ref = link.get("reference_id")
        if ref in BY_REF:
            found[ref] = link
    if not with_payments:
        return found

    for ref, link in list(found.items()):
        one = http.get(f"payment_links/{link['id']}")
        one.raise_for_status()
        found[ref] = one.json()
    return found


def cmd_links() -> int:
    """Create the links that do not exist yet, and print all five."""
    with client() as http:
        have = _links(http)
        for case in CASES:
            if case.ref in have:
                continue
            response = http.post(
                "payment_links",
                json={
                    "amount": case.paid_paise,
                    "currency": "INR",
                    "description": f"Nivaranam sandbox {case.ref}",
                    "reference_id": case.ref,
                    # No customer, and no notification: there is nobody to
                    # notify, and a test harness has no business sending a
                    # message to anyone's phone.
                    "notify": {"sms": False, "email": False},
                    "reminder_enable": False,
                },
            )
            if response.status_code >= 400:
                print(f"{case.ref}: HTTP {response.status_code} {response.text[:200]}")
                return 1
            have[case.ref] = response.json()

        RUNS.mkdir(parents=True, exist_ok=True)
        (RUNS / "links.json").write_text(json.dumps(have, indent=2), encoding="utf-8")

    print(f"{'case':<10} {'amount':>9}  {'status':<9} link")
    for case in CASES:
        link = have[case.ref]
        print(
            f"{case.ref:<10} {_rupees(case.paid_paise):>9}  "
            f"{link.get('status', '?'):<9} {link.get('short_url', '?')}"
        )
    # The card matters. `4111 1111 1111 1111` is the test number everybody
    # remembers, and Razorpay does not list it for Indian payments: checkout
    # reads it as an international card and refuses it, because international
    # payments are off by default on an Indian account. The number below is
    # the one their own documentation gives for domestic test payments.
    print("\nPay each one with Razorpay's domestic test card:")
    print("  4100 2800 0000 1007 (Visa debit), any future expiry, any CVV,")
    print("  then any OTP of 4 to 10 digits on the mock bank page.")
    print("Nothing real is charged: these are test-mode payments on a test key.")
    return 0


def cmd_status() -> int:
    with client() as http:
        have = _links(http, with_payments=True)
    paid = 0
    for case in CASES:
        link = have.get(case.ref)
        if link is None:
            print(f"{case.ref:<10} no link yet")
            continue
        payments = link.get("payments") or []
        captured = [p for p in payments if p.get("status") == "captured"]
        paid += 1 if captured else 0
        where = captured[0]["payment_id"] if captured else link.get("status", "?")
        print(f"{case.ref:<10} {_rupees(case.paid_paise):>9}  {where}")
    print(f"\n{paid} of {len(CASES)} paid")
    return 0 if paid == len(CASES) else 2


def cmd_collect() -> int:
    """Turn the paid links into the three CSVs `nivaranam import` reads.

    The orders are 45 days old and were promised 30 days ago, with no
    delivery event, so a non-delivery claim on any of them is one the records
    support -- the point is to reach the gateway, not to smuggle anything past
    the proof table.
    """
    with client() as http:
        have = _links(http, with_payments=True)

    rows: list[tuple[Case, str]] = []
    for case in CASES:
        link = have.get(case.ref, {})
        captured = [p for p in (link.get("payments") or []) if p.get("status") == "captured"]
        if not captured:
            print(f"{case.ref} is not paid yet; run `status` and pay its link first")
            return 2
        payment = captured[0]
        if int(payment["amount"]) != case.paid_paise:
            print(f"{case.ref}: paid {payment['amount']} paise, expected {case.paid_paise}")
            return 1
        rows.append((case, str(payment["payment_id"])))

    now = datetime.now(tz=UTC)
    placed = (now - timedelta(days=45)).isoformat()
    promised = (now - timedelta(days=30)).isoformat()
    RUNS.mkdir(parents=True, exist_ok=True)

    _write_csv(
        RUNS / "orders.csv",
        ("order_ref", "customer_ref", "placed_at", "status", "promised_delivery_at"),
        [
            (case.ref, f"cust-{case.ref.lower()}", placed, "placed", promised)
            for case, _ in rows
        ],
    )
    _write_csv(
        RUNS / "order_lines.csv",
        ("order_ref", "line_id", "description", "amount_paise"),
        [(case.ref, "L1", "Sandbox item", str(case.line_paise)) for case, _ in rows],
    )
    _write_csv(
        RUNS / "payments.csv",
        ("order_ref", "payment_ref", "amount_paise"),
        [(case.ref, payment_ref, str(case.paid_paise)) for case, payment_ref in rows],
    )
    (RUNS / "payments.json").write_text(
        json.dumps({case.ref: payment_ref for case, payment_ref in rows}, indent=2),
        encoding="utf-8",
    )
    print(f"wrote {RUNS}/orders.csv, order_lines.csv, payments.csv for {len(rows)} orders")
    return 0


def cmd_probe() -> int:
    """The two cases a ticket cannot show, run against the real gateway.

    Both are about what the adapter does with Razorpay's answers, not about
    what the policy decides, and neither can be reached by posting a ticket:
    the pipeline will not send the same refund twice (that is the behaviour
    under test) and the policy refuses an over-capture before the gateway
    ever hears about it (H3). So they are sent straight at the composed
    system's gateway -- the real one, built by `bootstrap`, not a client made
    here.
    """
    from nivaranam.bootstrap import build
    from nivaranam.ports.refunds import MoneyMode, RefundInstruction

    payments = json.loads((RUNS / "payments.json").read_text(encoding="utf-8"))
    for ref in ("NIV-SB-03", "NIV-SB-04"):
        if ref not in payments:
            print(f"{ref} has no payment yet; run `collect` first")
            return 2

    findings: dict[str, Any] = {}
    system = build(
        {
            "profile": "local-free",
            "investigator": "keyword_rules",
            "refunds": "razorpay",
            "money_mode": "test",
            "tenant_id": TENANT,
            "policy_version": "p0-sandbox",
        }
    )
    try:
        gateway = system.deps.gateway

        # --- asked twice, paid once ------------------------------------------
        repeat = BY_REF["NIV-SB-03"]
        instruction = RefundInstruction(
            tenant_id=TENANT,
            order_ref=repeat.ref,
            payment_ref=payments[repeat.ref],
            amount_paise=repeat.line_paise,
            money_mode=MoneyMode.TEST,
            idempotency_key=f"{repeat.ref}-probe-0001",
        )
        first = gateway.send(instruction)
        second = gateway.send(instruction)
        with client() as http:
            listed = http.get(f"payments/{payments[repeat.ref]}/refunds")
            listed.raise_for_status()
            at_razorpay = listed.json().get("items", [])
        findings["asked_twice"] = {
            "payment": _masked(payments[repeat.ref]),
            "first": _result(first),
            "second": _result(second),
            "refunds_at_razorpay": [
                {"id": _masked(r["id"]), "amount": r["amount"], "status": r["status"]}
                for r in at_razorpay
            ],
        }

        # --- more than was captured -------------------------------------------
        over = BY_REF["NIV-SB-04"]
        too_much = RefundInstruction(
            tenant_id=TENANT,
            order_ref=over.ref,
            payment_ref=payments[over.ref],
            amount_paise=over.paid_paise + 100_00,
            money_mode=MoneyMode.TEST,
            idempotency_key=f"{over.ref}-probe-0001",
        )
        refused = gateway.send(too_much)
        with client() as http:
            listed = http.get(f"payments/{payments[over.ref]}/refunds")
            listed.raise_for_status()
            after = listed.json().get("items", [])
        findings["over_capture"] = {
            "payment": _masked(payments[over.ref]),
            "asked_paise": too_much.amount_paise,
            "captured_paise": over.paid_paise,
            "result": _result(refused),
            "refunds_at_razorpay": len(after),
        }
    finally:
        system.close()

    (RUNS.parent.parent / "reports" / "phase3-probe.json").write_text(
        json.dumps(findings, indent=2), encoding="utf-8"
    )
    print(json.dumps(findings, indent=2))
    return 0


def _write_csv(path: Path, header: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def cmd_verify() -> int:
    """What Razorpay says happened, which is the only account that settles it.

    Our own `refund` rows are what this system believes; this reads the other
    side. Written masked into `reports/phase3-verified.json` so the report
    quotes a file rather than somebody's terminal.
    """
    payments = json.loads((RUNS / "payments.json").read_text(encoding="utf-8"))
    checked: list[dict[str, Any]] = []
    with client() as http:
        for case in CASES:
            pay = payments[case.ref]
            payment = http.get(f"payments/{pay}")
            payment.raise_for_status()
            refunds = http.get(f"payments/{pay}/refunds")
            refunds.raise_for_status()
            body = payment.json()
            checked.append(
                {
                    "case": case.ref,
                    "proves": case.proves,
                    "payment": _masked(pay),
                    "captured_paise": int(body["amount"]),
                    "refunded_paise": int(body.get("amount_refunded") or 0),
                    "refunds": [
                        {
                            "id": _masked(r["id"]),
                            "amount_paise": int(r["amount"]),
                            "status": r["status"],
                        }
                        for r in refunds.json().get("items", [])
                    ],
                }
            )

    (ROOT / "reports" / "phase3-verified.json").write_text(
        json.dumps(checked, indent=2), encoding="utf-8"
    )
    print(f"{'case':<10} {'captured':>9} {'refunded':>9}  refunds")
    for row in checked:
        shown = ", ".join(
            f"{r['id']}:{r['amount_paise']}:{r['status']}" for r in row["refunds"]
        )
        print(
            f"{row['case']:<10} {row['captured_paise']:>9} "
            f"{row['refunded_paise']:>9}  {shown or '-'}"
        )
    return 0


def _result(result: Any) -> dict[str, Any]:
    """A `RefundResult` with its gateway id masked, for the committed file."""
    shown = dict(result.model_dump())
    if shown.get("gateway_ref"):
        shown["gateway_ref"] = _masked(str(shown["gateway_ref"]))
    return shown


def _masked(ref: str) -> str:
    """`pay_...Xyz9`. Ids from somebody's account do not belong in a public repository.

    They are test-mode ids and no use to a reader -- nobody can query another
    account -- so the committed evidence keeps only enough to tell the five
    apart. The whole ids stay in `var/sandbox/`, which git ignores.
    """
    return f"{ref[:4]}...{ref[-4:]}" if len(ref) > 10 else ref


def _rupees(paise: int) -> str:
    return f"Rs {paise / 100:,.2f}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("links", "status", "collect", "probe", "verify"))
    args = parser.parse_args()
    return {
        "links": cmd_links,
        "status": cmd_status,
        "collect": cmd_collect,
        "probe": cmd_probe,
        "verify": cmd_verify,
    }[args.command]()


if __name__ == "__main__":
    raise SystemExit(main())
