"""The tables a test truncates, kept out of `conftest.py` so tests may import them.

`conftest.py` is pytest's own module and importing it from a test creates a
second copy of it, which breaks fixture finalisation -- pytest fails with a
bare `assert not self._finalizers` from inside its own fixture machinery, a
long way from the import that caused it. So anything a test needs to import
lives here, and `conftest.py` imports it too.
"""

# The shop tables go first: nothing in `public` points at them, but the
# seeder fills both and a test that left shop rows behind would see the
# previous test's store.
SHOP_TABLES: list[tuple[str, str]] = [
    ("shop", "refunds"),
    ("shop", "shipment_events"),
    ("shop", "payments"),
    ("shop", "order_lines"),
    ("shop", "orders"),
    # The simulator's own records. Leaving these behind made a contract test
    # find a refund a *previous* test had sent, under the same idempotency
    # key, and report it as already settled -- which is exactly the behaviour
    # that test was there to check, so it looked like a code fault.
    ("gateway", "refunds"),
    ("gateway", "behaviour"),
]

TABLES: list[str] = [
    "refund_line",
    "refund",
    "approval",
    # Accounts and their sessions (migration 0007). `cascade` below would
    # reach these anyway, through `tenant` -- which is the reason to name
    # them: a reader of this list would otherwise conclude that accounts
    # survive a test, and the day `reviewer` stops referencing `tenant` the
    # wipe would stop happening with nothing to say so. `restart identity` is
    # what lets a test assert on a reviewer id at all.
    "reviewer_session",
    "reviewer",
    "decision",
    "assessment",
    "case_file",
    "reply",
    "event",
    "ticket_stage",
    "ticket",
    "daily_budget",
    "order_ledger",
    "customer",
    "policy_version",
    "tenant",
]
