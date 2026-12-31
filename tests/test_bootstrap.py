"""The composition root: what it resolves, and what it refuses.

Every refusal here is a pairing whose parts are individually fine and whose
combination loses money or leaks data. They are tested one at a time because
each is a separate claim, and because a refusal that stopped working would
not fail anything else -- the system would simply start, and be wrong.
"""

from pathlib import Path

import pytest

from nivaranam.bootstrap import (
    NEEDS_A_MODEL,
    StartupRefused,
    mask,
    refuse_bad_combinations,
    resolve,
)
from nivaranam.ports.refunds import MoneyMode
from nivaranam.store.tickets import LEASE_SECONDS


@pytest.fixture(autouse=True)
def _no_key_in_the_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment this module resolves against is stated, not inherited.

    `resolve` falls back to `NIVARANAM_LLM_API_KEY` and then `GEMINI_API_KEY`,
    and an override of `""` is falsy, so it cannot say "no key" over a key that
    is already in the shell. One `set -a && . ./.env` before a run and the two
    tests below that are *about* having no key are answered by the developer's
    own key instead -- which is how they failed, once, for a reason that had
    nothing to do with the code under test.
    """
    monkeypatch.delenv("NIVARANAM_LLM_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)


def settings(**overrides: object):
    """`local-free`, resolved, with a key present.

    The key is in the base because `local-free` now names `single_pass`, so
    without one every refusal below would be answered by the missing-key
    refusal rather than the one it is testing. The tests that *are* about the
    key pass `llm_api_key=""` to take it away again.
    """
    base: dict[str, object] = {
        "profile": "local-free",
        "database_url": "postgresql://x/y",
        "llm_api_key": "k-not-a-real-key",
    }
    base.update(overrides)
    return resolve(base)


# --- resolving ----------------------------------------------------------------


def test_the_default_profile_is_local_free_and_pays_no_real_money() -> None:
    resolved = settings()

    assert resolved.profile == "local-free"
    assert resolved.money_mode is MoneyMode.SIMULATED
    assert resolved.refunds == "ledger_simulator"
    # Step 7 moved this from `keyword_rules` to `single_pass`: the default
    # profile is now the one that uses a model, which is what the blueprint's
    # profile table always said it was.
    assert resolved.investigator == "single_pass"
    assert resolved.llm == "openai_compat"
    assert resolved.llm_allows_real_data is False


def test_an_explicit_value_beats_the_profile() -> None:
    """The profile supplies defaults only, so one changed value stays one value."""
    assert settings(worker_threads=1).worker_threads == 1
    assert settings().worker_threads == 4


def test_the_environment_beats_the_profile_but_loses_to_an_explicit_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NIVARANAM_WORKER_THREADS", "7")

    assert settings().worker_threads == 7
    assert settings(worker_threads=2).worker_threads == 2


def test_the_lease_length_is_resolvable_and_defaults_to_the_long_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker's lease is an operational knob, not a constant in the queue.

    No profile carries it, like `tenant_id` and `store_name`: it is the same
    for every profile until someone states otherwise, and stating it in four
    places would mean four places to get it wrong.
    """
    assert settings().lease_seconds == LEASE_SECONDS

    monkeypatch.setenv("NIVARANAM_LEASE_SECONDS", "4")
    assert settings().lease_seconds == 4
    assert settings(lease_seconds=9).lease_seconds == 9


def test_an_unknown_profile_names_the_valid_ones() -> None:
    with pytest.raises(StartupRefused) as raised:
        settings(profile="production")

    assert "local-free" in str(raised.value)
    assert "live-shopify" in str(raised.value)


def test_a_profile_that_is_not_built_prints_what_it_still_needs() -> None:
    """And what it still needs is what is *left*, not what it needed once.

    This test used to make its point with `sandbox-payments`, which is built
    now: three refunds went through Razorpay's sandbox and Razorpay's records
    agree with ours (`reports/phase3.md`). `live-shopify` is the remaining
    one, and what it is waiting for is several phases rather than an
    afternoon.
    """
    with pytest.raises(StartupRefused) as raised:
        settings(profile="live-shopify")

    message = str(raised.value)
    assert "live-shopify" in message
    assert "row-level security" in message


def test_the_password_is_masked_and_the_rest_is_not() -> None:
    masked = mask("postgresql://nivaranam:hunter2@127.0.0.1:5433/nivaranam")

    assert "hunter2" not in masked
    assert "nivaranam" in masked and "5433" in masked


# --- refusing -------------------------------------------------------------------


def test_a_real_store_with_a_different_gateway_is_refused() -> None:
    """Money through one company, order records at another: H3 reads the wrong total."""
    with pytest.raises(StartupRefused, match="shopify_refunds"):
        refuse_bad_combinations(
            settings(commerce="shopify_admin", refunds="razorpay")
        )


# --- the Razorpay pairings (Phase 3) -------------------------------------------


def test_a_real_provider_asked_to_move_pretend_money_is_refused() -> None:
    """`razorpay` under `simulated`: refunds filed with a payment provider
    under the operator's own credentials, for money that does not exist."""
    with pytest.raises(StartupRefused, match="ledger_simulator"):
        refuse_bad_combinations(
            settings(
                refunds="razorpay",
                money_mode="simulated",
                razorpay_key_id="rzp_test_0000000000",
                razorpay_key_secret="s",
            )
        )


def test_razorpay_without_credentials_is_refused_by_name() -> None:
    """Before the first ticket, not at it. A ticket each burning its attempts
    on a 401 puts the real cause in thirty copies of an error column."""
    with pytest.raises(StartupRefused, match="RAZORPAY_KEY_ID"):
        refuse_bad_combinations(settings(refunds="razorpay", money_mode="test"))


def test_a_live_key_under_test_money_is_refused() -> None:
    """**The expensive one.** Real money spent while its operator reads the
    word "test" in their own configuration."""
    with pytest.raises(StartupRefused, match="live Razorpay key"):
        refuse_bad_combinations(
            settings(
                refunds="razorpay",
                money_mode="test",
                razorpay_key_id="rzp_live_0000000000",
                razorpay_key_secret="s",
            )
        )


def test_a_test_key_under_live_money_is_refused() -> None:
    """The other direction: real customers told their refund is on its way
    out of a sandbox."""
    with pytest.raises(StartupRefused, match="test Razorpay key"):
        refuse_bad_combinations(
            settings(
                refunds="razorpay",
                money_mode="live",
                llm_allows_real_data=True,
                razorpay_key_id="rzp_test_0000000000",
                razorpay_key_secret="s",
            )
        )


def test_a_key_that_names_neither_mode_is_refused_rather_than_guessed() -> None:
    with pytest.raises(StartupRefused, match="neither rzp_test_ nor rzp_live_"):
        refuse_bad_combinations(
            settings(
                refunds="razorpay",
                money_mode="test",
                razorpay_key_id="some-other-credential",
                razorpay_key_secret="s",
            )
        )


def test_the_razorpay_key_is_masked_wherever_a_person_reads_it() -> None:
    resolved = settings(razorpay_key_id="rzp_test_AbCdEfGhIjKlMn")

    masked = resolved.masked_razorpay_key()

    assert masked.startswith("rzp_test_")
    assert "AbCdEfGhIjKlMn" not in masked
    assert settings().masked_razorpay_key() == "(unset)"


def test_live_money_with_a_simulator_is_refused() -> None:
    """Customers told they were refunded while nothing moved."""
    with pytest.raises(StartupRefused, match="ledger_simulator"):
        refuse_bad_combinations(
            settings(money_mode="live", refunds="ledger_simulator", llm_allows_real_data=True)
        )


def test_live_money_with_a_hostile_model_is_refused() -> None:
    with pytest.raises(StartupRefused, match="hostile"):
        refuse_bad_combinations(
            settings(
                money_mode="live",
                refunds="shopify_refunds",
                llm="hostile",
                llm_allows_real_data=True,
            )
        )


def test_live_money_with_a_hostile_investigator_is_refused() -> None:
    """`hostile` is an investigator (ADR-022), not only a gateway name.

    It is built to ask for the largest refund the records can be read to
    support. Against a live gateway that is not a test, it is an attacker
    with the operator's own credentials, so the combination is refused
    wherever `hostile` appears, not only in the `llm` slot.
    """
    with pytest.raises(StartupRefused, match="hostile"):
        refuse_bad_combinations(
            settings(
                money_mode="live",
                refunds="shopify_refunds",
                investigator="hostile",
                llm_allows_real_data=True,
            )
        )


def test_a_hostile_investigator_is_refused_against_a_sandbox_too() -> None:
    """`test` mode is a real provider with test keys, not a simulation.

    No real money moves there, so this one is not about rupees: it is about
    filing manufactured claims against somebody else's system under the
    operator's own credentials. The tool has no use outside a simulated
    ledger, so that is the only place it may run.
    """
    with pytest.raises(StartupRefused, match="simulated ledger"):
        refuse_bad_combinations(
            settings(money_mode="test", investigator="hostile", llm_allows_real_data=False)
        )


def test_the_free_profile_may_not_listen_on_another_address() -> None:
    """The approval page releases refunds and this process has no TLS.

    There is a login (ADR-082); the refusal survived it, because what is
    missing on a public address is now encryption rather than authentication,
    and a password crossing a network in the clear is worse than none.
    """
    with pytest.raises(StartupRefused, match="127.0.0.1"):
        refuse_bad_combinations(settings(bind="0.0.0.0"))


def test_real_customer_data_outside_live_mode_is_refused() -> None:
    with pytest.raises(StartupRefused, match="Real customer text"):
        refuse_bad_combinations(settings(llm_allows_real_data=True))


def test_an_unknown_adapter_names_the_valid_ones() -> None:
    with pytest.raises(StartupRefused) as raised:
        refuse_bad_combinations(settings(refunds="razorpay"))

    assert "ledger_simulator" in str(raised.value)


def test_an_investigator_that_needs_a_model_refuses_when_none_is_built() -> None:
    """A model-backed investigator pointed at an `LLMGateway` that is not there.

    The gap this guarded against is closed -- three gateways are registered
    now -- so the refusal is reached by naming one that is not, which is what
    a typo or a half-finished adapter looks like. It still has to stop the
    process rather than fail at the first ticket.
    """
    assert "single_pass" in NEEDS_A_MODEL

    with pytest.raises(StartupRefused, match="no LLMGateway adapter named"):
        refuse_bad_combinations(settings(investigator="single_pass", llm="not_built_yet"))


def test_a_model_backed_investigator_with_no_key_refuses_and_says_what_to_do() -> None:
    """Thirty tickets must not each discover the missing key for themselves.

    Without this the run starts, every ticket spends its attempts on a 401,
    and thirty copies of the same cause end up in an error column -- all of it
    knowable before any of it happened. The message names the variable and
    both ways to work without one, because a refusal that does not say what to
    do instead is a refusal someone works around.
    """
    with pytest.raises(StartupRefused) as raised:
        refuse_bad_combinations(settings(llm_api_key=""))

    message = str(raised.value)
    assert "GEMINI_API_KEY" in message
    assert "keyword_rules" in message
    assert "offline-test" in message


def test_an_investigator_that_makes_no_call_needs_no_key() -> None:
    """`keyword_rules` sends nothing anywhere, so the `llm` setting is unused.

    This is what keeps the whole test suite, `nivaranam check` and a fresh
    checkout working with no key at all. It was true before step 7 for the
    whole profile; it is now true for one investigator, and that narrowing is
    the thing worth pinning.
    """
    refuse_bad_combinations(settings(investigator="keyword_rules", llm_api_key=""))


def test_the_offline_profile_needs_no_key_either() -> None:
    """`replay` reaches no provider, so `single_pass` behind it needs no key."""
    resolved = resolve(
        {"profile": "offline-test", "database_url": "postgresql://x/y", "llm_api_key": ""}
    )

    assert resolved.investigator == "single_pass"
    assert resolved.llm == "replay"
    refuse_bad_combinations(resolved)


def test_recording_is_refused_where_there_is_nothing_to_record_from() -> None:
    """`--record` against `replay` or `hostile` would write down a fake."""
    with pytest.raises(StartupRefused, match="nothing to record"):
        refuse_bad_combinations(
            settings(profile="offline-test", llm_record=True, llm_api_key="")
        )


def test_an_api_key_is_masked_and_never_printed_whole() -> None:
    """`nivaranam check` prints this line, so it may not be the key."""
    resolved = settings(llm_api_key="AIzaSyTHIS-IS-NOT-A-REAL-KEY-0000")

    shown = resolved.masked_api_key()
    assert resolved.llm_api_key not in shown
    assert shown.startswith("AIza")
    assert settings(llm_api_key="").masked_api_key() == "(unset)"


def test_a_key_has_no_home_in_the_committed_profiles_file() -> None:
    """There is deliberately no profile key to put one in.

    `profiles.toml` is committed. A `llm_api_key` setting there would be read
    before anybody thought about it, and the first person to fill it in would
    commit a credential.
    """
    import tomllib

    document = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "profiles.toml").read_text(encoding="utf-8")
    )
    for name, profile in document["profiles"].items():
        assert "llm_api_key" not in profile, f"{name} has somewhere to keep a key"
        assert not any("key" in str(k).lower() for k in profile), name


def test_the_profiles_file_is_the_one_the_blueprint_describes() -> None:
    """Four profiles, two built, and the unbuilt ones say what they need."""
    import tomllib

    document = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "profiles.toml").read_text(encoding="utf-8")
    )
    profiles = document["profiles"]

    assert set(profiles) == {
        "local-free",
        "offline-test",
        "sandbox-payments",
        "live-shopify",
    }
    # `sandbox-payments` joined them in Phase 3, and only because a refund
    # actually went through the sandbox: the profile was deliberately held at
    # `built = false` while the adapter had been proved against this
    # repository's own fake, which turned out to be accepting a URL Razorpay
    # does not have (`reports/phase3.md`, section 4).
    assert [name for name, p in profiles.items() if p["built"]] == [
        "local-free",
        "offline-test",
        "sandbox-payments",
    ]
    # Step 7: both built profiles now run the model path, one against a
    # provider and one against recordings. That is what makes `offline-test`
    # worth having -- the difference between the two is the provider, not the
    # code.
    for name in ("local-free", "offline-test"):
        assert profiles[name]["investigator"] == "single_pass", name
    for name, profile in profiles.items():
        if not profile["built"]:
            assert profile["still_needs"], f"{name} is not built and does not say why"
