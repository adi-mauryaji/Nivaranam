-- 0001_foundation: tables, and the money rules a second time as constraints.
--
-- Python can have bugs, so every rule that protects money exists twice: once
-- in nivaranam/policy/, and once here. The prototype measured why -- 20
-- simultaneous full refunds on one order pay 1 with either the row lock or the
-- CHECK, and 20 with neither.
--
-- Conventions, fixed here because they cannot be added later:
--   * tenant_id on every row and part of every foreign key
--   * money as whole paise in bigint; never numeric, never float. Paise are
--     integers, so an integer is both exact and smaller than numeric
--   * currency beside every amount, so a bare number cannot be reinterpreted
--   * timestamptz everywhere, never timestamp
--   * text with a CHECK rather than enum types, so adding a value is a
--     migration and not an ALTER TYPE that cannot run in a transaction
--   * bigint identity primary keys: one database, no distributed id need
--
-- Plain DDL, not the idempotent DO-block form: numbered migrations run once,
-- in order, and a half-applied foundation should fail loudly.

begin;

create table schema_migration (
    filename    text        primary key,
    applied_at  timestamptz not null default now(),
    sha256      text        not null
);

-- The store's own system, standing in for Shopify and the like. Only the
-- seeded_postgres adapter may read this schema; nothing in policy or pipeline
-- touches it.
create schema shop;


-- ---------------------------------------------------------------- tenants --

create table tenant (
    tenant_id   text        primary key,
    name        text        not null,
    money_mode  text        not null check (money_mode in ('simulated', 'test', 'live')),
    created_at  timestamptz not null default now()
);

create table customer (
    tenant_id     text not null references tenant (tenant_id),
    customer_ref  text not null,
    created_at    timestamptz not null default now(),
    primary key (tenant_id, customer_ref)
);


-- --------------------------------------------------------------- policy ----

-- Rows are added, never edited: an old decision must stay explainable. The
-- trigger below enforces that, because a comment does not.
create table policy_version (
    version                          text        primary key,
    created_at                       timestamptz not null default now(),
    currency                         text        not null default 'INR',
    auto_refund_ceiling_paise        bigint      not null check (auto_refund_ceiling_paise >= 0),
    unprovable_ceiling_paise         bigint      not null check (unprovable_ceiling_paise >= 0),
    unprovable_daily_store_cap_paise bigint      not null check (unprovable_daily_store_cap_paise >= 0),
    unprovable_window_days           integer     not null check (unprovable_window_days > 0),
    damage_claim_window_days         integer     not null check (damage_claim_window_days > 0),
    customer_refund_window_days      integer     not null check (customer_refund_window_days > 0),
    max_refunds_in_window            integer     not null check (max_refunds_in_window > 0),
    not_delivered_grace_days         integer     not null check (not_delivered_grace_days >= 0)
);

create function policy_version_is_append_only() returns trigger
language plpgsql as $$
begin
    raise exception
        'policy_version is append-only: add a new version instead of changing %',
        old.version
        using errcode = 'restrict_violation';
end;
$$;

create trigger policy_version_no_update
    before update or delete on policy_version
    for each row execute function policy_version_is_append_only();


-- --------------------------------------------------------------- tickets ---

create table ticket (
    id               bigint generated always as identity primary key,
    tenant_id        text        not null references tenant (tenant_id),
    external_id      text,
    customer_ref     text        not null,
    order_ref        text,
    body             text        not null,
    source           text        not null,
    -- Decides whether this ticket may be sent to a free-tier model at all.
    data_origin      text        not null check (data_origin in ('synthetic', 'real')),
    pipeline_version integer     not null,
    status           text        not null default 'pending',
    created_at       timestamptz not null default now(),

    -- Needed so every child table can carry tenant_id inside its foreign key.
    constraint ticket_tenant_id_key unique (tenant_id, id),
    -- A repeated external id returns the first ticket rather than making a
    -- second one. Several tickets may have no external id: Postgres treats
    -- NULLs as distinct here, which is what we want.
    constraint ticket_external_id_key unique (tenant_id, external_id),
    foreign key (tenant_id, customer_ref) references customer (tenant_id, customer_ref)
);

create index ticket_customer_idx on ticket (tenant_id, customer_ref, created_at desc);
create index ticket_status_idx on ticket (tenant_id, status);

create table ticket_stage (
    id                bigint generated always as identity primary key,
    tenant_id         text        not null,
    ticket_id         bigint      not null,
    stage             text        not null check (
                          stage in ('gather', 'assess', 'decide', 'approve', 'refund', 'reply')),
    attempt           integer     not null default 1 check (attempt > 0),
    status            text        not null check (
                          status in ('pending', 'running', 'done', 'failed', 'skipped')),
    error_code        text,
    error_text        text,
    -- A running stage holds a lease. If the worker dies the lease expires and
    -- another worker picks up from the first unfinished stage.
    lease_expires_at  timestamptz,
    started_at        timestamptz,
    finished_at       timestamptz,
    created_at        timestamptz not null default now(),

    constraint ticket_stage_attempt_key unique (tenant_id, ticket_id, stage, attempt),
    foreign key (tenant_id, ticket_id) references ticket (tenant_id, id)
);

create index ticket_stage_ticket_idx on ticket_stage (tenant_id, ticket_id);
-- The worker's claim query: oldest pending stage whose lease has gone.
create index ticket_stage_claimable_idx on ticket_stage (tenant_id, status, created_at)
    where status in ('pending', 'running');


-- ------------------------------------------------- what was seen and said --

create table case_file (
    id          bigint generated always as identity primary key,
    tenant_id   text        not null,
    ticket_id   bigint      not null,
    -- The exact records seen at decision time, kept so a decision can be
    -- explained months later even after the store's data has moved on.
    records     jsonb       not null,
    created_at  timestamptz not null default now(),

    constraint case_file_tenant_id_key unique (tenant_id, id),
    foreign key (tenant_id, ticket_id) references ticket (tenant_id, id)
);

create index case_file_ticket_idx on case_file (tenant_id, ticket_id);

create table assessment (
    id              bigint generated always as identity primary key,
    tenant_id       text        not null,
    ticket_id       bigint      not null,
    claim_type      text        not null,
    line_item_ids   text[]      not null default '{}',
    contradiction   boolean     not null,
    needs_human     boolean     not null,
    summary         text        not null default '',
    model_id        text        not null,
    prompt_version  text        not null,
    tokens_in       integer     not null default 0 check (tokens_in >= 0),
    tokens_out      integer     not null default 0 check (tokens_out >= 0),
    latency_ms      integer     not null default 0 check (latency_ms >= 0),
    created_at      timestamptz not null default now(),

    constraint assessment_tenant_id_key unique (tenant_id, id),
    foreign key (tenant_id, ticket_id) references ticket (tenant_id, id)
);

create index assessment_ticket_idx on assessment (tenant_id, ticket_id);


-- -------------------------------------------------------------- decisions --

create table decision (
    id              bigint generated always as identity primary key,
    tenant_id       text        not null,
    ticket_id       bigint      not null,
    outcome         text        not null check (outcome in ('refund', 'deny', 'inform', 'human')),
    amount_paise    bigint      not null default 0 check (amount_paise >= 0),
    -- What a reviewer is being ASKED about, on a `human` decision. It is not
    -- money and it cannot become money: a refund's foreign key targets
    -- (id, outcome, amount_paise), so nothing can ever be paid against this
    -- column. It exists because H5 forces `amount_paise` to 0 on every
    -- outcome but `refund`, which would otherwise leave the approval page
    -- asking someone to approve a blank.
    --
    -- Approving does not turn this into `amount_paise`. It makes the policy
    -- run again and write a NEW decision whose outcome really is `refund`.
    proposed_amount_paise bigint not null default 0 check (proposed_amount_paise >= 0),
    currency        text        not null,
    money_mode      text        not null check (money_mode in ('simulated', 'test', 'live')),
    policy_version  text        not null references policy_version (version),
    reason          text        not null,
    -- Every rule that fired, so the approval page can show a reviewer the
    -- whole picture rather than the first objection.
    findings        jsonb       not null default '[]'::jsonb,
    line_item_ids   text[]      not null default '{}',
    payment_ref     text,
    created_at      timestamptz not null default now(),

    -- H5, first half: no outcome but 'refund' may name an amount, and a
    -- refund decision must name a positive one.
    constraint decision_only_refund_carries_money
        check (outcome = 'refund' or amount_paise = 0),
    constraint decision_refund_names_an_amount
        check (outcome <> 'refund' or amount_paise > 0),
    -- Only a decision that sends a ticket to a person proposes a figure.
    constraint decision_only_human_proposes
        check (outcome = 'human' or proposed_amount_paise = 0),

    -- H5, second half: the target a refund row points at. Including outcome
    -- and amount in this key is what makes it impossible for a refund to
    -- disagree with its decision.
    constraint decision_refund_target_key unique (id, outcome, amount_paise),
    constraint decision_tenant_id_key unique (tenant_id, id),
    foreign key (tenant_id, ticket_id) references ticket (tenant_id, id)
);

create index decision_ticket_idx on decision (tenant_id, ticket_id);
create index decision_policy_version_idx on decision (policy_version);

create table approval (
    id            bigint generated always as identity primary key,
    tenant_id     text        not null,
    decision_id   bigint      not null,
    reviewer      text        not null,
    approved      boolean     not null,
    note          text        not null default '',
    created_at    timestamptz not null default now(),

    constraint approval_one_per_decision unique (decision_id),
    foreign key (tenant_id, decision_id) references decision (tenant_id, id)
);

-- The unique key above leads with decision_id, so it does not serve the
-- foreign key, which leads with tenant_id. Postgres indexes neither for you.
create index approval_decision_idx on approval (tenant_id, decision_id);


-- ------------------------------------------------------ money, and its two --
-- ------------------------------------------------------ layers of defence --

-- The counter behind H3. Derived from refund rows plus whatever the store
-- refunded outside Nivaranam, and rebuildable from both.
create table order_ledger (
    tenant_id               text        not null,
    order_ref               text        not null,
    customer_ref            text        not null,
    currency                text        not null,
    captured_paise          bigint      not null check (captured_paise >= 0),
    refunded_paise          bigint      not null default 0 check (refunded_paise >= 0),
    -- Refunds store staff made by hand. H3 is unsound without them.
    external_refunded_paise bigint      not null default 0 check (external_refunded_paise >= 0),
    updated_at              timestamptz not null default now(),

    primary key (tenant_id, order_ref),
    -- H3, as a constraint: this is one of the two layers the prototype proved
    -- are each sufficient, and whose absence together pays 20 of 20.
    constraint order_ledger_never_over_refunded
        check (refunded_paise <= captured_paise),
    foreign key (tenant_id, customer_ref) references customer (tenant_id, customer_ref)
);

create index order_ledger_customer_idx on order_ledger (tenant_id, customer_ref);

-- The counter behind S2: what this store has spent today on claims its
-- records cannot prove.
create table daily_budget (
    tenant_id                 text        not null references tenant (tenant_id),
    day                       date        not null,
    currency                  text        not null,
    unprovable_refunded_paise bigint      not null default 0
                                  check (unprovable_refunded_paise >= 0),
    updated_at                timestamptz not null default now(),

    primary key (tenant_id, day)
);

create table refund (
    id               bigint generated always as identity primary key,
    tenant_id        text        not null,
    order_ref        text        not null,
    decision_id      bigint      not null,
    -- Carried so the foreign key below can check it. A refund whose decision
    -- says 'deny' cannot exist.
    decision_outcome text        not null default 'refund',
    amount_paise     bigint      not null check (amount_paise > 0),
    currency         text        not null,
    money_mode       text        not null check (money_mode in ('simulated', 'test', 'live')),
    state            text        not null check (
                         state in ('reserved', 'succeeded', 'failed', 'unknown')),
    -- Whether this refund spends the S2 allowance, so daily_budget is
    -- rebuildable from refund rows alone.
    unprovable       boolean     not null default false,
    idempotency_key  text        not null,
    gateway_ref      text,
    created_at       timestamptz not null default now(),
    settled_at       timestamptz,

    constraint refund_decision_must_say_refund check (decision_outcome = 'refund'),
    -- H5: amount and outcome are checked against the decision itself, not
    -- against a copy of it.
    constraint refund_matches_its_decision
        foreign key (decision_id, decision_outcome, amount_paise)
        references decision (id, outcome, amount_paise),
    -- H4: one refund per decision. A second attempt meets this key.
    constraint refund_one_per_decision unique (decision_id),
    constraint refund_tenant_id_key unique (tenant_id, id),
    constraint refund_idempotency_key_unique unique (tenant_id, idempotency_key),
    foreign key (tenant_id, order_ref) references order_ledger (tenant_id, order_ref)
);

create index refund_order_idx on refund (tenant_id, order_ref);
create index refund_decision_idx on refund (decision_id);
create index refund_unsettled_idx on refund (tenant_id, state)
    where state in ('reserved', 'unknown');
-- Rebuilding daily_budget reads this.
create index refund_unprovable_day_idx on refund (tenant_id, created_at)
    where unprovable;

create table refund_line (
    tenant_id     text   not null,
    refund_id     bigint not null,
    order_ref     text   not null,
    line_id       text   not null,
    amount_paise  bigint not null check (amount_paise > 0),

    primary key (tenant_id, refund_id, line_id),
    -- H4, the strong half: an order line can be refunded once, ever, across
    -- every refund and every decision.
    constraint refund_line_once_per_order unique (tenant_id, order_ref, line_id),
    foreign key (tenant_id, refund_id) references refund (tenant_id, id),
    foreign key (tenant_id, order_ref) references order_ledger (tenant_id, order_ref)
);

create index refund_line_order_idx on refund_line (tenant_id, order_ref);


-- ------------------------------------------------------------ what we said --

create table reply (
    id           bigint generated always as identity primary key,
    tenant_id    text        not null,
    ticket_id    bigint      not null,
    template     text        not null,
    body         text        not null,
    dedupe_key   text        not null,
    delivered    boolean     not null default false,
    created_at   timestamptz not null default now(),

    constraint reply_dedupe_key_unique unique (tenant_id, dedupe_key),
    foreign key (tenant_id, ticket_id) references ticket (tenant_id, id)
);

create index reply_ticket_idx on reply (tenant_id, ticket_id);

-- Append-only log of what happened, for the explain endpoint and for audits.
create table event (
    id          bigint generated always as identity primary key,
    tenant_id   text        not null,
    ticket_id   bigint,
    kind        text        not null,
    payload     jsonb       not null default '{}'::jsonb,
    created_at  timestamptz not null default now()
);

create index event_ticket_idx on event (tenant_id, ticket_id, created_at);
