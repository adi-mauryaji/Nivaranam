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


def settings(**overrides: object):
    base: dict[str, object] = {"profile": "local-free", "database_url": "postgresql://x/y"}
    base.update(overrides)
    return resolve(base)


# --- resolving ----------------------------------------------------------------


def test_the_default_profile_is_local_free_and_pays_no_real_money() -> None:
    resolved = settings()

    assert resolved.profile == "local-free"
    assert resolved.money_mode is MoneyMode.SIMULATED
    assert resolved.refunds == "ledger_simulator"
    assert resolved.investigator == "keyword_rules"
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
    with pytest.raises(StartupRefused) as raised:
        settings(profile="sandbox-payments")

    assert "Razorpay adapter" in str(raised.value)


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
    """The approval page releases refunds and this phase has no login."""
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
    """The gap step 7 has to close, stated as a test rather than a comment.

    `local-free` names `openai_compat` and starts fine today, because
    `keyword_rules` never calls a model. The moment the investigator is one
    that does, a missing adapter has to stop the process rather than fail at
    the first ticket.
    """
    assert "single_pass" in NEEDS_A_MODEL

    with pytest.raises(StartupRefused, match="calls a model"):
        refuse_bad_combinations(settings(investigator="single_pass"))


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
    assert [name for name, p in profiles.items() if p["built"]] == [
        "local-free",
        "offline-test",
    ]
    for name, profile in profiles.items():
        if not profile["built"]:
            assert profile["still_needs"], f"{name} is not built and does not say why"
