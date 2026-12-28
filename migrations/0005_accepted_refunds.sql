-- A refund the gateway took and has not finished.
--
-- `RefundGateway` has declared four statuses since the first line of
-- `ports/refunds.py`: accepted, settled, rejected, unknown. The pipeline has
-- only ever honoured three. `accepted` was mapped onto `succeeded` next to
-- `settled`, the stage returned `done`, and the customer was told "we have
-- refunded" on the strength of a gateway that had said no such thing.
--
-- Nothing surfaced it, because no adapter could produce it. `ledger_simulator`
-- settles or forces a timeout; `in_memory` settles. A provisional acceptance
-- that later turns into a failure had no way of reaching the pipeline, so the
-- collapse was invisible rather than harmless.
--
-- Razorpay makes it reachable and, for accounts onboarded on or after
-- 28 April 2026, makes it the default: a refund is created `pending` and
-- moves to `processed` or `failed` afterwards, asynchronously. So the state
-- the port always had now needs a row to live in.
--
-- Money is out in this state. It sits with `reserved` and `unknown`, not with
-- `succeeded`: the point of the distinction is what may be *said*, not what
-- has been *spent*.

alter table refund drop constraint refund_state_check;

alter table refund add constraint refund_state_check check (
    state in ('reserved', 'accepted', 'succeeded', 'failed', 'unknown')
);

-- **Which payment the money went back to.** The settler has to ask the
-- gateway `lookup(payment_ref, idempotency_key)`, and it must ask about the
-- same payment the refund was sent against. Re-deriving it from the order's
-- records would be a second chance to pick a different one, and a `lookup`
-- against the wrong payment answers `None` -- which the stage reads as "this
-- refund never happened" and sends it again. So the refund records it.
--
-- Nullable, because rows written before this migration do not have it. The
-- settler skips those rather than guessing; there are none outside a
-- development database, and guessing is the failure mode above.
alter table refund add column payment_ref text;

comment on column refund.payment_ref is
    'The payment this refund was sent against. Recorded rather than re-derived '
    'so a later lookup asks about the same payment (ADR-061).';

-- The settler's query. `reserved` and `unknown` were already here because
-- they are the two states a crashed worker leaves behind; `accepted` joins
-- them because it is the third kind of refund whose story is not over.
drop index refund_unsettled_idx;

create index refund_unsettled_idx on refund (tenant_id, state)
    where state in ('reserved', 'accepted', 'unknown');

-- `settled_at` is set when the gateway's answer was recorded, which for an
-- accepted refund is not when it settled. This is the column that says when
-- the gateway last had something to tell us, so the settler can leave the
-- newest ones alone and not ask about a refund created four seconds ago.
comment on column refund.settled_at is
    'When the gateway last answered about this refund. For state = accepted '
    'that is the acceptance, not the settlement.';

-- The simulator learns to accept, so the whole path above is testable with
-- no provider, no key and no network. `gateway.refunds.status` already
-- allowed 'accepted'; only the forced-behaviour list did not, which is why
-- nothing could ever ask the simulator for it.
alter table gateway.behaviour drop constraint behaviour_mode_check;

alter table gateway.behaviour add constraint behaviour_mode_check check (
    mode in ('settle', 'accept', 'timeout', 'reject')
);
