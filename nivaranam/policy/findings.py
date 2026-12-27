"""What a rule reports when it fires."""

from dataclasses import dataclass
from enum import Enum


class Severity(Enum):
    """How much weight a fired rule carries.

    HARD: the refund never happens. No reviewer and no setting can pass it.
    SOFT: the refund may still happen, but only a human can allow it.
    """

    HARD = "hard"
    SOFT = "soft"


@dataclass(frozen=True, slots=True)
class RuleFinding:
    """One rule, fired, with enough detail to explain the decision later."""

    code: str
    severity: Severity
    detail: str
