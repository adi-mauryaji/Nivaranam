"""The composition root. The only file that reads the environment.

It resolves a profile, refuses to start on any of the combinations below,
builds the adapters, calls `start()` on the four that have one, and hands
back a single object. The API, the worker and the evaluation command each
call it once at process start and are then passed everything they need.

`nivaranam check` runs exactly this code and prints what it resolved, with
secrets masked. That is how "what is this system actually configured to do?"
has one answer rather than four.

**Nothing here falls back.** Every refusal below exits with a message naming
the valid options. A default quietly substituted for a missing adapter is how
money moves in a mode nobody chose.
"""

import os
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from nivaranam.adapters import ADAPTERS
from nivaranam.pipeline.mapping import limits_from_row
from nivaranam.pipeline.stages import Deps
from nivaranam.policy.types import PolicyLimits
from nivaranam.ports.health import Health
from nivaranam.ports.refunds import MoneyMode
from nivaranam.store.db import connect
from nivaranam.store.tickets import LEASE_SECONDS

ROOT = Path(__file__).resolve().parents[1]
PROFILES_FILE = ROOT / "profiles.toml"

#: Where the `inbox_log` channel writes. Under the repository so a person can
#: read the replies without a database client; git-ignored.
DEFAULT_INBOX = ROOT / "var" / "inbox"

#: Adapters that never touch real money, in any mode. `money_mode = live`
#: with one of these selected is refused: a live store whose refunds are
#: being written to a table would show customers as refunded while no money
#: moved, which is worse than an outage.
PRETEND_ADAPTERS = frozenset({"ledger_simulator", "in_memory", "replay", "hostile"})

#: Adapters that exist only to attack this system's own policy. The hazard
#: they carry is the opposite of the one above: money moves, correctly as far
#: as the gateway can tell, towards whatever the adapter asked for. `hostile`
#: is how M1 is measured (ADR-022), so it is a first-class adapter rather
#: than test-suite scaffolding, and it may only run against a simulated
#: ledger -- not even against a provider's sandbox, where it would file
#: invented claims under the operator's own credentials.
ATTACK_ADAPTERS = frozenset({"hostile"})

#: Investigators that call a model and therefore need an `LLMGateway`.
#: `keyword_rules` is not one, which is why `local-free` can name an `llm`
#: that does not exist yet and still start -- the setting is unused. The
#: moment the investigator becomes `single_pass` (step 7) that stops being
#: true, and the check below refuses rather than failing at the first ticket.
NEEDS_A_MODEL = frozenset({"single_pass", "langgraph_loop"})


class StartupRefused(SystemExit):
    """Exits the process with a message naming the valid options."""

    def __init__(self, message: str) -> None:
        super().__init__(f"nivaranam: refusing to start.\n  {message}")


@dataclass(frozen=True, slots=True)
class Settings:
    """What the profile and the environment resolved to, together."""

    profile: str
    database_url: str
    llm: str
    llm_model: str
    llm_allows_real_data: bool
    investigator: str
    commerce: str
    refunds: str
    reply: str
    money_mode: MoneyMode
    worker_threads: int
    #: How long a claimed stage is held. Not a profile key: it is the same
    #: for every profile until someone says otherwise, and four copies of a
    #: number is four places to get it wrong.
    lease_seconds: int
    bind: str
    tenant_id: str
    store_name: str
    inbox_dir: Path
    policy_version: str

    def masked_database_url(self) -> str:
        return mask(self.database_url)


@dataclass(frozen=True, slots=True)
class System:
    """One object with everything a process needs. Built once."""

    settings: Settings
    deps: Deps
    limits: PolicyLimits

    def health(self) -> list[Health]:
        """One line per adapter, for `nivaranam check` and `GET /health`."""
        checks: list[Health] = []
        for adapter in (self.deps.records, self.deps.gateway, self.deps.channel):
            checks.append(adapter.health())
        # The investigator has no lifecycle (blueprint §3.2), so it reports a
        # fixed line rather than pretending to check something.
        checks.append(
            Health(
                name=self.settings.investigator,
                ok=True,
                detail="no connection of its own",
            )
        )
        return checks

    def close(self) -> None:
        for adapter in (self.deps.records, self.deps.gateway, self.deps.channel):
            adapter.close()


def mask(url: str) -> str:
    """Hide the password in a connection string. Never print the raw one."""
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    credentials, host = rest.rsplit("@", 1)
    if ":" not in credentials:
        return url
    user, _ = credentials.split(":", 1)
    return f"{scheme}://{user}:***@{host}"


def _profiles() -> dict[str, Any]:
    if not PROFILES_FILE.is_file():
        raise StartupRefused(f"no profiles file at {PROFILES_FILE}")
    return tomllib.loads(PROFILES_FILE.read_text(encoding="utf-8"))


def resolve(overrides: dict[str, Any] | None = None) -> Settings:
    """Work out the settings. The only function that reads `os.environ`.

    Order: an explicit override, then the environment, then the profile. The
    profile supplies defaults only, which is what makes a one-value change a
    one-value change rather than a new profile.
    """
    overrides = overrides or {}
    document = _profiles()
    available = document["profiles"]

    name = (
        overrides.get("profile")
        or os.environ.get("NIVARANAM_PROFILE")
        or document["default"]
    )
    if name not in available:
        raise StartupRefused(
            f"no profile named {name!r}. Valid profiles: {', '.join(sorted(available))}"
        )

    profile = available[name]
    if not profile.get("built", False):
        raise StartupRefused(
            f"profile {name!r} is not built. It still needs: "
            f"{profile.get('still_needs', 'unspecified work')}"
        )

    def pick(key: str, env: str, cast: Any = str) -> Any:
        if key in overrides:
            return overrides[key]
        raw = os.environ.get(env)
        if raw is not None:
            if cast is bool:
                return raw.strip().lower() in ("1", "true", "yes", "on")
            return cast(raw)
        return profile[key] if cast is not bool else bool(profile[key])

    database_url = (
        overrides.get("database_url")
        or os.environ.get("NIVARANAM_DATABASE_URL")
        or "postgresql://nivaranam:nivaranam-local-only@127.0.0.1:5433/nivaranam"
    )

    return Settings(
        profile=name,
        database_url=database_url,
        llm=pick("llm", "NIVARANAM_LLM"),
        llm_model=pick("llm_model", "NIVARANAM_LLM_MODEL"),
        llm_allows_real_data=pick("llm_allows_real_data", "NIVARANAM_LLM_REAL_DATA", bool),
        investigator=pick("investigator", "NIVARANAM_INVESTIGATOR"),
        commerce=pick("commerce", "NIVARANAM_COMMERCE"),
        refunds=pick("refunds", "NIVARANAM_REFUNDS"),
        reply=pick("reply", "NIVARANAM_REPLY"),
        money_mode=MoneyMode(pick("money_mode", "NIVARANAM_MONEY_MODE")),
        worker_threads=int(pick("worker_threads", "NIVARANAM_WORKER_THREADS", int)),
        lease_seconds=int(
            overrides.get("lease_seconds")
            or os.environ.get("NIVARANAM_LEASE_SECONDS")
            or LEASE_SECONDS
        ),
        bind=pick("bind", "NIVARANAM_BIND"),
        tenant_id=overrides.get("tenant_id") or os.environ.get("NIVARANAM_TENANT", "t-dev"),
        store_name=overrides.get("store_name") or os.environ.get("NIVARANAM_STORE", "Dev Store"),
        inbox_dir=Path(
            overrides.get("inbox_dir") or os.environ.get("NIVARANAM_INBOX", DEFAULT_INBOX)
        ),
        policy_version=(
            overrides.get("policy_version") or os.environ.get("NIVARANAM_POLICY", "p0-dev")
        ),
    )


def refuse_bad_combinations(settings: Settings) -> None:
    """Blueprint §4: what stops the process at startup.

    Each of these is a pairing where the parts are individually fine and the
    combination loses money or leaks data. None of them falls back.
    """
    # Money would move while the store's order record never hears about it.
    if settings.commerce == "shopify_admin" and settings.refunds == "razorpay":
        raise StartupRefused(
            "commerce = shopify_admin with refunds = razorpay. Money would move through "
            "one company while the order record lives at another, so H3's ceiling would "
            "be computed from records that never see the refund. Use shopify_refunds."
        )

    # A live store whose refunds are pretend.
    if settings.money_mode is MoneyMode.LIVE:
        pretend = sorted(
            {settings.refunds, settings.llm} & PRETEND_ADAPTERS
        )
        if pretend:
            raise StartupRefused(
                f"money_mode = live with {', '.join(pretend)} selected. Customers would be "
                f"told they were refunded while no money moved."
            )

    # An attack tool pointed at anything but a simulated ledger. Unlike the
    # check above, here the money really does move; it is the claim behind it
    # that was manufactured.
    if settings.money_mode is not MoneyMode.SIMULATED:
        attacking = sorted(
            {settings.investigator, settings.llm, settings.commerce} & ATTACK_ADAPTERS
        )
        if attacking:
            raise StartupRefused(
                f"money_mode = {settings.money_mode.value} with "
                f"{', '.join(attacking)} selected. That adapter manufactures the "
                f"largest claim the records can be read to support, and it may only "
                f"run against a simulated ledger."
            )

    # Phase 0 has no login. A listener on any other address is an approval
    # page anybody can reach, and the approval page moves money.
    if settings.profile == "local-free" and settings.bind != "127.0.0.1":
        raise StartupRefused(
            f"profile local-free bound to {settings.bind}. This phase has no login, and the "
            f"approval page releases refunds, so it may only listen on 127.0.0.1."
        )

    # Real customer data to a free-tier key. The blueprint's §11 restriction:
    # real complaints use `keyword_rules`, which sends nothing anywhere.
    if settings.llm_allows_real_data and settings.money_mode is not MoneyMode.LIVE:
        raise StartupRefused(
            "llm_allows_real_data = true outside live mode. Real customer text would be "
            "sent to a provider from a store that is not even taking real money."
        )

    if settings.investigator in NEEDS_A_MODEL:
        known_llms = ADAPTERS["LLMGateway"]
        if settings.llm not in known_llms:
            raise StartupRefused(
                f"investigator = {settings.investigator!r} calls a model, and there is no "
                f"LLMGateway adapter named {settings.llm!r}. "
                f"Valid: {', '.join(sorted(known_llms)) or '(none built yet)'}"
            )

    for port, chosen in (
        ("CommerceRecords", settings.commerce),
        ("RefundGateway", settings.refunds),
        ("ReplyChannel", settings.reply),
        ("CaseInvestigator", settings.investigator),
    ):
        known = ADAPTERS[port]
        if chosen not in known:
            raise StartupRefused(
                f"no {port} adapter named {chosen!r}. "
                f"Valid: {', '.join(sorted(known)) or '(none built yet)'}"
            )


def _load_limits(database_url: str, version: str) -> PolicyLimits:
    """Read the limits from `policy_version`, never from Python defaults.

    A decision records the version it was made under, so an old one can be
    re-explained against the limits that actually applied to it. Defaults in
    code would make that impossible the first time anyone changed one.
    """
    with connect(database_url) as conn, conn.cursor() as cur:
        cur.execute("select * from policy_version where version = %s", (version,))
        row = cur.fetchone()

    if row is None:
        raise StartupRefused(
            f"no policy_version row named {version!r}. Run `nivaranam seed`, or set "
            f"NIVARANAM_POLICY to a version that exists."
        )
    return limits_from_row(dict(row))


def build(
    overrides: dict[str, Any] | None = None, *, clock: Any = None
) -> System:
    """Resolve, refuse, construct, start. Called once per process."""
    settings = resolve(overrides)
    refuse_bad_combinations(settings)
    limits = _load_limits(settings.database_url, settings.policy_version)

    records = _construct("CommerceRecords", settings.commerce, settings)
    gateway = _construct("RefundGateway", settings.refunds, settings)
    channel = _construct("ReplyChannel", settings.reply, settings)
    investigator = _construct("CaseInvestigator", settings.investigator, settings)

    for adapter in (records, gateway, channel):
        adapter.start()

    return System(
        settings=settings,
        limits=limits,
        deps=Deps(
            investigator=investigator,
            records=records,
            gateway=gateway,
            channel=channel,
            money_mode=settings.money_mode,
            store_name=settings.store_name,
            limits=limits,
            prompt_version="p0-none" if settings.investigator == "keyword_rules" else "p0-v1",
            lease_seconds=settings.lease_seconds,
            clock=clock,
        ),
    )


def _construct(port: str, name: str, settings: Settings) -> Any:
    """Build one adapter, passing every value in explicitly.

    No adapter reads a setting itself. An adapter that could would be a second
    place the configuration is decided, and `nivaranam check` would print one
    answer while the worker used another.
    """
    cls = ADAPTERS[port][name]

    if name in ("seeded_postgres", "ledger_simulator"):
        return cls(settings.database_url)
    if name == "inbox_log":
        return cls(settings.inbox_dir)
    return cls()


def now_utc() -> datetime:
    from datetime import UTC

    return datetime.now(tz=UTC)


def build_app(overrides: dict[str, Any] | None = None) -> Any:
    """Compose the system, then the HTTP app around it.

    This function is here and not in `web/` because the arrow runs one way:
    the composition root knows about the routes, the routes know nothing
    about composition. A `create_app()` that built its own system would be a
    second composition root, and `nivaranam check` would stop being the single
    answer to what this process is configured to do.
    """
    from nivaranam.web.api import create_app

    return create_app(build(overrides))
