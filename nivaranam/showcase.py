"""The desk and the shop on one port, for showing the thing to somebody.

A composition root, which is why this file is allowed to know both halves.
`tests/test_imports.py` lets the roots import everything; that is the point of
having them, and it is not a hole in the rule it sits beside. The rule is
that **nothing in the system may import `storefront`**, so that a pipeline can
never be shown passing tickets it arranged to pass. `web/` still cannot see
`storefront` and `pipeline/` still cannot see either. What a composition root
knows, the system does not. `cli.py` has imported `run_storefront` since the
traffic generator was written, for the same reason and with the same limit.

Why one port at all: a demonstration is somebody looking over a shoulder, and
two URLs to keep straight is two chances to show the wrong one. The desk keeps
the root, because that is where it already lives and the README says so. The
showcase mounts under `/showcase`, and serves three pages from there: the hall
at `/showcase/`, the shop at `/showcase/shop`, and where-it-goes at
`/showcase/flow`.

What it refuses
---------------

**A live Razorpay key.** The shop sells invented goods. `till` refuses one
too; this refuses it earlier, before a process starts at all.

**No credentials.** A 500 at the moment a visitor clicks pay is a worse way
to learn this than a refusal that names the two variables.

**The desk's own store as the shop's.** The desk's tenant is where the
evidence lives -- the hundred tickets, the runs, the measurements. A
demonstration shop writing visitor traffic into it would put generated orders
beside the frozen set, and every figure from that store would then need a
paragraph explaining which rows to ignore. Two stores, and the separation is
refused into existence here rather than remembered.

And one it inherits: `bootstrap` already refuses any bind but 127.0.0.1 on
the free profile, because the approval page releases refunds and there is no
TLS. Mounting a till that takes sandbox payments beside it does not make that
looser.
"""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import FastAPI

from nivaranam.storefront.till import Till
from nivaranam.storefront.web import create_shop
from nivaranam.web.api import create_app

#: Where the showcase hangs. The desk keeps the root, because that is where
#: it already lives and the README says so.
SHOWCASE_PREFIX = "/showcase"


class RefusedToShowcase(Exception):
    """The showcase will not be built this way."""


def build_showcase(
    system: Any,
    *,
    shop_tenant_id: str,
    key_id: str | None = None,
    key_secret: str | None = None,
    base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    """Mount the desk at `/` and the showcase at `/showcase`.

    `system` is whatever `bootstrap.build()` returned. The Razorpay
    credentials default to that system's, which is how a real run gets them;
    the arguments exist so a test can hand over a sandbox that answers without
    a socket.
    """
    settings = system.settings
    key_id = settings.razorpay_key_id if key_id is None else key_id
    key_secret = settings.razorpay_key_secret if key_secret is None else key_secret

    if not key_id or not key_secret:
        raise RefusedToShowcase(
            "the showcase shop takes payments through Razorpay's sandbox and has "
            "no credentials. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET (or "
            "NIVARANAM_RAZORPAY_KEY_ID and NIVARANAM_RAZORPAY_KEY_SECRET) to a "
            "test pair from the Razorpay dashboard."
        )
    if key_id.startswith("rzp_live_"):
        raise RefusedToShowcase(
            f"{_mask(key_id)} is a live Razorpay key. The showcase shop sells "
            f"invented goods, and a live key here charges somebody real rupees "
            f"for a lamp that does not exist. Use a test key."
        )
    if shop_tenant_id == settings.tenant_id:
        raise RefusedToShowcase(
            f"the shop and the desk would both be {settings.tenant_id}. That store "
            f"holds the evidence -- the hundred tickets and every run against them "
            f"-- and visitor traffic written into it would sit beside the frozen "
            f"set. Register a second store with test money for the shop."
        )

    till = Till(
        key_id,
        key_secret,
        *( (base_url,) if base_url is not None else () ),
        transport=transport,
    )

    app = FastAPI(
        title="Nivaranam showcase",
        summary="The reviewer desk and a pretend shop, on one port.",
        version="0.1.0",
    )
    app.mount(
        SHOWCASE_PREFIX,
        create_shop(
            database_url=settings.database_url,
            tenant_id=shop_tenant_id,
            till=till,
            policy_version=settings.policy_version,
        ),
    )
    # The desk last: a mount at "/" would otherwise swallow "/showcase".
    app.mount("/", create_app(system))
    return app


def _mask(key_id: str) -> str:
    if len(key_id) <= 12:
        return "rzp_...."
    return f"{key_id[:9]}...{key_id[-4:]}"
