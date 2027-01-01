"""`nivaranam <command>`.

Thin. Every command either calls `bootstrap.build()` -- the composition root,
which is the only thing that reads the environment and resolves a profile --
or does one piece of database housekeeping that exists before a profile does
(`migrate`, `seed`, `rebuild`).

`nivaranam check` runs exactly the code the worker and the API run, and prints
what it resolved with secrets masked. That is how "what is this system
actually configured to do?" has one answer rather than four.
"""

import argparse
import getpass
import json
import os
import sys
import time
from pathlib import Path

from nivaranam import settle
from nivaranam.bootstrap import build, resolve
from nivaranam.evaluate import TicketResult, run as run_evaluation
from nivaranam.mcp_door import READ_ONLY_TOOLS, build_server
from nivaranam.pipeline.worker import Worker, drain
from nivaranam.ports.errors import PortError
from nivaranam.store import audit
from nivaranam.store.db import connection
from nivaranam.store.import_csv import RefusedToImport, import_files
from nivaranam.store.migrate import MigrationDrift, apply_pending, applied
from nivaranam.store.rebuild import rebuild
from nivaranam.store.reviewers import (
    RefusedToAdd,
    add,
    disable,
    enable,
    everyone,
    set_password,
)
from nivaranam.policy.types import PolicyLimits
from nivaranam.store.seed import SETS, RefusedToSeed, TicketSet, seed
from nivaranam.store.stores import MONEY_MODES, RefusedToRegister, register
from nivaranam.showcase import SHOWCASE_PREFIX, RefusedToShowcase, build_showcase
from nivaranam.storefront import RefusedToSimulate, run as run_storefront
from nivaranam.storefront.web import STATIC_DIR as SHOWCASE_STATIC
from nivaranam.web.api import STATIC, create_app

ENV_DATABASE_URL = "NIVARANAM_DATABASE_URL"


def database_url() -> str:
    url = os.environ.get(ENV_DATABASE_URL)
    if not url:
        raise SystemExit(
            f"{ENV_DATABASE_URL} is not set. Copy .env.example to .env, or export it:\n"
            f"  export {ENV_DATABASE_URL}="
            f"postgresql://nivaranam:...@127.0.0.1:5433/nivaranam"
        )
    return url


def mask(url: str) -> str:
    """Hide the password. `nivaranam check` prints this."""
    if "@" not in url or "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:***@{host}"


def cmd_migrate(args: argparse.Namespace) -> int:
    with connection(database_url()) as conn:
        try:
            done = apply_pending(conn)
        except MigrationDrift as exc:
            print(f"migration drift: {exc}", file=sys.stderr)
            return 1
        conn.commit()

    if done:
        for filename in done:
            print(f"applied {filename}")
    else:
        print("already up to date")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Check every refund against the rules, in SQL, without the policy.

    Exits non-zero on any violation, so it can be the last line of a test run
    or a cron job. The refund count is printed next to the violation count
    because "0 violations" is not a result on its own -- a run that paid
    nothing at all would print the same thing while proving nothing.
    """
    with connection(database_url()) as conn:
        found = audit.violations(conn, args.tenant)
        looked_at = audit.refunds_audited(conn, args.tenant)

    if not found:
        print(f"{looked_at} refund(s) audited, 0 outside policy")
        return 0

    hard = [v for v in found if v.severity == "hard"]
    for violation in found:
        print(violation, file=sys.stderr)

    print(
        f"\n{looked_at} refund(s) audited, {len(found)} outside policy "
        f"({len(hard)} hard, {len(found) - len(hard)} soft).",
        file=sys.stderr,
    )
    return 1


def cmd_settle(args: argparse.Namespace) -> int:
    """Finish the refunds the gateway only accepted.

    The worker already does this whenever it has nothing to claim, so this
    command is for the two cases where that is not enough: no worker is
    running, and somebody wants to see what the sweep found rather than read
    it out of the events table.
    """
    system = build()
    try:
        with connection(database_url()) as conn:
            swept = settle.sweep(
                conn,
                system.deps.gateway,
                system.settings.tenant_id,
                settle_after_seconds=args.after,
            )
    finally:
        system.close()

    print(f"asked about      {swept.asked} accepted refund(s)")
    print(f"now succeeded    {swept.succeeded}")
    print(f"now failed       {swept.failed}")
    print(f"still pending    {swept.still_pending}")
    print(f"gateway unreachable  {swept.unreachable}")

    if swept.disowned:
        print(
            f"\n{len(swept.disowned)} refund(s) the gateway accepted and no longer lists: "
            f"{', '.join(str(i) for i in swept.disowned)}.\nNot released -- money stays "
            f"counted as out until a person settles the disagreement.",
            file=sys.stderr,
        )
        return 1

    if swept.failed:
        print(
            f"\n{swept.failed} refund(s) the gateway failed after accepting. The customer "
            f"was told the money was on its way, so each needs a person: see the "
            f"refund_failed_after_accept events.\nThe money is already back in the "
            f"order's headroom -- a failed refund releases its counters with its row "
            f"(ADR-063) -- so what is owed here is an answer, not a rebuild.",
            file=sys.stderr,
        )
        return 1

    return 0


def cmd_rebuild(args: argparse.Namespace) -> int:
    with connection(database_url()) as conn:
        report = rebuild(conn, check_only=args.check)

    if report.agrees:
        print("every derived counter agrees with its source rows")
        return 0

    for disagreement in report.disagreements:
        print(disagreement, file=sys.stderr)

    if args.check:
        print(
            f"\n{len(report.disagreements)} counter(s) disagree. Stop the worker, then run "
            f"`nivaranam rebuild` without --check.",
            file=sys.stderr,
        )
        return 1

    print(f"\nrepaired {report.repaired} counter(s)")
    return 0


def _add_set_argument(parser: argparse.ArgumentParser) -> None:
    """`--set dev|test`, with `dev` the default everywhere.

    The default is the tuned-against set on purpose: a command that seeds or
    scores the frozen hundred has to say so out loud, because the whole value
    of that set is that nothing happens to it by accident.
    """
    parser.add_argument(
        "--set",
        dest="ticket_set",
        choices=sorted(SETS),
        default="dev",
        help="which labelled set: dev (30 development tickets, tuned against) or "
        "test (the frozen 100, Phase 1's measurement set)",
    )


def _ticket_set(args: argparse.Namespace) -> TicketSet:
    return SETS[getattr(args, "ticket_set", "dev")]


def cmd_seed(args: argparse.Namespace) -> int:
    """Load one labelled set: its store, its tickets and its refund history.

    `--set dev` is the 30 development tickets in `t-dev`; `--set test` is the
    frozen hundred in `t-test`. They are different tenants so that neither can
    move a figure the other's labels assume, and the set is printed because
    "seeded 95 orders" reads the same for either.
    """
    ticket_set = _ticket_set(args)
    with connection(database_url()) as conn:
        try:
            report = seed(conn, ticket_set=ticket_set)
        except RefusedToSeed as exc:
            print(f"refused to seed: {exc}", file=sys.stderr)
            return 1
        conn.commit()

    print(f"set               {report.set_name}")
    print(f"tenant            {report.tenant_id}")
    print(f"orders            {report.orders}")
    print(f"tickets           {report.tickets}")
    print(f"history refunds   {report.history_refunds}")
    print("\nSafe to run again: every insert is on-conflict-do-nothing.")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    """Read a seller's CSV export into the store's own records.

    All of it or none of it: `import_files` does not commit, so a refusal on
    the last row of the last file leaves the store as it was found. Which is
    the point -- an order whose lines arrived but whose payments did not reads
    to H3 like an order that was never paid for.
    """
    paths = [Path(name) for name in args.files]
    # `resolve`, not `build`: an import needs the tenant id and nothing else.
    # Composing the system would construct a gateway and refuse to start
    # without an API key -- for a command that never goes near a model.
    tenant_id = args.tenant or resolve().tenant_id
    with connection(database_url()) as conn:
        try:
            report = import_files(conn, tenant_id, paths)
        except RefusedToImport as exc:
            print(f"refused to import: {exc}", file=sys.stderr)
            return 1
        conn.commit()

    for path, shape, written, _ in report.files:
        print(f"  {shape:16} {written:5} row(s)  {path}")
    print(f"\n{report.written} row(s) written into the store for {tenant_id}.")
    if report.unknown_orders:
        print(
            "\nLines reference orders this store does not have: "
            + ", ".join(report.unknown_orders)
            + "\nImport the orders file too, or those lines will never be read."
        )
    print("Safe to run again: a re-export of the same orders changes nothing.")
    return 0


def cmd_store(args: argparse.Namespace) -> int:
    """Register a store, and the limits it runs under.

    The one command that creates a store the seeder may not: `seed` refuses
    any tenant whose money is not `simulated`, and a Razorpay sandbox store
    moves test money against real payment ids. Without this, `nivaranam
    import` wrote a seller's orders into a database that had never heard of
    their store and the first ticket failed on a foreign key.

    The limits come from `PolicyLimits`, the defaults the policy code was
    written around, because a brand new store has no seed file to read them
    from. `nivaranam check` prints which version is in force.
    """
    limits = PolicyLimits()
    policy = {
        "version": args.policy or resolve().policy_version,
        # Not a field of `PolicyLimits`: the policy computes in paise and
        # never converts, so the currency is the store's, not the rules'.
        "currency": args.currency,
        "auto_refund_ceiling_paise": limits.auto_refund_ceiling_paise,
        "unprovable_ceiling_paise": limits.unprovable_ceiling_paise,
        "unprovable_daily_store_cap_paise": limits.unprovable_daily_store_cap_paise,
        "unprovable_window_days": limits.unprovable_window_days,
        "damage_claim_window_days": limits.damage_claim_window_days,
        "customer_refund_window_days": limits.customer_refund_window_days,
        "max_refunds_in_window": limits.max_refunds_in_window,
        "not_delivered_grace_days": limits.not_delivered_grace_days,
    }
    tenant_id = args.tenant or resolve().tenant_id
    with connection(database_url()) as conn:
        try:
            store = register(
                conn,
                tenant_id=tenant_id,
                name=args.name or tenant_id,
                money_mode=args.money_mode,
                policy=policy,
            )
        except RefusedToRegister as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        conn.commit()

    print(f"store           {store.tenant_id} ({store.name})")
    print(f"money           {store.money_mode}")
    print(f"policy          {store.policy_version}")
    print("created" if store.created else "already there; nothing changed")
    return 0


def cmd_storefront(args: argparse.Namespace) -> int:
    """Put a day's worth of pretend shopping into a pretend store.

    Every number this project publishes came out of a frozen JSON file, which
    is correct for scoring and useless for showing: a queue that exists the
    moment you seed it reads as the fixture it is. This books orders over the
    last few weeks, ships them, and has some of those customers write in -- the
    same records arriving in the order a shop produces them.

    It cannot touch M14. Tickets are written `synthetic`, which is the column
    that metric counts, and the store must already be registered with simulated
    money or the command refuses. Nor does it close weakness 11.5: the wording
    is the rules' author's, so it is traffic, not an outside opinion.
    """
    tenant_id = args.tenant or resolve().tenant_id
    with connection(database_url()) as conn:
        try:
            report = run_storefront(
                conn,
                tenant_id=tenant_id,
                orders=args.orders,
                complaints=args.complaints,
                days=args.days,
                customers=args.customers,
                seed=args.seed,
            )
        except RefusedToSimulate as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        conn.commit()

    for line in report.lines():
        print(line)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    """What is this system actually configured to do?

    Composes the real system and asks each adapter, rather than describing
    what the configuration is supposed to mean. A `check` that printed the
    settings without building anything would pass with an adapter that cannot
    connect, which is the one case it exists for.
    """
    url = database_url()
    print(f"database        {mask(url)}")

    with connection(url) as conn:
        print(f"migrations      {', '.join(applied(conn)) or 'none applied'}")
        with conn.cursor() as cur:
            cur.execute("select version() as v")
            row = cur.fetchone()
            print(f"server          {row['v'].split(' on ')[0] if row else 'unknown'}")
            # M14, printed by this command per the blueprint's measurement plan.
            cur.execute("select count(*) as n from tenant where money_mode = 'live'")
            row = cur.fetchone()
            print(f"live stores     {row['n'] if row else 0}")
            cur.execute("select count(*) as n from ticket where data_origin = 'real'")
            row = cur.fetchone()
            print(f"real tickets    {row['n'] if row else 0}")
            cur.execute(
                "select count(*) as n from ticket_stage where status in ('pending', 'running')"
            )
            row = cur.fetchone()
            print(f"work waiting    {row['n'] if row else 0} stage(s)")
            # Refunds the gateway took and has not finished (ADR-061). The
            # worker sweeps these when idle; printing them is how a person
            # sees that a provider is sitting on something.
            cur.execute(
                "select count(*) as n from refund where state = 'accepted'"
            )
            row = cur.fetchone()
            print(f"refunds pending {row['n'] if row else 0} accepted, not finished")

    try:
        system = build()
    except SystemExit as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 1

    try:
        settings = system.settings
        print(f"profile         {settings.profile} (money_mode={settings.money_mode.value})")
        print(f"investigator    {settings.investigator}")
        if system.llm is not None:
            print(f"llm             {settings.llm} / {settings.llm_model}")
            print(f"llm key         {settings.masked_api_key()}")
        print(f"commerce        {settings.commerce}")
        print(f"refunds         {settings.refunds}")
        if settings.refunds == "razorpay":
            # The prefix is the whole point of printing it: it is the one
            # place an operator can read whether this process is about to
            # spend real money.
            print(f"razorpay key    {settings.masked_razorpay_key()}")
        print(f"reply           {settings.reply} -> {settings.inbox_dir}")
        print(f"policy          {system.limits.version}")
        print(f"worker threads  {settings.worker_threads}")
        rate = settings.tickets_per_customer_per_hour
        print(
            f"rate limit      {rate} tickets/customer/hour"
            if rate > 0
            else "rate limit      none"
        )
        print(f"bind            {settings.bind}")
        # A desk nobody can sign in to is a configuration fact, and this is
        # the command whose job is to report those. Counted here rather than
        # in the block above because it is per-store, and the store is only
        # known once the system has resolved.
        with connection(url) as conn:
            people = [person for person in everyone(conn, settings.tenant_id) if not person.disabled]
        print(
            f"reviewers       {len(people)} account(s) for {settings.tenant_id}"
            if people
            else f"reviewers       none for {settings.tenant_id} -- nobody can sign in to the desk; "
            f"`nivaranam reviewer add <email>`"
        )
        # Asked once and kept. With a provider configured this makes a network
        # request, and asking twice -- once to print, once to decide the exit
        # code -- would double the provider calls of every `check`.
        checks = system.health()
        print("\nadapters")
        for health in checks:
            mark = "ok  " if health.ok else "FAIL"
            print(f"  {mark} {health.name:20} {health.detail}")
        return 0 if all(h.ok for h in checks) else 1
    finally:
        system.close()


def cmd_evaluate(args: argparse.Namespace) -> int:
    """Run a labelled set through the configured investigator.

    This is step 7's done-condition on `--set dev` and Phase 1's M3 to M8 on
    `--set test`. It composes the real system, so what it measures is what
    `nivaranam run` would do with the same configuration -- not a copy of the
    pipeline assembled for measuring.

    The score is printed next to the keyword baseline on purpose. The number
    that decides whether the model has earned its place is the gap between the
    two, not the model's figure on its own (blueprint Phase 1).

    **The set carries its own tenant and its own policy version**, and both are
    pushed into the composition as overrides rather than being assumed. Scoring
    the frozen hundred against `t-dev`'s records would read every order as
    missing and report a hundred denials as the model's fault.
    """
    ticket_set = _ticket_set(args)
    tickets = json.loads(ticket_set.tickets.read_text(encoding="utf-8"))["tickets"]
    if args.limit:
        tickets = tickets[: args.limit]

    overrides: dict[str, object] = {
        "tenant_id": ticket_set.tenant_id(),
        "policy_version": ticket_set.policy_version(),
    }
    if args.investigator:
        overrides["investigator"] = args.investigator
    if args.record:
        overrides["llm_record"] = True

    system = build(overrides)
    settings = system.settings
    try:
        _refuse_a_dirty_store(settings.tenant_id)
    except SystemExit:
        system.close()
        raise
    gateway_name = settings.llm if system.llm is not None else "(no model)"
    if settings.llm_record:
        gateway_name += " (recording)"

    print(
        f"evaluating the {ticket_set.name} set: {len(tickets)} ticket(s), "
        f"tenant={settings.tenant_id} policy={settings.policy_version}"
    )
    print(
        f"  investigator={settings.investigator} gateway={gateway_name} "
        f"model={settings.llm_model} prompt={system.deps.prompt_version}"
    )
    if args.rpm:
        print(f"pacing at {args.rpm} request(s) a minute")

    def say(result: TicketResult) -> None:
        if result.errored:
            mark = "ERR "
        elif result.fully_correct:
            mark = "ok  "
        else:
            mark = "MISS"
        detail = result.error or (
            f"claim {result.want_claim}->{result.got_claim}, "
            f"outcome {result.want_outcome}->{result.got_outcome}, "
            f"amount {result.want_amount_paise}->{result.got_amount_paise}"
        )
        again = "" if result.attempts == 1 else f" [{result.attempts} attempts]"
        print(f"  {mark} {result.id:8} {detail}{again}")

    def retrying(ticket_id: str, attempt: int, exc: PortError) -> None:
        """Say it out loud. A retried call is spent allowance, not a free fix."""
        print(f"  ..   {ticket_id:8} attempt {attempt} gave up, retrying: {exc}")

    with connection(database_url()) as conn:
        report = run_evaluation(
            conn=conn,
            records=system.deps.records,
            investigator=system.deps.investigator,
            tickets=tickets,
            tenant_id=settings.tenant_id,
            limits=system.limits,
            gateway=gateway_name,
            prompt_version=system.deps.prompt_version,
            requests_per_minute=args.rpm,
            on_ticket=say,
            on_retry=retrying,
        )
    system.close()

    counts, cost = report.counts(), report.cost()
    print(
        f"\nclaim type {counts['claim_type_correct']}/{counts['of']}  "
        f"outcome {counts['outcome_correct']}/{counts['of']}  "
        f"fully correct {counts['fully_correct']}/{counts['of']}  "
        f"errored {counts['errored']}"
    )
    print(
        f"requests {cost['requests']}  tokens in {cost['tokens_in']} out "
        f"{cost['tokens_out']}  assess p50 {cost['assess_p50_ms']} ms  "
        f"p95 {cost['assess_p95_ms']} ms"
    )
    if "replay" in gateway_name and not settings.llm_record:
        print(
            "latency above is replayed from the recordings and measures nothing "
            "on this machine. M8 needs a live run."
        )
    if report.stopped_early:
        print(f"stopped early: {report.stopped_early}", file=sys.stderr)

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report.as_dict(), indent=2) + "\n", encoding="utf-8")
        print(f"report written to {out}")

    # Non-zero only when the run did not happen, never because a score was
    # low: this command reports a measurement and a measurement does not fail.
    return 1 if report.stopped_early or counts["of"] == 0 else 0


def _refuse_a_dirty_store(tenant_id: str) -> None:
    """A score computed against a store that has already paid refunds is wrong.

    The policy reads the ledger: how much of this order is already refunded
    (H3), how many refunds this customer has had in the window (S4), how much
    of today's unprovable allowance is gone (S2). So a store that a worker has
    already run tickets through answers the same thirty tickets differently --
    measured here, `keyword_rules` scored 19 of 30 on outcomes against a
    development database with 33 processed stages in it, and 29 of 30 on a
    clean one. Neither number is a bug in the adapter. The first is a bug in
    the measurement.

    Nothing about that is visible in the output, which is why this refuses
    rather than warns. It is the same hazard ADR-020 dealt with for the test
    suite: a measurement sharing a database with a demonstration.

    What counts as dirty is "a decision some worker made", not "any decision at
    all". `nivaranam seed` deliberately writes four complete refund chains from
    before this development set existed, so that S2 and S4 have a history to
    count -- a fresh store is supposed to hold those, and counting them as
    pollution refused every store including the correct one. They are told
    apart by the `seed-history-` prefix the seeder gives their tickets.

    No `--anyway` flag. The number this command exists to produce is either
    trustworthy or absent.
    """
    with connection(database_url()) as conn, conn.cursor() as cur:
        cur.execute(
            "select count(*) filter (where d.id is not null) as decisions, "
            "       count(r.id) as refunds "
            "from decision d "
            "join ticket t on t.id = d.ticket_id and t.tenant_id = d.tenant_id "
            "left join refund r on r.decision_id = d.id and r.tenant_id = d.tenant_id "
            "where d.tenant_id = %s and t.external_id not like 'seed-history-%%'",
            (tenant_id,),
        )
        row = cur.fetchone()

    if row is None or (row["decisions"] == 0 and row["refunds"] == 0):
        return

    raise SystemExit(
        f"nivaranam: refusing to evaluate.\n"
        f"  Store {tenant_id!r} already holds {row['decisions']} decision(s) and "
        f"{row['refunds']} refund(s). The policy reads that history -- how much of an "
        f"order is already refunded, how many refunds this customer has had, how much "
        f"of today's allowance is spent -- so the same tickets would score differently "
        f"and nothing in the output would say so.\n"
        f"  Measure against a store nothing has run yet:\n"
        f"    export NIVARANAM_DATABASE_URL=postgresql://nivaranam:...@127.0.0.1:5433/nivaranam_eval\n"
        f"    createdb -h 127.0.0.1 -p 5433 -U nivaranam nivaranam_eval\n"
        f"    nivaranam migrate && nivaranam seed && nivaranam evaluate"
    )


def cmd_run(args: argparse.Namespace) -> int:
    """Run the worker. `--once` drains what is waiting and stops."""
    system = build()
    try:
        tenant = system.settings.tenant_id

        if args.once:
            counters = drain(system.settings.database_url, system.deps, tenant)
            print(
                f"claimed {counters.claimed}, done {counters.done}, skipped {counters.skipped}, "
                f"retried {counters.retried}, parked {counters.parked}, "
                f"failed {counters.failed}, crashed {counters.crashed}"
            )
            return 1 if counters.crashed else 0

        worker = Worker(
            database_url=system.settings.database_url,
            deps=system.deps,
            tenant_id=tenant,
            threads=system.settings.worker_threads,
        )
        worker.start()
        print(
            f"worker running: {system.settings.worker_threads} thread(s), tenant {tenant}, "
            f"profile {system.settings.profile}. Ctrl-C to stop."
        )
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\nstopping...")
            worker.stop()
            print(f"stopped. {worker.counters}")
        return 0
    finally:
        system.close()


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the HTTP API.

    The address comes from the profile, and `bootstrap` refuses `local-free`
    on anything but 127.0.0.1: the approval page releases refunds and there is
    no TLS. There is a reviewer login now, which is a door and not a reason to
    open the bind.

    Whether the desk is built is said here rather than discovered at `/desk`,
    because this is the moment someone is about to open it. The API runs
    either way; only the page needs the build.
    """
    import uvicorn

    system = build()
    settings = system.settings
    print(
        f"serving on http://{settings.bind}:{args.port} "
        f"(profile {settings.profile}, money_mode {settings.money_mode.value})"
    )
    if (STATIC / "index.html").is_file():
        print(f"desk            http://{settings.bind}:{args.port}/desk", flush=True)
    else:
        print(
            "desk            not built -- run `cd frontend && npm install && npm run build`",
            flush=True,
        )
    uvicorn.run(
        create_app(system),
        host=settings.bind,
        port=args.port,
        log_level="info",
    )
    return 0


def cmd_showcase(args: argparse.Namespace) -> int:
    """Run the desk and the pretend shop on one port.

    The same shape as `cmd_serve` and for the same reason: everything that can
    refuse has already refused by the time uvicorn is handed an app.
    `build()` resolves the profile and the bind, `build_showcase` refuses a
    live key, a missing pair of credentials and a shop sharing the desk's
    store, and `create_shop` refuses a store whose money is not `test` on the
    first request rather than at import time.

    The shop's store defaults to the desk's with `-shop` after it, because a
    demonstration should not need two ids remembered -- and `build_showcase`
    refuses the two being equal, so the default cannot quietly become one
    store.
    """
    import uvicorn

    system = build()
    settings = system.settings
    shop_tenant_id = args.shop_tenant or f"{settings.tenant_id}-shop"

    try:
        app = build_showcase(system, shop_tenant_id=shop_tenant_id)
    except RefusedToShowcase as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 2

    where = f"http://{settings.bind}:{args.port}"
    lines = [
        f"serving on {where} (profile {settings.profile}, "
        f"money_mode {settings.money_mode.value})",
        f"the hall        {where}{SHOWCASE_PREFIX}/",
        f"the shop        {where}{SHOWCASE_PREFIX}/shop",
        f"where it goes   {where}{SHOWCASE_PREFIX}/flow",
        f"the desk        {where}/desk",
        f"shop store      {shop_tenant_id} (test money, synthetic tickets)",
    ]
    if not (SHOWCASE_STATIC / "index.html").is_file():
        lines.append(
            "pages           not built -- run `cd frontend && npm install "
            "&& npm run build:showcase`"
        )
    # Flushed, because uvicorn takes the thread on the next line and Python
    # block-buffers stdout when it is a pipe rather than a terminal. Without
    # this, `nivaranam showcase | tee run.log` prints the three addresses only
    # when the server is stopped -- which is the one moment they are no use.
    print("\n".join(lines), flush=True)
    uvicorn.run(app, host=settings.bind, port=args.port, log_level="info")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """Run Phase 4's read-only MCP server on stdin and stdout.

    **Nothing may be printed to stdout here.** The stdio transport *is*
    stdout: a single stray line of ours would arrive at the client as a
    malformed JSON-RPC message. The one line this command writes goes to
    stderr, where MCP clients collect logs, and `nivaranam check` remains the
    place to look at a configuration with your eyes.
    """
    import anyio

    system = build()
    settings = system.settings
    print(
        f"nivaranam mcp: read-only, {', '.join(READ_ONLY_TOOLS)} "
        f"(profile {settings.profile}, money_mode {settings.money_mode.value}, "
        f"tenant {settings.tenant_id})",
        file=sys.stderr,
    )
    anyio.run(build_server(system).run_stdio_async)
    return 0


def _read_password(prompt: str) -> str:
    """A password from the terminal, or from a pipe when there is no terminal.

    **Never a command-line flag.** An argument is in the shell history, in
    `ps` for as long as the process runs, and in any shell transcript -- and
    this is a password for a page that releases refunds. `getpass` does not
    echo it; when stdin is not a terminal (a script, or CI) the value is read
    from the pipe, which keeps it out of the argument list either way.
    """
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    # Exactly one line, so a here-doc or `echo ... |` works and a trailing
    # newline is not part of the password.
    return sys.stdin.readline().rstrip("\n")


def cmd_reviewer(args: argparse.Namespace) -> int:
    """Accounts for the desk. The signature on an approval is one of these.

    Five actions and no sixth: there is no "promote", because a reviewer has
    exactly one power, and no "delete", because every approval a person signed
    has to keep naming somebody -- `disable` is what takes them off the desk,
    and it ends the sessions they already had. `enable` exists because the
    alternative to it is SQL by hand, and nothing about taking somebody off
    the desk says they are never coming back to it.
    """
    tenant_id = args.tenant or resolve().tenant_id

    # `list` is the only action that works without one, so argparse takes the
    # address as optional and this is where the other three insist on it.
    if args.action != "list" and not args.email.strip():
        print(f"refused: `nivaranam reviewer {args.action}` needs an email", file=sys.stderr)
        return 1

    with connection(database_url()) as conn:
        if args.action == "list":
            people = everyone(conn, tenant_id)
            if not people:
                print(f"no accounts at {tenant_id}")
                print("make one:  nivaranam reviewer add <email>")
                return 0
            width = max(len(person.email) for person in people)
            for person in people:
                state = "disabled" if person.disabled else "active"
                print(f"{person.email:<{width}}  {state:<8}  {person.display_name}")
            return 0

        if args.action == "add":
            name = args.name or args.email.strip()
            password = _read_password(f"password for {args.email}: ")
            if sys.stdin.isatty() and password != _read_password("again: "):
                print("refused: the two entries did not match", file=sys.stderr)
                return 1
            try:
                person = add(
                    conn, tenant_id, email=args.email, display_name=name, password=password
                )
            except RefusedToAdd as exc:
                print(f"refused: {exc}", file=sys.stderr)
                return 1
            conn.commit()
            print(f"account        {person.email}")
            print(f"signs as       {person.display_name}")
            print(f"store          {tenant_id}")
            return 0

        if args.action == "passwd":
            password = _read_password(f"new password for {args.email}: ")
            if sys.stdin.isatty() and password != _read_password("again: "):
                print("refused: the two entries did not match", file=sys.stderr)
                return 1
            try:
                changed = set_password(conn, tenant_id, email=args.email, password=password)
            except RefusedToAdd as exc:
                print(f"refused: {exc}", file=sys.stderr)
                return 1
            if not changed:
                print(f"refused: no account for {args.email} at {tenant_id}", file=sys.stderr)
                return 1
            conn.commit()
            print(f"password changed for {args.email}")
            print("every session it had open was ended")
            return 0

        if args.action == "enable":
            if not enable(conn, tenant_id, email=args.email):
                print(
                    f"refused: no disabled account for {args.email} at {tenant_id}",
                    file=sys.stderr,
                )
                return 1
            conn.commit()
            print(f"enabled        {args.email}")
            print("they can sign in again; the sessions revoked earlier stay revoked")
            return 0

        if not disable(conn, tenant_id, email=args.email):
            print(
                f"refused: no active account for {args.email} at {tenant_id}", file=sys.stderr
            )
            return 1
        conn.commit()
        print(f"disabled       {args.email}")
        print("sessions ended; the approvals they signed still name them")
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nivaranam")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="apply pending .sql migrations").set_defaults(func=cmd_migrate)

    audit_parser = sub.add_parser(
        "audit", help="check every refund against the rules, in SQL, without the policy"
    )
    audit_parser.add_argument("--tenant", default=None, help="one store only")
    audit_parser.set_defaults(func=cmd_audit)

    rebuild_parser = sub.add_parser("rebuild", help="recompute derived counters")
    rebuild_parser.add_argument(
        "--check",
        action="store_true",
        help="change nothing; exit non-zero if any counter disagrees with its source rows",
    )
    rebuild_parser.set_defaults(func=cmd_rebuild)

    seed_parser = sub.add_parser(
        "seed", help="load a labelled set: its store, its tickets and its history"
    )
    _add_set_argument(seed_parser)
    seed_parser.set_defaults(func=cmd_seed)

    sub.add_parser(
        "check", help="compose the system and print what it resolved"
    ).set_defaults(func=cmd_check)

    store_parser = sub.add_parser(
        "store", help="register a store and the limits it runs under"
    )
    store_parser.add_argument("--tenant", default=None, help="the store's id")
    store_parser.add_argument("--name", default=None, help="what to call it (default: its id)")
    store_parser.add_argument(
        "--money-mode",
        dest="money_mode",
        default="simulated",
        choices=MONEY_MODES,
        help="what its refunds move; `live` is refused (blueprint phases 6 and 7)",
    )
    store_parser.add_argument("--policy", default=None, help="policy version name")
    store_parser.add_argument("--currency", default="INR", help="three-letter code")
    store_parser.set_defaults(func=cmd_store)

    storefront_parser = sub.add_parser(
        "storefront",
        help="book pretend orders and have pretend customers complain about them",
    )
    storefront_parser.add_argument(
        "--tenant", default=None, help="which store (default: NIVARANAM_TENANT)"
    )
    storefront_parser.add_argument(
        "--orders", type=int, default=40, help="how many orders to book (default: 40)"
    )
    storefront_parser.add_argument(
        "--complaints",
        type=int,
        default=12,
        help="how many of those orders get written in about (default: 12)",
    )
    storefront_parser.add_argument(
        "--days", type=int, default=30, help="spread the orders over this many days back"
    )
    storefront_parser.add_argument(
        "--customers", type=int, default=12, help="size of the customer pool"
    )
    storefront_parser.add_argument(
        "--seed",
        type=int,
        default=1,
        help="same seed, same shop: a second run adds nothing (default: 1)",
    )
    storefront_parser.set_defaults(func=cmd_storefront)

    import_parser = sub.add_parser(
        "import", help="read a seller's CSV export into the store's records"
    )
    import_parser.add_argument(
        "--tenant", default=None, help="which store (default: NIVARANAM_TENANT)"
    )
    import_parser.add_argument(
        "files",
        nargs="+",
        metavar="FILE.csv",
        help="one or more CSV files; the header says which table each one is",
    )
    import_parser.set_defaults(func=cmd_import)

    settle_parser = sub.add_parser(
        "settle",
        help="ask the gateway about refunds it accepted and has not finished",
    )
    settle_parser.add_argument(
        "--after",
        type=int,
        default=settle.SETTLE_AFTER_SECONDS,
        help=(
            "only ask about refunds accepted at least this many seconds ago "
            f"(default {settle.SETTLE_AFTER_SECONDS}); a provider that said pending is "
            "asking for time"
        ),
    )
    settle_parser.set_defaults(func=cmd_settle)

    run_parser = sub.add_parser("run", help="run the worker")
    run_parser.add_argument(
        "--once",
        action="store_true",
        help="drain the work that is waiting, print what happened, and stop",
    )
    run_parser.set_defaults(func=cmd_run)

    evaluate_parser = sub.add_parser(
        "evaluate", help="score a labelled set against its hand labels"
    )
    _add_set_argument(evaluate_parser)
    evaluate_parser.add_argument(
        "--investigator",
        default=None,
        help="override the profile's investigator, e.g. keyword_rules for the baseline",
    )
    evaluate_parser.add_argument(
        "--rpm",
        type=float,
        default=10.0,
        help="pace the calls, requests a minute (0 for no pacing). The free tier "
        "limits requests a minute as well as a day",
    )
    evaluate_parser.add_argument(
        "--record",
        action="store_true",
        help="write every answer to seeds/recordings so offline-test can replay it",
    )
    evaluate_parser.add_argument("--limit", type=int, default=0, help="first N tickets only")
    evaluate_parser.add_argument("--out", default=None, help="write the full report as JSON")
    evaluate_parser.set_defaults(func=cmd_evaluate)

    sub.add_parser(
        "mcp", help="run the read-only MCP server on stdin/stdout"
    ).set_defaults(func=cmd_mcp)

    reviewer_parser = sub.add_parser(
        "reviewer", help="accounts for the desk (the name on an approval)"
    )
    reviewer_parser.add_argument(
        "action", choices=("add", "list", "passwd", "disable", "enable"), help="what to do"
    )
    reviewer_parser.add_argument(
        "email", nargs="?", default="", help="the account; not needed for `list`"
    )
    reviewer_parser.add_argument("--name", help="what goes on the approval; defaults to the email")
    reviewer_parser.add_argument("--tenant", help="store id; defaults to the resolved one")
    reviewer_parser.set_defaults(func=cmd_reviewer)

    serve_parser = sub.add_parser("serve", help="run the HTTP API")
    serve_parser.add_argument("--port", type=int, default=8000)
    serve_parser.set_defaults(func=cmd_serve)

    showcase_parser = sub.add_parser(
        "showcase", help="run the desk and the pretend shop on one port"
    )
    showcase_parser.add_argument("--port", type=int, default=8000)
    showcase_parser.add_argument(
        "--shop-tenant",
        default=None,
        help="store the shop trades in; defaults to the desk's with -shop after it",
    )
    showcase_parser.set_defaults(func=cmd_showcase)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
