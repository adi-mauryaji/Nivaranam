"""`replay`: an `LLMGateway` that answers from recordings on disk.

What it is for
--------------

The `offline-test` profile names it, and the reason is the whole test suite:
`single_pass` is the investigator this project is building towards, and a
suite that could only exercise it with a key, a network and free quota would
be a suite nobody runs. `replay` makes the model path deterministic without
making it fake -- the answers it returns are answers the real model actually
gave, recorded once and committed.

That is a different thing from a stub. A stub encodes what someone thought
the model would say. A recording encodes what it did say, including the
spellings, the odd line choice and the over-long summary, so a change to
`single_pass` that only works against an imagined model fails here.

Keying, and why it is strict
----------------------------

ADR-039. A recording is found by hashing everything that could change the
answer: the model, the instructions, the facts, the untrusted text and the
schema. Change
the prompt and every recording stops matching, which is correct -- the
blueprint's R15 table says in as many words that a new prompt means the full
test again, and a cache that kept answering after the prompt changed would be
reporting the old prompt's score under the new prompt's name.

A key with no recording is `LLMUnavailable`, carrying the key so it can be
recorded. It is not a quiet default: an unrecorded ticket answered with a
plausible blank would score as a wrong decision in M3 and look like the
model's fault.

Recording
---------

Given a `recorder` -- any other `LLMGateway` -- a miss is forwarded to it and
the answer written to disk. That is how the files are made: one run against
`openai_compat` with `--record`, then every later run offline.

`latency_ms` is replayed as recorded and is therefore **not** a measurement of
anything on this machine. M8 reads `assessment.latency_ms` for its p95, so a
replayed run must never be reported as a latency measurement; the evaluation
report names the gateway for exactly this reason.
"""

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from nivaranam.ports.errors import LLMUnavailable
from nivaranam.ports.health import Health
from nivaranam.ports.llm import StructuredReply, StructuredRequest

NAME = "replay"

#: Bumped if the hashing below ever changes shape, so an old recording is a
#: miss rather than a wrong match.
KEY_VERSION = "1"


def fingerprint(request: StructuredRequest, model: str) -> str:
    """Everything that could change the answer, hashed.

    Sorted and separator-fixed so the same request hashes the same way across
    runs and Python versions -- `json.dumps` with default separators has
    changed before, and a recording set that silently stopped matching would
    look like a model that had started failing.
    """
    material = json.dumps(
        {
            "v": KEY_VERSION,
            "model": model,
            "instructions": request.instructions,
            "facts": request.facts,
            "untrusted_text": request.untrusted_text,
            "schema": request.schema_,
            "max_output_tokens": request.max_output_tokens,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


class ReplayGateway:
    """Satisfies `LLMGateway`. One JSON file per recorded answer.

    `model` is the model the recordings came from, not a model this adapter
    talks to. It is part of the key, so replaying `gemini-3.1-flash-lite`
    recordings while configured for another model is a miss rather than a
    silent substitution.
    """

    def __init__(
        self,
        directory: Path | str,
        model: str = "recorded",
        *,
        recorder: Any = None,
    ) -> None:
        self.directory = Path(directory)
        self.model = model
        #: Another `LLMGateway`. Present only in a recording run.
        self.recorder = recorder
        self.hits = 0
        self.misses = 0

    @property
    def model_id(self) -> str:
        return self.model

    def start(self) -> None:
        if self.recorder is not None:
            self.directory.mkdir(parents=True, exist_ok=True)
            self.recorder.start()

    def close(self) -> None:
        if self.recorder is not None:
            self.recorder.close()

    def health(self) -> Health:
        count = len(list(self.directory.glob("*.json"))) if self.directory.is_dir() else 0
        if self.recorder is not None:
            return Health(
                name=NAME,
                ok=True,
                detail=f"recording into {self.directory} via {self.recorder.model_id}, "
                f"{count} answer(s) held",
            )
        if count == 0:
            return Health(
                name=NAME,
                ok=False,
                detail=f"no recordings in {self.directory}. Record a run first",
            )
        return Health(name=NAME, ok=True, detail=f"{count} recorded answer(s) for {self.model}")

    def complete(self, request: StructuredRequest) -> StructuredReply:
        key = fingerprint(request, self.model)
        path = self.directory / f"{key}.json"

        if path.is_file():
            self.hits += 1
            return StructuredReply.model_validate_json(path.read_text(encoding="utf-8"))

        self.misses += 1
        if self.recorder is None:
            raise LLMUnavailable(
                f"no recording {key} in {self.directory}. Record this run with "
                f"`nivaranam evaluate --record` before replaying it"
            )

        reply = self.recorder.complete(request)
        self._write(path, reply)
        return reply

    def _write(self, path: Path, reply: StructuredReply) -> None:
        """Whole file, then rename. The lesson ADR-029 paid for.

        A recorder killed between creating the file and filling it would
        otherwise leave a zero-byte recording under a key that then counts as
        a hit forever, and the run it corrupted would be the expensive one.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        working = path.with_name(f".{path.name}.part-{os.getpid()}")
        working.write_text(reply.model_dump_json(indent=2) + "\n", encoding="utf-8")
        os.replace(working, path)
