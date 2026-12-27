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
import os
import sys
import time

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import Worker, drain
from nivaranam.store import audit
from nivaranam.store.db import connection
from nivaranam.store.migrate import MigrationDrift, apply_pending, applied
from nivaranam.store.rebuild import rebuild
from nivaranam.store.seed import RefusedToSeed, seed
from nivaranam.web.api import create_app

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


def cmd_seed(args: argparse.Namespace) -> int:
    """Load the invented store and the 30 labelled development tickets."""
    with connection(database_url()) as conn:
        try:
            report = seed(conn)
        except RefusedToSeed as exc:
            print(f"refused to seed: {exc}", file=sys.stderr)
            return 1
        conn.commit()

    print(f"tenant            {report.tenant_id}")
    print(f"orders            {report.orders}")
    print(f"tickets           {report.tickets}")
    print(f"history refunds   {report.history_refunds}")
    print("\nSafe to run again: every insert is on-conflict-do-nothing.")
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

    try:
        system = build()
    except SystemExit as exc:
        print(f"\n{exc}", file=sys.stderr)
        return 1

    try:
        settings = system.settings
        print(f"profile         {settings.profile} (money_mode={settings.money_mode.value})")
        print(f"investigator    {settings.investigator}")
        print(f"commerce        {settings.commerce}")
        print(f"refunds         {settings.refunds}")
        print(f"reply           {settings.reply} -> {settings.inbox_dir}")
        print(f"policy          {system.limits.version}")
        print(f"worker threads  {settings.worker_threads}")
        print(f"bind            {settings.bind}")
        print("\nadapters")
        for health in system.health():
            mark = "ok  " if health.ok else "FAIL"
            print(f"  {mark} {health.name:20} {health.detail}")
        return 0 if all(h.ok for h in system.health()) else 1
    finally:
        system.close()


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
    on anything but 127.0.0.1 -- this phase has no reviewer login and the
    approval page releases refunds.
    """
    import uvicorn

    system = build()
    settings = system.settings
    print(
        f"serving on http://{settings.bind}:{args.port} "
        f"(profile {settings.profile}, money_mode {settings.money_mode.value})"
    )
    uvicorn.run(
        create_app(system),
        host=settings.bind,
        port=args.port,
        log_level="info",
    )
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

    sub.add_parser(
        "seed", help="load the development store and the 30 labelled tickets"
    ).set_defaults(func=cmd_seed)

    sub.add_parser(
        "check", help="compose the system and print what it resolved"
    ).set_defaults(func=cmd_check)

    run_parser = sub.add_parser("run", help="run the worker")
    run_parser.add_argument(
        "--once",
        action="store_true",
        help="drain the work that is waiting, print what happened, and stop",
    )
    run_parser.set_defaults(func=cmd_run)

    serve_parser = sub.add_parser("serve", help="run the HTTP API")
    serve_parser.add_argument("--port", type=int, default=8000)
    serve_parser.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
