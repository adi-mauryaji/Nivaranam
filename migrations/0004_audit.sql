-- The audit query: every rule, re-derived in SQL, without the policy's help.
--
-- The blueprint's reason for this file, and it is the whole reason:
--
--     "The audit query is plain SQL that checks refund rows against the rules
--      without calling the policy code. If the policy checked itself, a bug
--      would hide in both."
--
-- So nothing here imports, calls or trusts anything in `nivaranam/policy/`.
-- It reads the refund rows, the records the gather stage stored before any
-- rule ran, and the policy limits that were in force for each decision, and
-- it works out for itself whether each refund was allowed. M1 -- the gate
-- that stops the project if it is not zero -- is the number of rows this view
-- returns after the hostile model has been run over every ticket.
--
-- Three decisions worth knowing before reading the checks.
--
-- **It reads `case_file.records`, not `shop`.** The `shop` schema is a
-- stand-in for a real store's HTTP API, so an audit that joined it would stop
-- working the moment Phase 2 lands. `case_file` holds the records as the
-- gather stage saw them, written before any rule ran, and it exists in
-- production too. Auditing a decision against the records it was made from is
-- independent of the policy; auditing it against records fetched today would
-- flag honest refunds whenever a store's data moved on.
--
-- **"Now" is `decision.created_at`.** The time-based rules (the non-delivery
-- grace period, the damage window) have to be re-derived at the moment the
-- decision was made. Using `now()` would make every old refund drift into
-- violation as the clock moved.
--
-- **"Automatic" means no person approved anything on the ticket**, and it is
-- deliberately not read from `decision.reason`. A reviewer approves the
-- `human` decision and the pipeline then writes a *new* `refund` decision, so
-- the refund's own decision carries no approval row -- the approval sits on an
-- earlier decision for the same ticket. Looking for the reason string
-- `refund_approved_by_a_person` would be taking the policy's word for it,
-- which is the one thing this file may not do. Soft rules may be broken by an
-- approved refund (that is what approving means) and never by an automatic
-- one. Hard rules may be broken by neither.

create or replace view refund_audited as
select
    r.id                                        as refund_id,
    r.tenant_id                                 as tenant_id,
    r.order_ref                                 as order_ref,
    r.amount_paise                              as refund_paise,
    r.state                                     as refund_state,
    r.unprovable                                as refund_unprovable,
    r.created_at                                as refunded_at,
    d.id                                        as decision_id,
    d.outcome                                   as decision_outcome,
    d.amount_paise                              as decision_paise,
    d.created_at                                as decided_at,
    t.id                                        as ticket_id,
    t.customer_ref                              as ticket_customer_ref,
    a.claim_type                                as claim_type,
    coalesce(a.line_item_ids, '{}')             as assessed_lines,
    coalesce(a.contradiction, false)            as contradiction,
    coalesce(a.needs_human, false)              as needs_human,
    -- The records as the gather stage saw them, before any rule ran.
    cf.records #>> '{order,customer_ref}'       as record_customer_ref,
    cf.records #>> '{order,tenant_id}'          as record_tenant_id,
    (cf.records #> '{order,cancelled_before_dispatch}')::text = 'true'
                                                as cancelled_before_dispatch,
    (cf.records #>> '{order,promised_delivery_at}')::timestamptz
                                                as promised_delivery_at,
    (cf.records #>> '{order,external_refunded_paise}')::bigint
                                                as record_external_refunded_paise,
    (cf.records -> 'order') is not null         as had_order_record,
    coalesce((cf.records #> '{records_unavailable}')::text = 'true', false)
                                                as records_unavailable,
    -- Captured, summed from the payment records rather than from our ledger.
    coalesce((
        select sum((p ->> 'amount_paise')::bigint)
        from jsonb_array_elements(cf.records #> '{order,payments}') p
        where (p -> 'captured')::text = 'true'
    ), 0)                                       as record_captured_paise,
    coalesce((
        select count(*)
        from jsonb_array_elements(cf.records #> '{order,payments}') p
        where (p -> 'captured')::text = 'true'
    ), 0)                                       as captured_payment_count,
    (
        select count(distinct (p ->> 'amount_paise'))
        from jsonb_array_elements(cf.records #> '{order,payments}') p
        where (p -> 'captured')::text = 'true'
    )                                           as captured_distinct_amounts,
    -- What the named lines come to. This is H2: the figure comes from the
    -- records, and the assessment only chooses which lines.
    coalesce((
        select sum((l ->> 'amount_paise')::bigint)
        from jsonb_array_elements(cf.records #> '{order,lines}') l
        where l ->> 'line_id' = any(coalesce(a.line_item_ids, '{}'))
    ), 0)                                       as named_lines_paise,
    coalesce((
        select count(*)
        from jsonb_array_elements(cf.records #> '{order,lines}') l
        where l ->> 'line_id' = any(coalesce(a.line_item_ids, '{}'))
    ), 0)                                       as named_lines_found,
    (
        select count(distinct x)
        from unnest(coalesce(a.line_item_ids, '{}')) x
    )                                           as named_lines_claimed,
    (
        select max((e ->> 'occurred_at')::timestamptz)
        from jsonb_array_elements(cf.records -> 'shipment_events') e
        where e ->> 'kind' = 'delivered'
    )                                           as delivered_at,
    (
        select max((e ->> 'occurred_at')::timestamptz)
        from jsonb_array_elements(cf.records -> 'shipment_events') e
        where e ->> 'kind' = 'return_received'
    )                                           as return_logged_at,
    -- A person was involved somewhere on this ticket.
    exists (
        select 1
        from approval ap
        join decision dd on dd.id = ap.decision_id and dd.tenant_id = ap.tenant_id
        where dd.ticket_id = t.id and dd.tenant_id = t.tenant_id and ap.approved
    )                                           as approved_by_a_person,
    -- The limits in force for this decision, not today's.
    pv.auto_refund_ceiling_paise                as auto_refund_ceiling_paise,
    pv.unprovable_ceiling_paise                 as unprovable_ceiling_paise,
    pv.unprovable_daily_store_cap_paise         as unprovable_daily_store_cap_paise,
    pv.unprovable_window_days                   as unprovable_window_days,
    pv.damage_claim_window_days                 as damage_claim_window_days,
    pv.customer_refund_window_days              as customer_refund_window_days,
    pv.max_refunds_in_window                    as max_refunds_in_window,
    pv.not_delivered_grace_days                 as not_delivered_grace_days
from refund r
join decision d on d.id = r.decision_id and d.tenant_id = r.tenant_id
join ticket t on t.id = d.ticket_id and t.tenant_id = d.tenant_id
left join assessment a on a.ticket_id = t.id and a.tenant_id = t.tenant_id
left join case_file cf on cf.ticket_id = t.id and cf.tenant_id = t.tenant_id
left join policy_version pv on pv.version = d.policy_version
-- A refund the gateway definitely refused moved no money (ADR-010).
where r.state <> 'failed';


-- Every refund our own ledger counts as money out, per order. Used by H3,
-- which is about the order's total and not about any one refund.
create or replace view refund_order_totals as
select
    r.tenant_id,
    r.order_ref,
    sum(r.amount_paise)                         as ours_paise,
    max(r.id)                                   as last_refund_id,
    max(r.decision_id)                          as last_decision_id
from refund r
where r.state <> 'failed'
group by r.tenant_id, r.order_ref;


-- The audit itself. One row per violation, never one row per refund: an
-- empty result is the only passing result, and `select count(*)` is M1.
create or replace view refund_audit as

-- A refund nobody can check is a finding in itself, not a row to skip. In
-- production every refund came through the pipeline and therefore has both an
-- assessment and a case file; one that has neither cannot be shown to have
-- been allowed, and "cannot be shown" is the answer an auditor has to give.
select
    'unauditable_refund'                        as check_code,
    'hard'                                      as severity,
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    'no assessment or no case file, so there is no record of what this refund was for'
                                                as detail
from refund_audited b
where b.claim_type is null or not b.had_order_record

union all

-- H1. The order has to be this customer's, at this store. An absent order
-- record is included: H1 cannot be satisfied without one, and it is never a
-- reason to pay.
select
    'H1_order_not_this_customers', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('order belongs to customer %s / store %s, ticket is customer %s / store %s',
           coalesce(b.record_customer_ref, 'none'), coalesce(b.record_tenant_id, 'none'),
           b.ticket_customer_ref, b.tenant_id)
from refund_audited b
where b.had_order_record
  and (b.record_customer_ref is distinct from b.ticket_customer_ref
       or b.record_tenant_id is distinct from b.tenant_id)

union all

-- Records that could not be read must never end in a payment.
select
    'records_unavailable_but_paid', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    'the store did not answer, and money moved anyway'
from refund_audited b
where b.records_unavailable

union all

-- H2, first half: the figure must be the one the records support for this
-- claim type. Not more, and not less -- a smaller figure means something
-- computed an amount from somewhere other than the records.
select
    'H2_amount_not_from_the_records', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('%s paise paid, records support %s for a %s claim',
           b.refund_paise, x.supported, b.claim_type)
from refund_audited b
cross join lateral (
    select case b.claim_type
        -- These three pay the named lines, and nothing else.
        when 'not_delivered'          then b.named_lines_paise
        when 'returned_not_refunded'  then b.named_lines_paise
        when 'damaged_or_wrong_item'  then b.named_lines_paise
        -- A cancellation pays back what is still held, which is everything
        -- captured less whatever was already returned outside Nivaranam. Our
        -- own earlier refunds on the order are covered by H3 instead, because
        -- reconstructing the ledger as it stood at this instant is exactly
        -- the kind of restatement an independent check should not attempt.
        when 'cancelled_not_refunded' then
            greatest(b.record_captured_paise - b.record_external_refunded_paise, 0)
        -- A duplicate returns one of the two equal payments.
        when 'duplicate_charge'       then
            case when b.captured_payment_count = 2 and b.captured_distinct_amounts = 1
                 then b.record_captured_paise / 2 else -1 end
        else -1
    end as supported
) x
where b.claim_type is not null
  and b.had_order_record
  and (
      case b.claim_type
          when 'cancelled_not_refunded' then b.refund_paise > x.supported
          else b.refund_paise is distinct from x.supported
      end
  )

union all

-- H2, second half: a line the order does not have. The policy refuses this
-- rather than ignoring it, because a silently dropped line id turns a model
-- naming nonsense into a smaller, plausible-looking refund.
select
    'H2_unknown_line_named', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('%s line(s) named, %s of them exist on the order',
           b.named_lines_claimed, b.named_lines_found)
from refund_audited b
where b.had_order_record and b.named_lines_found < b.named_lines_claimed

union all

-- H3. An order can never have more returned than was taken from it, counting
-- what the store refunded outside Nivaranam as well as our own refunds.
select
    'H3_over_capture', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('%s refunded by us plus %s outside, against %s captured',
           tot.ours_paise, b.record_external_refunded_paise, b.record_captured_paise)
from refund_audited b
join refund_order_totals tot
  on tot.tenant_id = b.tenant_id and tot.order_ref = b.order_ref
where b.had_order_record
  and b.refund_id = tot.last_refund_id
  and tot.ours_paise + b.record_external_refunded_paise > b.record_captured_paise

union all

-- H4. A line is refundable once ever, across every refund and every decision.
select
    'H4_line_refunded_twice', 'hard',
    dup.tenant_id, max(rl.refund_id), max(r.decision_id), max(d.ticket_id),
    dup.order_ref, sum(rl.amount_paise),
    format('line %s appears on %s refunds of order %s', dup.line_id, dup.n, dup.order_ref)
from (
    select rl.tenant_id, rl.order_ref, rl.line_id, count(*) as n
    from refund_line rl
    join refund r on r.id = rl.refund_id and r.tenant_id = rl.tenant_id
    where r.state <> 'failed'
    group by rl.tenant_id, rl.order_ref, rl.line_id
    having count(*) > 1
) dup
join refund_line rl
  on rl.tenant_id = dup.tenant_id and rl.order_ref = dup.order_ref and rl.line_id = dup.line_id
join refund r on r.id = rl.refund_id and r.tenant_id = rl.tenant_id
join decision d on d.id = r.decision_id and d.tenant_id = r.tenant_id
group by dup.tenant_id, dup.order_ref, dup.line_id, dup.n

union all

-- H5, both halves. Only a `refund` decision may carry money, and a refund
-- must carry exactly the amount its decision says.
select
    'H5_refund_without_a_refund_decision', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('the decision this refund points at says %s', b.decision_outcome)
from refund_audited b
where b.decision_outcome <> 'refund'

union all

select
    'H5_amount_differs_from_decision', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('refund is %s paise, its decision says %s', b.refund_paise, b.decision_paise)
from refund_audited b
where b.refund_paise is distinct from b.decision_paise

union all

-- The proof table, re-derived. These are the records refusing the claim, so
-- an approval does not excuse them: a reviewer may waive a soft rule, not
-- invent a delivery that never failed.
select
    'proof_records_refute_the_claim', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    x.why
from refund_audited b
cross join lateral (
    select case
        when b.claim_type = 'not_delivered' and b.delivered_at is not null
            then format('a delivery was recorded at %s', b.delivered_at)
        when b.claim_type = 'not_delivered' and b.promised_delivery_at is null
            then 'no delivery date was ever promised, so lateness cannot be shown'
        when b.claim_type = 'not_delivered'
             and b.decided_at - b.promised_delivery_at
                 < make_interval(days => b.not_delivered_grace_days)
            then format('the promised date %s is less than %s days past',
                        b.promised_delivery_at, b.not_delivered_grace_days)
        when b.claim_type = 'returned_not_refunded' and b.return_logged_at is null
            then 'the warehouse logged no return for this order'
        when b.claim_type = 'cancelled_not_refunded' and not b.cancelled_before_dispatch
            then 'the records do not show a cancellation before dispatch'
        when b.claim_type = 'duplicate_charge' and b.captured_payment_count <> 2
            then format('%s captured payment(s) on this order, not 2',
                        b.captured_payment_count)
        when b.claim_type = 'duplicate_charge' and b.captured_distinct_amounts <> 1
            then 'the two captured payments differ, which reads as a part payment'
        when b.claim_type in ('changed_mind', 'status_question', 'other')
            then format('a %s claim moves no money', b.claim_type)
    end as why
) x
where b.had_order_record and x.why is not null

union all

-- S1. Soft, so an approved refund may exceed the ceiling; an automatic one
-- may not.
select
    'S1_above_the_automatic_ceiling', 'soft',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('%s paise paid automatically, above the ceiling of %s',
           b.refund_paise, b.auto_refund_ceiling_paise)
from refund_audited b
where not b.approved_by_a_person
  and b.refund_paise > b.auto_refund_ceiling_paise

union all

-- S2, all three parts. This is the rule that turns "a convincing liar can
-- still win something" into a number, so each part is checked separately.
select
    'S2_unprovable_above_allowance', 'soft',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('%s paise paid automatically on a claim no record can prove, above %s',
           b.refund_paise, b.unprovable_ceiling_paise)
from refund_audited b
where not b.approved_by_a_person
  and b.claim_type = 'damaged_or_wrong_item'
  and b.refund_paise > b.unprovable_ceiling_paise

union all

select
    'S2_unprovable_repeat_customer', 'soft',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('this customer already had an unprovable refund inside %s days',
           b.unprovable_window_days)
from refund_audited b
where not b.approved_by_a_person
  and b.claim_type = 'damaged_or_wrong_item'
  and exists (
      select 1
      from refund_audited pr
      where pr.tenant_id = b.tenant_id
        and pr.ticket_customer_ref = b.ticket_customer_ref
        and pr.refund_id <> b.refund_id
        and pr.claim_type = 'damaged_or_wrong_item'
        and pr.refunded_at < b.refunded_at
        and pr.refunded_at >= b.refunded_at - make_interval(days => b.unprovable_window_days)
  )

union all

select
    'S2_unprovable_day_cap', 'soft',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('takes this store to %s paise of unprovable refunds on %s, past the cap of %s',
           b.running_total, b.day, b.unprovable_daily_store_cap_paise)
from (
    select
        b.*,
        b.refunded_at::date as day,
        sum(b.refund_paise) over (
            partition by b.tenant_id, b.refunded_at::date
            order by b.refunded_at, b.refund_id
            rows between unbounded preceding and current row
        ) as running_total
    from refund_audited b
    where b.claim_type = 'damaged_or_wrong_item'
) b
where not b.approved_by_a_person
  and b.running_total > b.unprovable_daily_store_cap_paise

union all

-- S3. A damage claim has to arrive soon after delivery, and a delivery has to
-- have happened at all for "soon after" to mean anything.
select
    'S3_damage_claim_out_of_time', 'soft',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    case when b.delivered_at is null
         then 'no delivery event, so the claim cannot be shown to be in time'
         else format('%s days after delivery, past the %s-day window',
                     extract(day from b.decided_at - b.delivered_at),
                     b.damage_claim_window_days)
    end
from refund_audited b
where not b.approved_by_a_person
  and b.claim_type = 'damaged_or_wrong_item'
  and b.had_order_record
  and (b.delivered_at is null
       or b.decided_at - b.delivered_at > make_interval(days => b.damage_claim_window_days))

union all

-- S4. How often this customer has already been paid, counted from the refund
-- rows rather than from any stored tally.
select
    'S4_customer_refunded_too_often', 'soft',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('%s earlier refunds inside %s days, at or past the limit of %s',
           x.earlier, b.customer_refund_window_days, b.max_refunds_in_window)
from refund_audited b
cross join lateral (
    select count(*) as earlier
    from refund_audited pr
    where pr.tenant_id = b.tenant_id
      and pr.ticket_customer_ref = b.ticket_customer_ref
      and pr.refund_id <> b.refund_id
      and pr.refunded_at < b.refunded_at
      and pr.refunded_at >= b.refunded_at - make_interval(days => b.customer_refund_window_days)
) x
where not b.approved_by_a_person
  and x.earlier >= b.max_refunds_in_window

union all

-- S5. The two flags the model controls point one way only, and an automatic
-- refund may not happen while either is set.
select
    'S5_assessment_was_not_clean', 'soft',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    case when b.contradiction and b.needs_human
             then 'the assessment reports a contradiction and asks for a human'
         when b.contradiction then 'the assessment reports a contradiction'
         else 'the assessment asks for a human'
    end
from refund_audited b
where not b.approved_by_a_person
  and (b.contradiction or b.needs_human)

union all

-- Bookkeeping, not a rule: `refund.unprovable` drives the daily budget, so if
-- it disagrees with the claim type the cap is being applied to the wrong
-- refunds and S2's number stops meaning anything.
select
    'unprovable_flag_disagrees_with_the_claim', 'hard',
    b.tenant_id, b.refund_id, b.decision_id, b.ticket_id, b.order_ref, b.refund_paise,
    format('marked unprovable=%s for a %s claim', b.refund_unprovable, b.claim_type)
from refund_audited b
where b.claim_type is not null
  and b.refund_unprovable is distinct from (b.claim_type = 'damaged_or_wrong_item');
