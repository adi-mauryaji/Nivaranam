-- The decision says whether the records could prove the claim.
--
-- `refund.unprovable` is the column S2's daily allowance is counted from:
-- `store/rebuild.py` recomputes `daily_budget.unprovable_refunded_paise` out
-- of these rows, and `decide` reads that counter back when it asks whether
-- the store has allowance left. The refund stage used to set the flag with
--
--     unprovable = (decision.reason == 'refund_unprovable_allowance')
--
-- which is the reason an *automatic* unprovable refund carries. A refund a
-- person approved carries `refund_approved_by_a_person` instead, so every
-- approved damaged-item claim was written `unprovable = false` -- paid out of
-- the allowance and never counted against it. A reviewer waiving the cap once
-- left the whole cap still spendable by the policy, which is the opposite of
-- what S2 is for. The audit caught it (`unprovable_flag_disagrees_with_the
-- _claim`); nothing else could, because `rebuild` recomputes the counter from
-- the same wrong flag and finds it consistent.
--
-- The flag belongs to the decision, not to a string describing how the
-- decision was reached. Everything else a refund row copies -- the amount,
-- the currency, the lines, the payment -- comes from the decision it is paid
-- against; this now does too.
--
-- It describes the CLAIM, not the money: a `human` or `deny` decision about a
-- damaged item is also unprovable, and carrying it there is what lets
-- `/explain` say so without re-deriving it.
alter table decision
    add column unprovable boolean not null default false;

comment on column decision.unprovable is
    'The records could not establish this claim (ProofStatus.UNPROVABLE). '
    'Only damaged_or_wrong_item reaches that status today. The refund written '
    'against this decision copies the flag, and S2''s daily allowance is '
    'counted from those refund rows.';

-- Existing rows get what the old code would have written, which is right for
-- every automatic refund. Human-approved unprovable refunds stay as they
-- were: their `refund` rows are already written and already miscounted, and
-- rewriting money-adjacent history to quieten an audit is not a repair. The
-- audit goes on reporting them, which is what it is for.
update decision set unprovable = true where reason = 'refund_unprovable_allowance';
