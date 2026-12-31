"""A pretend shop that books orders and writes complaints about them.

This package is a *source of traffic*, not a part of the system. It writes the
merchant's own records (`shop.*`, the far side of the `CommerceRecords` port)
and puts tickets through `store.tickets.intake`, which is the same front door
a webhook would use. Nothing in `policy/`, `pipeline/`, `adapters/`, `web/` or
`mcp_door/` may import it, and `tests/test_imports.py` holds that one-way rule:
the moment the system can see its own traffic generator, a demonstration stops
being evidence of anything.

Three promises it keeps, each with a test:

* tickets are always `data_origin = 'synthetic'`, so **M14 cannot move**;
* the store must already exist with simulated money, so no pretend order can
  ever be booked against test or live money;
* the same seed produces the same shop, so running the demonstration twice
  does not double the queue.

It does not close blueprint weakness 11.5. Those twenty tickets have to come
from someone who did not write the rules.
"""

from .catalogue import CATALOGUE, COMPLAINTS, Item
from .shop import Booked, book
from .simulate import FALSE_CLAIM_SHARE, RefusedToSimulate, StorefrontReport, run

__all__ = [
    "CATALOGUE",
    "COMPLAINTS",
    "FALSE_CLAIM_SHARE",
    "Booked",
    "Item",
    "RefusedToSimulate",
    "StorefrontReport",
    "book",
    "run",
]
