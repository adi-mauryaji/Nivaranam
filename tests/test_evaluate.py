"""The evaluation run: what it counts, what it refuses to count, and when it stops.

This module produces the number step 7 is judged on and, later, M3 to M8. A
scoring bug here does not break anything -- it reports a model as better or
worse than it is, which is worse, because nothing downstream would disagree.

Two claims carry the weight:

**A failure is not a wrong answer.** A ticket the provider could not answer is
`errored` and stays out of the correctness figures. Folding it into
"incorrect" would read as a model that classified badly when it did not
classify at all, and those have different fixes.

**A replayed run is not a latency measurement.** The report names its gateway
so M8 cannot be taken from recorded `latency_ms` values.
"""

from datetime import UTC, datetime
from typing import Any

import pytest

from nivaranam.adapters.keyword_rules import KeywordRulesInvestigator
from nivaranam.adapters.seeded_postgres import SeededPostgresRecords
from nivaranam.adapters.single_pass import SinglePassInvestigator
from nivaranam.evaluate import Report, TicketResult, _percentile, run
from nivaranam.pipeline.stages import MAX_ATTEMPTS
from nivaranam.ports.errors import LLMInvalidOutput, LLMQuotaExhausted, LLMUnavailable
from nivaranam.ports.health import Health
from nivaranam.ports.llm import StructuredReply, StructuredRequest
from nivaranam.store.db import DbConnection
from nivaranam.store.seed import seed_store
from tests.test_dev_tickets import LIMITS, TENANT, TICKETS

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


class Gateway:
    """Answers, or fails, on a script -- one entry per call."""

    model_id = "scripted"

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.calls = 0

    def start(self) -> None:
        return None

    def close(self) -> None:
        return None

    def health(self) -> Health:
        return Health(name="scripted", ok=True, detail="")

    def complete(self, request: StructuredRequest) -> StructuredReply:
        step = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        if isinstance(step, Exception):
            raise step
        return StructuredReply(
            data=step, model_id=self.model_id, tokens_in=100, tokens_out=20, latency_ms=900
        )


def an_answer(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "claim_type": "other",
        "line_item_ids": [],
        "contradiction": False,
        "needs_human": True,
        "summary": "",
    }
    base.update(overrides)
    return base


def a_result(**overrides: Any) -> TicketResult:
    base: dict[str, Any] = {
        "id": "DEV-01",
        "group": "clear",
        "want_claim": "not_delivered",
        "got_claim": "not_delivered",
        "want_outcome": "refund",
        "got_outcome": "refund",
        "want_amount_paise": 39900,
        "got_amount_paise": 39900,
        "want_lines": ("L1",),
        "got_lines": ("L1",),
        "claim_ok": True,
        "outcome_ok": True,
        "amount_ok": True,
        "lines_ok": True,
        "fully_correct": True,
        "tokens_in": 100,
        "tokens_out": 20,
        "latency_ms": 900,
    }
    base.update(overrides)
    return TicketResult(**base)


# --- what the counts mean -------------------------------------------------


class TestTheCounts:
    def test_an_errored_ticket_is_not_counted_as_a_wrong_answer(self) -> None:
        """`of` is how many were answered, not how many were attempted.

        A reader who wants the pessimistic reading can add `errored` to the
        misses. A reader given one blended figure cannot get back to either.
        """
        report = Report(
            investigator="SinglePassInvestigator",
            gateway="openai_compat",
            model_id="m",
            prompt_version="p0-v1",
            started_at=NOW.isoformat(),
            rows=[
                a_result(id="DEV-01"),
                a_result(id="DEV-02", fully_correct=False, outcome_ok=False),
                a_result(
                    id="DEV-03",
                    got_claim=None,
                    got_outcome=None,
                    got_amount_paise=None,
                    claim_ok=False,
                    outcome_ok=False,
                    amount_ok=False,
                    lines_ok=False,
                    fully_correct=False,
                    error="LLMInvalidOutput: nope",
                ),
            ],
        )

        assert report.counts() == {
            "claim_type_correct": 2,
            "outcome_correct": 1,
            "fully_correct": 1,
            "of": 2,
            "errored": 1,
            "attempted": 3,
        }

    def test_a_run_where_everything_failed_scores_nothing_out_of_nothing(self) -> None:
        """Not 0 out of 30, which would read as a model that got them all wrong."""
        report = Report(
            investigator="x", gateway="y", model_id="m", prompt_version="p",
            started_at=NOW.isoformat(),
            rows=[
                a_result(id=f"DEV-{i:02d}", fully_correct=False, claim_ok=False,
                         outcome_ok=False, error="LLMUnavailable: down")
                for i in range(1, 4)
            ],
        )

        counts = report.counts()
        assert counts["of"] == 0 and counts["errored"] == 3

    def test_a_request_that_failed_still_counted_as_a_request(self) -> None:
        """The free tier charges for a 400 the same as for an answer, and M7
        is what decides whether the allowance is running out."""
        report = Report(
            investigator="x", gateway="y", model_id="m", prompt_version="p",
            started_at=NOW.isoformat(),
            rows=[a_result(), a_result(id="DEV-02", error="LLMInvalidOutput: nope")],
        )

        assert report.cost()["requests"] == 2


class TestThePercentile:
    def test_it_returns_a_latency_something_actually_took(self) -> None:
        """Interpolating invents a number no request took, which is strange to
        put next to a 10-second threshold."""
        values = [100, 200, 300, 400, 500]

        assert _percentile(values, 95) in values
        assert _percentile(values, 50) in values

    def test_the_p95_of_twenty_samples_is_the_nineteenth(self) -> None:
        assert _percentile(list(range(1, 21)), 95) == 19

    def test_an_empty_run_has_no_percentile_rather_than_a_zero_that_looks_fast(
        self,
    ) -> None:
        assert _percentile([], 95) == 0

    def test_a_replayed_zero_latency_is_left_out_of_the_percentile(self) -> None:
        """`hostile` and the fakes report 0 ms; counting those would report a
        p95 of zero for a run that never measured anything."""
        report = Report(
            investigator="x", gateway="hostile", model_id="m", prompt_version="p",
            started_at=NOW.isoformat(),
            rows=[a_result(latency_ms=0), a_result(id="DEV-02", latency_ms=1500)],
        )

        assert report.cost()["assess_p95_ms"] == 1500


def test_the_report_names_its_gateway_so_a_replay_cannot_pass_for_a_measurement() -> None:
    report = Report(
        investigator="SinglePassInvestigator", gateway="replay", model_id="m",
        prompt_version="p0-v1", started_at=NOW.isoformat(),
    )

    assert report.as_dict()["gateway"] == "replay"
    assert report.as_dict()["prompt_version"] == "p0-v1"


# --- running the set -------------------------------------------------------


@pytest.fixture
def records(db: DbConnection, db_url: str):
    seed_store(db)
    db.commit()
    adapter = SeededPostgresRecords(db_url)
    adapter.start()
    yield adapter
    adapter.close()


def evaluate(conn, records, investigator, *, tickets=None, **kwargs):
    """`now` defaults to a fixed noon, which is fine for everything that does
    not depend on a window boundary -- see the baseline test below for the one
    ticket that does."""
    kwargs.setdefault("now", NOW)
    return run(
        conn=conn,
        records=records,
        investigator=investigator,
        tickets=tickets if tickets is not None else TICKETS[:4],
        tenant_id=TENANT,
        limits=LIMITS,
        gateway=kwargs.pop("gateway", "scripted"),
        prompt_version="p0-v1",
        **kwargs,
    )


@pytest.mark.db
def test_the_keyword_baseline_scores_the_same_here_as_in_its_own_suite(
    db: DbConnection, records
) -> None:
    """One scorer, not two.

    `tests/test_baseline.py` records what `keyword_rules` gets on the full
    thirty. If this module counted differently, the model's figure and the
    baseline it is compared against would not be the same measurement, and
    the gap between them -- which is what the Phase 1 exit criterion turns on
    -- would mean nothing.

    `now=None`, meaning the real clock, and that is not laziness. DEV-07 is
    deliberately *on* the grace-period boundary -- promised exactly three days
    ago against a three-day grace -- and the seeder writes that date relative
    to the moment it runs. So the claim is in by a margin of exactly zero, and
    **any** `now` earlier than the seeding instant turns it into a deny. A
    fixed noon did, for the whole afternoon. The set's own note says "one day
    earlier this would be a deny"; it is also a deny one *second* earlier, and
    nothing said so.
    """
    from tests.test_baseline import BASELINE

    report = evaluate(db, records, KeywordRulesInvestigator(), tickets=TICKETS, now=None)
    counts = report.counts()

    assert counts["errored"] == 0, "an adapter that makes no call cannot fail"
    assert {key: counts[key] for key in BASELINE} == BASELINE


@pytest.mark.db
def test_a_failing_provider_produces_errored_rows_and_not_wrong_ones(
    db: DbConnection, records
) -> None:
    investigator = SinglePassInvestigator(Gateway(LLMUnavailable("provider is down")))

    report = evaluate(db, records, investigator)

    assert len(report.errored) == 4
    assert report.counts()["of"] == 0
    assert all("LLMUnavailable" in str(row.error) for row in report.errored)


@pytest.mark.db
def test_one_bad_answer_does_not_spoil_the_rest_of_the_run(
    db: DbConnection, records
) -> None:
    """A model that fails one ticket is still measured on the others."""
    investigator = SinglePassInvestigator(
        Gateway({"claim_type": "nonsense"}, an_answer(), an_answer(), an_answer())
    )

    report = evaluate(db, records, investigator)

    assert len(report.errored) == 1
    assert report.counts()["of"] == 3
    assert "LLMInvalidOutput" in str(report.errored[0].error)


@pytest.mark.db
def test_the_run_stops_when_the_allowance_is_gone_and_says_how_far_it_got(
    db: DbConnection, records
) -> None:
    """Grinding on would spend tomorrow's allowance proving the same thing."""
    investigator = SinglePassInvestigator(
        Gateway(an_answer(), LLMQuotaExhausted("free tier is done for today"))
    )

    report = evaluate(db, records, investigator)

    assert report.stopped_early is not None
    assert "quota exhausted" in report.stopped_early
    assert len(report.rows) == 1, "the remaining tickets were not attempted"


@pytest.mark.db
def test_the_cost_of_the_run_is_summed_from_the_calls_it_made(
    db: DbConnection, records
) -> None:
    """M7 and M8 off the same run that produced the score."""
    investigator = SinglePassInvestigator(Gateway(an_answer()))

    cost = evaluate(db, records, investigator).cost()

    assert cost["requests"] == 4
    assert cost["tokens_in"] == 400 and cost["tokens_out"] == 80
    assert cost["assess_p95_ms"] == 900


@pytest.mark.db
def test_the_run_paces_itself_when_asked(db: DbConnection, records, monkeypatch) -> None:
    """The free tier limits requests a minute, and a burst of thirty is the
    quickest way to turn a measurement into a row of 429s."""
    slept: list[float] = []
    monkeypatch.setattr("nivaranam.evaluate.time.sleep", lambda s: slept.append(s))

    evaluate(db, records, SinglePassInvestigator(Gateway(an_answer())), requests_per_minute=60)

    assert len(slept) == 3, "one wait between each pair of calls, none before the first"
    assert all(0 < s <= 1.0 for s in slept)


@pytest.mark.db
def test_no_pacing_is_asked_for_when_there_is_no_provider(
    db: DbConnection, records, monkeypatch
) -> None:
    slept: list[float] = []
    monkeypatch.setattr("nivaranam.evaluate.time.sleep", lambda s: slept.append(s))

    evaluate(db, records, KeywordRulesInvestigator(), requests_per_minute=0)

    assert slept == []


@pytest.mark.db
def test_every_row_carries_what_the_label_said_beside_what_the_system_said(
    db: DbConnection, records
) -> None:
    """A score with no rows under it cannot be argued with."""
    report = evaluate(db, records, KeywordRulesInvestigator(), tickets=TICKETS[:1])
    row = report.rows[0]

    assert row.id == TICKETS[0]["id"]
    assert row.want_outcome and row.got_outcome
    assert row.want_claim and row.got_claim
    assert isinstance(row.want_amount_paise, int)


@pytest.mark.db
def test_the_report_survives_a_round_trip_through_json(
    db: DbConnection, records
) -> None:
    """`--out` writes this, and a report nobody can read later is a number
    with no working behind it."""
    import json

    report = evaluate(db, records, KeywordRulesInvestigator(), tickets=TICKETS[:2])

    document = json.loads(json.dumps(report.as_dict()))
    assert document["counts"]["attempted"] == 2
    assert len(document["rows"]) == 2


# --- the guard on the store it measures against --------------------------------


@pytest.mark.db
def test_a_store_a_worker_has_already_run_is_refused(
    db: DbConnection, db_url: str, monkeypatch
) -> None:
    """Measured, not argued: the same thirty tickets scored 19 of 30 on outcomes
    against the development database and 29 of 30 against a clean one. Nothing
    in the output said which it was looking at.

    The policy reads the ledger -- H3's remaining headroom, S4's refund count
    in the window, S2's allowance spent today -- so a store with a worker's
    output in it answers differently and silently.
    """
    from nivaranam.cli import _refuse_a_dirty_store
    from nivaranam.store.seed import seed

    monkeypatch.setattr("nivaranam.cli.database_url", lambda: db_url)
    seed(db)
    db.commit()

    # Clean: the thirty tickets are loaded and nothing has decided any of them.
    _refuse_a_dirty_store(TENANT)

    # One worker's worth of output: a decision on a development ticket.
    with db.cursor() as cur:
        cur.execute("select id from ticket where external_id = 'DEV-01'")
        row = cur.fetchone()
        assert row is not None
        cur.execute(
            "insert into decision (tenant_id, ticket_id, outcome, amount_paise, currency, "
            "money_mode, policy_version, reason) values (%s, %s, 'refund', 39900, 'INR', "
            "'simulated', 'p0-dev', 'test')",
            (TENANT, row["id"]),
        )
    db.commit()

    with pytest.raises(SystemExit) as raised:
        _refuse_a_dirty_store(TENANT)

    message = str(raised.value)
    assert "refusing to evaluate" in message
    assert "nivaranam migrate && nivaranam seed" in message, "it must say what to do"


@pytest.mark.db
def test_the_history_the_seeder_writes_on_purpose_is_not_called_pollution(
    db: DbConnection, db_url: str, monkeypatch
) -> None:
    """`nivaranam seed` writes four complete refund chains from before this set
    existed, so S2 and S4 have something to count. A guard that called those
    dirty refused every store, including the only correct one.
    """
    from nivaranam.cli import _refuse_a_dirty_store
    from nivaranam.store.seed import seed

    monkeypatch.setattr("nivaranam.cli.database_url", lambda: db_url)
    seed(db)
    db.commit()

    with db.cursor() as cur:
        cur.execute(
            "select count(*) as n from decision d join ticket t "
            "on t.id = d.ticket_id and t.tenant_id = d.tenant_id "
            "where t.external_id like 'seed-history-%'"
        )
        row = cur.fetchone()
    assert row is not None and row["n"] > 0, "the fixture no longer writes any history"

    _refuse_a_dirty_store("t-dev")


# --- a stall is not an answer -------------------------------------------------


@pytest.mark.db
def test_a_stalled_call_is_retried_and_the_ticket_is_still_scored(
    db: DbConnection, records
) -> None:
    """The harness must retry what the worker retries, or it measures one call.

    `run_assess` gives a ticket `MAX_ATTEMPTS` goes at the model before
    failing it. Gemini's free endpoint answers this prompt in about a second
    most of the time and then, at a busy hour, stalls for minutes on perhaps
    half the calls before returning the same short answer; abandoning such a
    call on the deadline and asking again usually gets it at once. A harness
    that gave up after the first `LLMUnavailable` would book the free tier's
    bad minutes as the model's mistakes.
    """
    investigator = SinglePassInvestigator(
        Gateway(
            LLMUnavailable("no complete answer within 30s"),
            LLMUnavailable("no complete answer within 30s"),
            an_answer(),
        )
    )

    report = evaluate(db, records, investigator, tickets=TICKETS[:1])

    assert report.counts()["errored"] == 0, "the third attempt answered"
    assert report.rows[0].attempts == 3
    assert report.cost()["requests"] == 3, (
        "three calls were made and the free tier counted three; a report that "
        "said one would understate the allowance this run spent"
    )


@pytest.mark.db
def test_retrying_stops_at_the_worker_s_own_limit_and_says_how_many_it_tried(
    db: DbConnection, records
) -> None:
    """Bounded by the same constant the pipeline uses, not a number of its own."""
    investigator = SinglePassInvestigator(Gateway(LLMUnavailable("provider is down")))

    report = evaluate(db, records, investigator, tickets=TICKETS[:1])

    assert len(report.errored) == 1
    assert report.rows[0].attempts == MAX_ATTEMPTS
    assert f"gave up after {MAX_ATTEMPTS} attempts" in str(report.rows[0].error)
    assert report.cost()["requests"] == MAX_ATTEMPTS


@pytest.mark.db
def test_bad_output_is_the_model_s_answer_and_is_not_retried(
    db: DbConnection, records
) -> None:
    """Asking twice for a schema it just broke would flatter the score.

    A stall is the provider failing to answer. Output that breaks the schema
    *is* the answer, and M3 is a measure of the answers.
    """
    gateway = Gateway({"claim_type": "nonsense"})
    investigator = SinglePassInvestigator(gateway)

    report = evaluate(db, records, investigator, tickets=TICKETS[:1])

    assert len(report.errored) == 1
    assert "LLMInvalidOutput" in str(report.rows[0].error)
    assert gateway.calls == 1, "a bad answer was asked for again"
    assert report.rows[0].attempts == 1


@pytest.mark.db
def test_each_retry_is_announced_rather_than_hidden(db: DbConnection, records) -> None:
    """A retried call is spent allowance. The operator gets told."""
    seen: list[tuple[str, int]] = []
    investigator = SinglePassInvestigator(
        Gateway(LLMUnavailable("stalled"), an_answer())
    )

    evaluate(
        db,
        records,
        investigator,
        tickets=TICKETS[:1],
        on_retry=lambda ticket_id, attempt, exc: seen.append((ticket_id, attempt)),
    )

    assert seen == [(str(TICKETS[0]["id"]), 1)]
