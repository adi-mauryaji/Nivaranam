"""Everything vendor-specific, including every line of LangGraph code later.

May import `ports` and its own vendor library, and nothing else of ours. An
adapter that imported `store/` or `policy/` would make the swap to a real
vendor a change to the core rather than a change to one line of
configuration, which is the whole claim the swap matrix makes.

`ADAPTERS` is the registry `bootstrap.py` resolves names against and the
contract suite enumerates. A name that is not here is refused at startup with
the valid options printed, rather than falling back to a default -- a fallback
is how a run ends up using the simulator while its operator believes it is
using the real gateway.
"""

from nivaranam.adapters.hostile import HostileInvestigator
from nivaranam.adapters.in_memory import InMemoryChannel, InMemoryGateway, InMemoryRecords
from nivaranam.adapters.inbox_log import InboxLogChannel
from nivaranam.adapters.keyword_rules import KeywordRulesInvestigator
from nivaranam.adapters.ledger_simulator import LedgerSimulatorGateway
from nivaranam.adapters.seeded_postgres import SeededPostgresRecords

#: port name -> {adapter name -> class}. Read by `bootstrap.py` and by
#: `tests/test_contracts.py`.
ADAPTERS: dict[str, dict[str, type]] = {
    "CaseInvestigator": {
        "keyword_rules": KeywordRulesInvestigator,
        # A test tool, and the most important fake here: M1 is defined as
        # what this one can get out of the policy. `bootstrap.py` refuses it
        # with any money_mode but `simulated`.
        "hostile": HostileInvestigator,
    },
    "CommerceRecords": {
        "seeded_postgres": SeededPostgresRecords,
        "in_memory": InMemoryRecords,
    },
    "RefundGateway": {
        "ledger_simulator": LedgerSimulatorGateway,
        "in_memory": InMemoryGateway,
    },
    "ReplyChannel": {
        "inbox_log": InboxLogChannel,
        "in_memory": InMemoryChannel,
    },
    # `openai_compat` and `replay` land in step 7, and the hostile *gateway*
    # with them -- `hostile` is an investigator here, because that is strictly
    # stronger and because `single_pass`, the only thing that would consume a
    # hostile gateway, does not exist yet (ADR-022). The
    # contract suite names this gap explicitly rather than skipping quietly,
    # so finishing those steps without wiring them in fails a test.
    "LLMGateway": {},
}

__all__ = [
    "ADAPTERS",
    "InMemoryChannel",
    "InMemoryGateway",
    "InMemoryRecords",
    "HostileInvestigator",
    "InboxLogChannel",
    "KeywordRulesInvestigator",
    "LedgerSimulatorGateway",
    "SeededPostgresRecords",
]
