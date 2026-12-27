"""`LLMGateway`: return data matching a schema, or say clearly why not."""

from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from nivaranam.ports.health import Health


class StructuredRequest(BaseModel):
    """One request for structured data.

    `untrusted_text` is a separate field from `instructions` on purpose. The
    customer's words never travel in the same string as the instructions, so
    no adapter can blend them by accident -- an adapter has to go out of its
    way to concatenate them, and the contract test checks that the two arrive
    in separate parts of whatever the provider is sent.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    instructions: str
    facts: Mapping[str, Any] = Field(default_factory=dict)
    untrusted_text: str = ""
    schema_: Mapping[str, Any] = Field(alias="schema")
    max_output_tokens: int = Field(gt=0, le=8192)
    timeout_s: float = Field(gt=0, le=120)


class StructuredReply(BaseModel):
    """What came back, with what it cost.

    The cost fields are not decoration: M7 counts requests a day against the
    free tier and M8 reports `assess` p95, and both read these.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    data: Mapping[str, Any]
    model_id: str
    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    latency_ms: int = Field(ge=0)


@runtime_checkable
class LLMGateway(Protocol):
    """Does not expose: streaming, temperature, chat history, tool calling.

    Nothing downstream may ask for any of those, so no adapter has to
    implement them and no adapter can be told to.
    """

    def complete(self, request: StructuredRequest) -> StructuredReply: ...

    def start(self) -> None: ...

    def health(self) -> Health: ...

    def close(self) -> None: ...
