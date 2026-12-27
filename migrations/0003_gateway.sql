-- 0003_gateway: the refund gateway's own records, invented.
--
-- `ledger_simulator` pretends to be a payment gateway, so it gets its own
-- schema for the same reason `shop` has one: it stands in for a system that
-- is not ours, and when `razorpay` replaces it those rows will live on
-- somebody else's server. No foreign key crosses between `gateway` and
-- `public`, and nothing outside `adapters/ledger_simulator.py` reads it.
--
-- It has to be durable, not in memory. M2 kills the worker with `kill -9` at
-- twenty different points and requires that no ticket is paid twice: a
-- restarted worker calls `lookup` with the same idempotency key, and a
-- simulator that forgot on restart would answer "never seen it" and pay
-- again. A fake that cannot fail the way the real thing fails is not a fake,
-- it is a hole in the test.

create schema gateway;

create table gateway.refunds (
    -- The gateway's own id, which it hands back as `gateway_ref`.
    gateway_ref      text        primary key,
    tenant_id        text        not null,
    order_ref        text        not null,
    payment_ref      text        not null,
    amount_paise     bigint      not null check (amount_paise > 0),
    currency         text        not null,
    money_mode       text        not null check (money_mode in ('simulated', 'test', 'live')),
    status           text        not null check (
                         status in ('accepted', 'settled', 'rejected', 'unknown')),
    -- The key the caller derived from the decision id. A second request
    -- carrying the same key is the same refund, and meets this constraint
    -- rather than creating a second row.
    idempotency_key  text        not null,
    detail           text        not null default '',
    created_at       timestamptz not null default now(),

    constraint gateway_refunds_idempotent unique (payment_ref, idempotency_key)
);

create index gateway_refunds_key_idx on gateway.refunds (idempotency_key);

-- `ledger_simulator` is told what to do next by these rows, so a test can
-- make the gateway time out or refuse without patching anything. Empty means
-- every refund settles, which is what an ordinary run wants.
create table gateway.behaviour (
    tenant_id    text        primary key,
    -- `settle` is the ordinary case. `timeout` returns `unknown` and writes
    -- the row anyway, which is the state that must not be retried blindly.
    -- `reject` is a definite refusal, the only one that releases money.
    mode         text        not null check (mode in ('settle', 'timeout', 'reject')),
    detail       text        not null default '',
    created_at   timestamptz not null default now()
);
