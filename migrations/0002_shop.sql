-- 0002_shop: the store's own system, invented.
--
-- A separate concern from the foundation, so a separate file. These tables
-- stand in for Shopify or whatever the store really runs. Only the
-- `seeded_postgres` records adapter may read this schema; nothing in policy,
-- pipeline or web touches it, and no foreign key crosses between `shop` and
-- `public` -- a real store's database would not be reachable that way, so
-- pretending otherwise here would let an adapter take a shortcut that cannot
-- exist later.
--
-- Money is whole paise in bigint, as everywhere. Note that shop.payments
-- records what was charged and shop.refunds what the store refunded by hand:
-- the second is the "outside refunds" H3 would be unsound without.

create table shop.orders (
    tenant_id                 text        not null,
    order_ref                 text        not null,
    customer_ref              text        not null,
    currency                  text        not null default 'INR',
    placed_at                 timestamptz not null,
    promised_delivery_at      timestamptz,
    cancelled_before_dispatch boolean     not null default false,
    status                    text        not null,

    primary key (tenant_id, order_ref)
);

create index shop_orders_customer_idx on shop.orders (tenant_id, customer_ref, placed_at desc);

create table shop.order_lines (
    tenant_id     text   not null,
    order_ref     text   not null,
    line_id       text   not null,
    description   text   not null,
    amount_paise  bigint not null check (amount_paise >= 0),

    primary key (tenant_id, order_ref, line_id),
    foreign key (tenant_id, order_ref) references shop.orders (tenant_id, order_ref)
);

create index shop_order_lines_order_idx on shop.order_lines (tenant_id, order_ref);

create table shop.payments (
    tenant_id     text        not null,
    order_ref     text        not null,
    payment_ref   text        not null,
    amount_paise  bigint      not null check (amount_paise > 0),
    captured      boolean     not null default true,
    captured_at   timestamptz,

    primary key (tenant_id, payment_ref),
    foreign key (tenant_id, order_ref) references shop.orders (tenant_id, order_ref)
);

create index shop_payments_order_idx on shop.payments (tenant_id, order_ref);

-- `event_ref` is the store's own id for the event, not ours. A courier
-- webhook that arrives twice must not become two events, which is also what
-- makes the seeder safe to run again. There is no surrogate key: the store
-- already has one.
create table shop.shipment_events (
    tenant_id    text        not null,
    event_ref    text        not null,
    order_ref    text        not null,
    kind         text        not null check (
                     kind in ('dispatched', 'out_for_delivery', 'delivered', 'return_received')),
    occurred_at  timestamptz not null,

    primary key (tenant_id, event_ref),
    foreign key (tenant_id, order_ref) references shop.orders (tenant_id, order_ref)
);

create index shop_shipment_events_order_idx
    on shop.shipment_events (tenant_id, order_ref, occurred_at);

-- Refunds the store made itself, in its own dashboard, without Nivaranam
-- knowing. H3 counts these or it is unsound.
create table shop.refunds (
    tenant_id     text        not null,
    refund_ref    text        not null,
    order_ref     text        not null,
    amount_paise  bigint      not null check (amount_paise > 0),
    refunded_at   timestamptz not null,
    note          text        not null default '',

    -- Same reason as shipment_events, and a sharper one: a store refund
    -- counted twice makes H3's ceiling wrong, and H3 is the rule that stops
    -- an order being refunded past what was captured.
    primary key (tenant_id, refund_ref),
    foreign key (tenant_id, order_ref) references shop.orders (tenant_id, order_ref)
);

create index shop_refunds_order_idx on shop.refunds (tenant_id, order_ref);
