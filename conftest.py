"""Test-suite wiring.

The only thing here is the rule-deletion switch the done-condition of build
step 1 needs. `NIVARANAM_DISABLE_RULE=<rule name>` replaces that one rule with
a pass-through before any test module is imported, which is how
`tests/test_rule_deletion.py` proves each rule is actually load-bearing.

This is test-only machinery. Nothing in `nivaranam/` reads the variable, so it
cannot weaken a running system.
"""

import os
from typing import Any

import pytest

from nivaranam.policy import rules as rules_module


def pytest_configure(config: pytest.Config) -> None:
    name = os.environ.get("NIVARANAM_DISABLE_RULE")
    if not name:
        return

    if not callable(getattr(rules_module, name, None)):
        raise pytest.UsageError(f"NIVARANAM_DISABLE_RULE={name!r} is not a rule in nivaranam.policy.rules")

    def always_satisfied(*args: Any, **kwargs: Any) -> None:
        return None

    setattr(rules_module, name, always_satisfied)
