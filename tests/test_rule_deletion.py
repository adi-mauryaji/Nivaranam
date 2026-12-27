"""The done-condition for this build step, checked by machine.

The blueprint asks that every rule have "a test that fails when the rule is
deleted". Asserting that by hand is the kind of claim that rots, so this
harness does it for real: for each rule it reruns the rule suite in a
subprocess with that one rule replaced by a pass-through, and requires the
run to fail.

The rule list is read out of the module, so a rule added without a test that
guards it fails here rather than slipping in unnoticed.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from nivaranam.policy import rules as rules_module

REPO_ROOT = Path(__file__).resolve().parent.parent

RULE_SUITE = ["tests/test_rules_hard.py"]

RULE_NAME = re.compile(r"^[hs][0-9]+_")


def rule_names() -> list[str]:
    return sorted(name for name in vars(rules_module) if RULE_NAME.match(name))


def test_every_rule_is_covered_by_this_harness() -> None:
    """A rule that exists but is not exercised below is a hole in the proof."""
    assert rule_names(), "no rules found — the naming convention changed"


@pytest.mark.parametrize("rule", rule_names())
def test_deleting_a_rule_makes_a_test_fail(rule: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", *RULE_SUITE, "-q", "-p", "no:cacheprovider"],
        cwd=REPO_ROOT,
        env={**os.environ, "NIVARANAM_DISABLE_RULE": rule},
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0, (
        f"{rule} was replaced by a pass-through and every test still passed. "
        f"That rule is not guarded by anything.\n{completed.stdout}"
    )
