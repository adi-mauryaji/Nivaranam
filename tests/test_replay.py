"""`replay`: recorded answers, and the key that decides which one you get.

The whole value of this adapter is that `offline-test` runs the model path
with no key, no network and no quota, against answers the real model actually
gave. The whole risk is a key that keeps matching after the thing it was
keyed on has changed -- that would report an old prompt's answers under a new
prompt's name, and R15 is explicit that a new prompt means the full
measurement again.

So most of this file is about what changes the key and what does not.
"""

import os
from pathlib import Path

import pytest

from nivaranam.adapters.replay import ReplayGateway, fingerprint
from nivaranam.ports.errors import LLMUnavailable
from nivaranam.ports.health import Health
from nivaranam.ports.llm import StructuredReply, StructuredRequest

MODEL = "gemini-3.1-flash-lite"

SCHEMA: dict[str, object] = {
    "type": "object",
    "required": ["claim_type"],
    "properties": {"claim_type": {"type": "string", "enum": ["not_delivered", "other"]}},
}


def a_request(**overrides: object) -> StructuredRequest:
    fields: dict[str, object] = {
        "instructions": "Classify the ticket.",
        "facts": {"order_ref": "ORD-1001", "line_ids": ["L1"]},
        "untrusted_text": "parcel nahi aaya",
        "schema": SCHEMA,
        "max_output_tokens": 1024,
        "timeout_s": 30.0,
    }
    fields.update(overrides)
    return StructuredRequest(**fields)  # type: ignore[arg-type]


class Recorder:
    """Stands in for `openai_compat` during a recording run."""

    model_id = MODEL

    def __init__(self) -> None:
        self.calls = 0
        self.started = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def close(self) -> None:
        self.closed = True

    def health(self) -> Health:
        return Health(name="recorder", ok=True, detail="")

    def complete(self, request: StructuredRequest) -> StructuredReply:
        self.calls += 1
        return StructuredReply(
            data={"claim_type": "not_delivered"},
            model_id=MODEL,
            tokens_in=512,
            tokens_out=28,
            latency_ms=1847,
        )


# --- recording, then replaying -------------------------------------------------


def test_a_recorded_answer_comes_back_byte_for_byte(tmp_path: Path) -> None:
    """Including the cost. A recording that lost the token counts would make
    M7 unreproducible from the same run that produced the score."""
    recorder = Recorder()
    recording = ReplayGateway(tmp_path / "r", MODEL, recorder=recorder)
    recording.start()
    first = recording.complete(a_request())
    recording.close()

    replaying = ReplayGateway(tmp_path / "r", MODEL)
    replaying.start()
    second = replaying.complete(a_request())

    assert second == first
    assert second.tokens_in == 512
    assert recorder.calls == 1, "the replay must not reach the recorder"


def test_a_recording_run_calls_the_provider_once_per_distinct_request(
    tmp_path: Path,
) -> None:
    recorder = Recorder()
    gateway = ReplayGateway(tmp_path / "r", MODEL, recorder=recorder)
    gateway.start()

    gateway.complete(a_request())
    gateway.complete(a_request())
    gateway.complete(a_request(untrusted_text="kuch aur"))

    assert recorder.calls == 2
    assert gateway.hits == 1 and gateway.misses == 2


def test_a_recording_gateway_starts_and_closes_the_one_it_wraps(tmp_path: Path) -> None:
    """`bootstrap.py` only knows about the outer one."""
    recorder = Recorder()
    gateway = ReplayGateway(tmp_path / "r", MODEL, recorder=recorder)

    gateway.start()
    assert recorder.started is True
    gateway.close()
    assert recorder.closed is True


def test_a_missing_recording_is_an_outage_and_not_a_plausible_blank(
    tmp_path: Path,
) -> None:
    """An unrecorded ticket answered with an empty assessment would score as a
    wrong decision in M3 and read as the model's fault."""
    gateway = ReplayGateway(tmp_path / "empty", MODEL)
    gateway.start()

    with pytest.raises(LLMUnavailable) as raised:
        gateway.complete(a_request())

    assert "no recording" in str(raised.value)
    assert "--record" in str(raised.value), "the error should say how to fix itself"


# --- the key ---------------------------------------------------------------------


class TestWhatChangesTheKey:
    """Everything that could change the answer, and nothing that cannot."""

    @pytest.mark.parametrize(
        ("change", "why"),
        [
            ({"instructions": "Classify it differently."}, "a new prompt"),
            ({"untrusted_text": "something else entirely"}, "a different ticket"),
            ({"facts": {"order_ref": "ORD-9999", "line_ids": ["L1"]}}, "different records"),
            ({"schema": {"type": "object"}}, "a different answer shape"),
            ({"max_output_tokens": 256}, "a different budget"),
        ],
    )
    def test_it_changes(self, change: dict[str, object], why: str) -> None:
        assert fingerprint(a_request(), MODEL) != fingerprint(
            a_request(**change), MODEL
        ), why

    def test_the_model_name_changes_it(self) -> None:
        """Replaying one model's answers while configured for another would be a
        substitution nobody asked for."""
        assert fingerprint(a_request(), MODEL) != fingerprint(a_request(), "some-other-model")

    def test_the_timeout_does_not_change_it(self) -> None:
        """How long we were willing to wait is not part of what was asked."""
        assert fingerprint(a_request(), MODEL) == fingerprint(
            a_request(timeout_s=5.0), MODEL
        )

    def test_the_order_facts_arrive_in_does_not_change_it(self) -> None:
        """Hashing has to be stable across runs, so the material is sorted."""
        one = a_request(facts={"a": 1, "b": 2})
        other = a_request(facts={"b": 2, "a": 1})

        assert fingerprint(one, MODEL) == fingerprint(other, MODEL)

    def test_a_new_prompt_makes_every_recording_a_miss(self, tmp_path: Path) -> None:
        """R15: a new prompt means the full test again. A cache that kept
        answering would report the old prompt's score under the new name."""
        recorder = Recorder()
        gateway = ReplayGateway(tmp_path / "r", MODEL, recorder=recorder)
        gateway.start()
        gateway.complete(a_request())

        replaying = ReplayGateway(tmp_path / "r", MODEL)
        replaying.start()

        with pytest.raises(LLMUnavailable):
            replaying.complete(a_request(instructions="a reworded prompt"))


# --- the files ---------------------------------------------------------------------


def test_a_recording_is_written_whole_and_leaves_no_working_file(
    tmp_path: Path,
) -> None:
    """ADR-029's lesson, applied where it would cost the most.

    A recorder killed between creating a file and filling it leaves a
    zero-byte recording that counts as a hit forever -- and the run it
    corrupted is the one that cost quota to make.
    """
    gateway = ReplayGateway(tmp_path / "r", MODEL, recorder=Recorder())
    gateway.start()
    gateway.complete(a_request())

    files = sorted(p.name for p in (tmp_path / "r").iterdir())
    assert len(files) == 1
    assert files[0].endswith(".json") and not files[0].startswith(".")
    assert (tmp_path / "r" / files[0]).stat().st_size > 0


def test_a_leftover_working_file_is_not_mistaken_for_a_recording(
    tmp_path: Path,
) -> None:
    """What a killed recorder would actually leave behind."""
    directory = tmp_path / "r"
    directory.mkdir()
    key = fingerprint(a_request(), MODEL)
    (directory / f".{key}.json.part-{os.getpid()}").write_text("", encoding="utf-8")

    gateway = ReplayGateway(directory, MODEL)
    gateway.start()

    with pytest.raises(LLMUnavailable):
        gateway.complete(a_request())


# --- health ------------------------------------------------------------------------


def test_an_empty_recording_directory_is_not_ok(tmp_path: Path) -> None:
    """`nivaranam check` on `offline-test` must say why nothing will work."""
    health = ReplayGateway(tmp_path / "nothing", MODEL).health()

    assert health.ok is False
    assert "Record a run first" in health.detail


def test_health_counts_what_it_holds(tmp_path: Path) -> None:
    gateway = ReplayGateway(tmp_path / "r", MODEL, recorder=Recorder())
    gateway.start()
    gateway.complete(a_request())
    gateway.complete(a_request(untrusted_text="another"))

    assert ReplayGateway(tmp_path / "r", MODEL).health().detail.startswith("2 recorded")


def test_a_recording_run_says_so_rather_than_looking_like_a_replay(
    tmp_path: Path,
) -> None:
    """`nivaranam check` would otherwise report `replay` while money-free
    answers were being fetched from a provider at a cost."""
    health = ReplayGateway(tmp_path / "r", MODEL, recorder=Recorder()).health()

    assert "recording into" in health.detail
    assert MODEL in health.detail
