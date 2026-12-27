"""One shape for every adapter's answer to "are you working?"."""

from pydantic import BaseModel, ConfigDict


class Health(BaseModel):
    """What `nivaranam check` and `GET /health` print, one line per adapter.

    `detail` is for a person reading a terminal, so it says what is wrong in
    words rather than carrying a machine-readable code. It must never contain
    a secret: adapters mask before they fill it in.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    ok: bool
    detail: str = ""
