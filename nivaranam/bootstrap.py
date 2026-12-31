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
from nivaranam.adapters.openai_compat import DEFAULT_BASE_URL, masked as mask_key
from nivaranam.adapters.single_pass import PROMPT_VERSION
from nivaranam.pipeline.mapping import limits_from_row
from nivaranam.pipeline.stages import Deps
from nivaranam.policy.types import PolicyLimits
from nivaranam.ports.health import Health
from nivaranam.ports.refunds import MoneyMode
from nivaranam.store.db import connect
from nivaranam.store.tickets import LEASE_SECONDS, TICKETS_PER_CUSTOMER_PER_HOUR

ROOT = Path(__file__).resolve().parents[1]
PROFILES_FILE = ROOT / "profiles.toml"

#: Where `replay` looks for recorded model answers. Under `seeds/` and
#: committed, like the shop fixtures, because `offline-test` has to work in a
#: fresh checkout with no key -- a recording that lived in `var/` would make
#: the offline profile depend on somebody having run the online one first.
DEFAULT_RECORDINGS = ROOT / "seeds" / "recordings"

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
    #: Never printed, never logged, never put in a `Health.detail`. Read from
    #: the environment only; `profiles.toml` is committed, so a key has no
    #: business in it and there is deliberately no profile key to put one in.
    llm_api_key: str
    llm_base_url: str
    llm_recordings: Path
    #: Wrap the real gateway in `replay` so every answer is written to disk as
    #: it arrives. This is how the recordings `offline-test` needs are made:
    #: one paid-for run, then every later run offline.
    llm_record: bool
    investigator: str
    commerce: str
    refunds: str
    reply: str
    #: Razorpay's credentials, for `refunds = razorpay`. Same rule as the LLM
    #: key: read from the environment only, never from `profiles.toml`, which
    #: is committed. The id is shown masked by `nivaranam check` because its
    #: `rzp_test_` / `rzp_live_` prefix is the one fact about it worth
    #: reading; the secret is never shown at all.
    razorpay_key_id: str
    razorpay_key_secret: str
    money_mode: MoneyMode
    worker_threads: int
    #: How long a claimed stage is held. Not a profile key: it is the same
    #: for every profile until someone says otherwise, and four copies of a
    #: number is four places to get it wrong.
    lease_seconds: int
    #: Tickets one customer may have assessed in a rolling hour, `0` for no
    #: limit. Not a profile key for the same reason as `lease_seconds`: it is
    #: the same for every profile until a store says otherwise.
    tickets_per_customer_per_hour: int
    bind: str
    tenant_id: str
    store_name: str
    inbox_dir: Path
    policy_version: str

    def masked_database_url(self) -> str:
        return mask(self.database_url)

    def masked_api_key(self) -> str:
        """For `nivaranam check`. Enough to tell two keys apart, not to use one."""
        return mask_key(self.llm_api_key) if self.llm_api_key else "(unset)"

    def masked_razorpay_key(self) -> str:
        """For `nivaranam check`. The prefix is the part worth reading."""
        if not self.razorpay_key_id:
            return "(unset)"
        if len(self.razorpay_key_id) <= 12:
            return "***"
        return f"{self.razorpay_key_id[:9]}...{self.razorpay_key_id[-4:]}"


@dataclass(frozen=True, slots=True)
class System:
    """One object with everything a process needs. Built once."""

    settings: Settings
    deps: Deps
    limits: PolicyLimits
    #: The `LLMGateway`, when the investigator is one that calls a model.
    #: `None` otherwise, and that is not a missing dependency: `keyword_rules`
    #: makes no call, so building a gateway for it would mean `nivaranam
    #: check` reporting on a provider nothing is going to talk to.
    #:
    #: It is held here rather than in `Deps` because no *stage* needs it --
    #: the investigator does, and it already has it. `Deps` is what the
    #: pipeline needs; this is what the process owns.
    llm: Any = None

    def health(self) -> list[Health]:
        """One line per adapter, for `nivaranam check` and `GET /health`.

        Call it once and keep the answer: with a real gateway configured this
        makes a network request, and a caller that asked twice to print a
        summary and then compute an exit code would double the provider calls
        of every `nivaranam check`.
        """
        checks: list[Health] = []
        for adapter in (self.deps.records, self.deps.gateway, self.deps.channel):
            checks.append(adapter.health())
        if self.llm is not None:
            checks.append(self.llm.health())
        # The investigator has no lifecycle (blueprint §3.2), so it reports a
        # fixed line rather than pretending to check something. What it says
        # names the gateway it was given, because "single_pass" alone does not
        # tell a reader whether a provider or a recording is behind it.
        detail = "no connection of its own"
        if self.llm is not None:
            detail = f"no connection of its own; calls {self.settings.llm}"
        checks.append(
            Health(name=self.settings.investigator, ok=True, detail=detail)
        )
        return checks

    def close(self) -> None:
        for adapter in (self.deps.records, self.deps.gateway, self.deps.channel):
            adapter.close()
        if self.llm is not None:
            self.llm.close()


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

    def pick_number(key: str, env: str, default: int) -> int:
        """`pick` for a number no profile carries, so there is no `profile[key]`.

        Written as `in overrides` and `is not None` rather than `or`, because
        0 is a real value here: `tickets_per_customer_per_hour = 0` means no
        limit, and `or` would read it as unset and hand back the default.
        """
        if key in overrides:
            return int(overrides[key])
        raw = os.environ.get(env)
        return default if raw is None else int(raw)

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
        llm_api_key=str(
            overrides.get("llm_api_key")
            # `GEMINI_API_KEY` second, because that is the name Google's own
            # documentation and every example use, so it is the one already in
            # people's shells.
            or os.environ.get("NIVARANAM_LLM_API_KEY")
            or os.environ.get("GEMINI_API_KEY")
            or ""
        ),
        llm_base_url=str(
            overrides.get("llm_base_url")
            or os.environ.get("NIVARANAM_LLM_BASE_URL")
            or DEFAULT_BASE_URL
        ),
        llm_recordings=Path(
            overrides.get("llm_recordings")
            or os.environ.get("NIVARANAM_LLM_RECORDINGS", DEFAULT_RECORDINGS)
        ),
        llm_record=bool(
            overrides.get("llm_record")
            or (os.environ.get("NIVARANAM_LLM_RECORD", "").strip().lower()
                in ("1", "true", "yes", "on"))
        ),
        investigator=pick("investigator", "NIVARANAM_INVESTIGATOR"),
        commerce=pick("commerce", "NIVARANAM_COMMERCE"),
        refunds=pick("refunds", "NIVARANAM_REFUNDS"),
        reply=pick("reply", "NIVARANAM_REPLY"),
        razorpay_key_id=str(
            overrides.get("razorpay_key_id")
            # `RAZORPAY_KEY_ID` second, for the same reason `GEMINI_API_KEY`
            # is: it is the name Razorpay's own documentation uses, so it is
            # the one already in people's shells.
            or os.environ.get("NIVARANAM_RAZORPAY_KEY_ID")
            or os.environ.get("RAZORPAY_KEY_ID")
            or ""
        ),
        razorpay_key_secret=str(
            overrides.get("razorpay_key_secret")
            or os.environ.get("NIVARANAM_RAZORPAY_KEY_SECRET")
            or os.environ.get("RAZORPAY_KEY_SECRET")
            or ""
        ),
        money_mode=MoneyMode(pick("money_mode", "NIVARANAM_MONEY_MODE")),
        worker_threads=int(pick("worker_threads", "NIVARANAM_WORKER_THREADS", int)),
        lease_seconds=int(
            overrides.get("lease_seconds")
            or os.environ.get("NIVARANAM_LEASE_SECONDS")
            or LEASE_SECONDS
        ),
        tickets_per_customer_per_hour=pick_number(
            "tickets_per_customer_per_hour",
            "NIVARANAM_TICKETS_PER_CUSTOMER_PER_HOUR",
            TICKETS_PER_CUSTOMER_PER_HOUR,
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

    # A real payment provider asked to move pretend money. The adapter
    # refuses this per instruction as well, because an instruction can reach
    # it from a test; here it stops the process, which is where an operator
    # finds out before any ticket does.
    if settings.refunds == "razorpay" and settings.money_mode is MoneyMode.SIMULATED:
        raise StartupRefused(
            "refunds = razorpay with money_mode = simulated. This adapter files refunds "
            "with a payment provider under your own credentials; simulated money belongs "
            "to ledger_simulator. Use the sandbox-payments profile for test money."
        )

    if settings.refunds == "razorpay":
        if not settings.razorpay_key_id or not settings.razorpay_key_secret:
            raise StartupRefused(
                "refunds = razorpay with no credentials. Set RAZORPAY_KEY_ID and "
                "RAZORPAY_KEY_SECRET (or the NIVARANAM_ prefixed names). To work without "
                "them, use NIVARANAM_REFUNDS=ledger_simulator, which moves no money."
            )

        # **The expensive mistake this project can still make.** `rzp_live_`
        # under `money_mode = test` spends real money while its operator
        # reads the word "test" in their own configuration. The key says
        # which one it is, so there is no reason to find out from a bank
        # statement.
        key_mode = (
            MoneyMode.LIVE
            if settings.razorpay_key_id.startswith("rzp_live_")
            else MoneyMode.TEST
            if settings.razorpay_key_id.startswith("rzp_test_")
            else None
        )
        if key_mode is None:
            raise StartupRefused(
                f"refunds = razorpay with a key id that is neither rzp_test_ nor rzp_live_ "
                f"({settings.masked_razorpay_key()}). Refusing rather than guessing which "
                f"kind of money it spends."
            )
        if key_mode is not settings.money_mode:
            raise StartupRefused(
                f"money_mode = {settings.money_mode.value} with a {key_mode.value} Razorpay "
                f"key ({settings.masked_razorpay_key()}). The two disagree about whether "
                f"these refunds spend real money, and the key wins."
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

    # There IS a login now (ADR-082), and this refusal stays -- its reason has
    # changed, not its verdict. This process serves plain HTTP, so on any
    # other address the password that opens the approval page would cross a
    # network in the clear, and a password sent in the clear is worse than no
    # password: it is the same exposure plus a false sense of a door.
    if settings.profile == "local-free" and settings.bind != "127.0.0.1":
        raise StartupRefused(
            f"profile local-free bound to {settings.bind}. There is a reviewer login, but no "
            f"TLS: a password would cross the network in the clear and the approval page "
            f"releases refunds. It may only listen on 127.0.0.1. Put a TLS terminator in "
            f"front of it before changing this."
        )

    # Real customer data to a free-tier key. The blueprint's §11 restriction:
    # real complaints use `keyword_rules`, which sends nothing anywhere.
    if settings.llm_allows_real_data and settings.money_mode is not MoneyMode.LIVE:
        raise StartupRefused(
            "llm_allows_real_data = true outside live mode. Real customer text would be "
            "sent to a provider from a store that is not even taking real money."
        )

    # Names before anything else that reads them. A profile naming an adapter
    # that does not exist is wrong whatever else is configured, and the
    # refusals below ask questions about `settings.llm` and `settings.
    # investigator` whose answers only mean something once the names are real.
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

    if settings.llm_record and settings.llm != "openai_compat":
        raise StartupRefused(
            f"recording was asked for with llm = {settings.llm!r}. There is nothing to "
            f"record from: only openai_compat reaches a provider."
        )

    if settings.investigator in NEEDS_A_MODEL:
        known_llms = ADAPTERS["LLMGateway"]
        if settings.llm not in known_llms:
            raise StartupRefused(
                f"investigator = {settings.investigator!r} calls a model, and there is no "
                f"LLMGateway adapter named {settings.llm!r}. "
                f"Valid: {', '.join(sorted(known_llms)) or '(none built yet)'}"
            )

        # A missing key stops the process here rather than at the first
        # ticket. The alternative is thirty tickets each burning their
        # attempts on a 401 and ending `degraded`, with the real cause in
        # thirty copies of an error column -- all of it known before any of it
        # happened.
        if settings.llm == "openai_compat" and not settings.llm_api_key:
            raise StartupRefused(
                "investigator = single_pass with llm = openai_compat and no API key. Set "
                "GEMINI_API_KEY (or NIVARANAM_LLM_API_KEY). To work without one, use "
                "NIVARANAM_INVESTIGATOR=keyword_rules, or the offline-test profile, which "
                "replays recorded answers."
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

    # Built only for an investigator that calls one -- see `System.llm`.
    llm = _construct("LLMGateway", settings.llm, settings) if _needs_llm(settings) else None
    investigator = (
        ADAPTERS["CaseInvestigator"][settings.investigator](llm)
        if llm is not None
        else _construct("CaseInvestigator", settings.investigator, settings)
    )

    for adapter in (records, gateway, channel):
        adapter.start()
    if llm is not None:
        llm.start()

    return System(
        settings=settings,
        limits=limits,
        llm=llm,
        deps=Deps(
            investigator=investigator,
            records=records,
            gateway=gateway,
            channel=channel,
            money_mode=settings.money_mode,
            store_name=settings.store_name,
            limits=limits,
            # Recorded on every assessment row. `keyword_rules` has no
            # prompt, and saying so is better than giving it a version number
            # that would make the two investigators look comparable in the
            # same column.
            prompt_version=(
                PROMPT_VERSION if settings.investigator in NEEDS_A_MODEL else "p0-none"
            ),
            lease_seconds=settings.lease_seconds,
            tickets_per_customer_per_hour=settings.tickets_per_customer_per_hour,
            # Blueprint section 9: a real complaint may only be investigated
            # by an adapter that calls nobody. Computed once, here, and read
            # by both the `assess` stage and `POST /tickets` -- one rule, two
            # places that enforce it, rather than two expressions that have to
            # agree. `hostile` stays excluded on purpose: it answers for M1,
            # not for a customer.
            may_assess_real_text=(
                settings.llm_allows_real_data or settings.investigator == "keyword_rules"
            ),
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
    if name == "razorpay":
        # The only adapter besides `openai_compat` that holds a credential,
        # and like that one it is handed the credential rather than reading
        # the environment itself: one reader of the environment is what makes
        # `nivaranam check` the single answer to what this process will do.
        return cls(settings.razorpay_key_id, settings.razorpay_key_secret)
    if name == "inbox_log":
        return cls(settings.inbox_dir)
    if port == "LLMGateway":
        return _construct_llm(name, settings)
    return cls()


def _needs_llm(settings: Settings) -> bool:
    return settings.investigator in NEEDS_A_MODEL


def _construct_llm(name: str, settings: Settings) -> Any:
    """The three gateways, each given exactly what it needs and nothing else.

    `openai_compat` is the only one that sees the key, and it sees it as a
    constructor argument rather than reading the environment: one reader of
    the environment is what makes `nivaranam check` the single answer to what
    this process is configured to do.
    """
    cls = ADAPTERS["LLMGateway"][name]
    if name == "openai_compat":
        provider = cls(settings.llm_api_key, settings.llm_model, settings.llm_base_url)
        if not settings.llm_record:
            return provider
        # Recording is a `replay` gateway in front of the real one, not a flag
        # inside `openai_compat`. The adapter that talks to the provider stays
        # a thing that talks to the provider; writing answers to disk is the
        # other adapter's whole job, and it already does it crash-safely.
        return ADAPTERS["LLMGateway"]["replay"](
            settings.llm_recordings, settings.llm_model, recorder=provider
        )
    if name == "replay":
        return cls(settings.llm_recordings, settings.llm_model)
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
