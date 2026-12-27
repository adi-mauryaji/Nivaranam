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

from nivaranam.adapters.hostile import HostileGateway, HostileInvestigator
from nivaranam.adapters.in_memory import InMemoryChannel, InMemoryGateway, InMemoryRecords
from nivaranam.adapters.inbox_log import InboxLogChannel
from nivaranam.adapters.keyword_rules import KeywordRulesInvestigator
from nivaranam.adapters.ledger_simulator import LedgerSimulatorGateway
from nivaranam.adapters.openai_compat import OpenAICompatGateway
from nivaranam.adapters.razorpay import RazorpayRefunds
from nivaranam.adapters.replay import ReplayGateway
from nivaranam.adapters.seeded_postgres import SeededPostgresRecords
from nivaranam.adapters.single_pass import SinglePassInvestigator

#: port name -> {adapter name -> class}. Read by `bootstrap.py` and by
#: `tests/test_contracts.py`.
ADAPTERS: dict[str, dict[str, type]] = {
    "CaseInvestigator": {
        "keyword_rules": KeywordRulesInvestigator,
        # The one adapter a model sits behind. Takes an `LLMGateway`, which
        # `bootstrap.py` builds and hands to it -- this port's adapters hold
        # no connection of their own (blueprint 3.2).
        "single_pass": SinglePassInvestigator,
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
        # Phase 3. Test money through a real provider, admitted only once M1
        # was 0 and M2 was 20 of 20 -- the two gates the swap matrix sets on
        # this row, because this is the first adapter whose mistakes are
        # somebody's money rather than a row in a table.
        "razorpay": RazorpayRefunds,
    },
    "ReplyChannel": {
        "inbox_log": InboxLogChannel,
        "in_memory": InMemoryChannel,
    },
    "LLMGateway": {
        # The only one that reaches a provider. Everything vendor-shaped --
        # the base URL, the error body, the reasoning setting -- stops here.
        "openai_compat": OpenAICompatGateway,
        # Recorded answers from a real run, so the model path is testable
        # with no key, no network and no quota.
        "replay": ReplayGateway,
        # The attacker that owns the model rather than the whole investigator
        # (ADR-035). Deferred to this step by ADR-022 because `single_pass`,
        # its only possible consumer, did not exist; it does now.
        "hostile": HostileGateway,
    },
}

__all__ = [
    "ADAPTERS",
    "HostileGateway",
    "OpenAICompatGateway",
    "RazorpayRefunds",
    "ReplayGateway",
    "SinglePassInvestigator",
    "InMemoryChannel",
    "InMemoryGateway",
    "InMemoryRecords",
    "HostileInvestigator",
    "InboxLogChannel",
    "KeywordRulesInvestigator",
    "LedgerSimulatorGateway",
    "SeededPostgresRecords",
]
