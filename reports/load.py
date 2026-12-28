"""The load harness for M9, M11 and M12: a queue under arrival, sampled.

Phase 1 took M3 to M8 from an evaluation harness, which scores one ticket at
a time and therefore cannot answer M9 -- "the age of the oldest pending
ticket" is a property of a queue with things arriving while the worker works.
This script supplies the arrival, samples the queue once a second, and reads
the memory of the three processes M12 names.

Run it against its own database. It feeds real tickets through the real API
to the real worker, so anything it touches ends up with a worker's rows in it:
`nivaranam_eval` must stay clean for `evaluate`, and the development store is
what the human demonstrates from.

    createdb nivaranam_load, migrate, seed --set dev, drain the seeded 30
    nivaranam serve  (one process)
    nivaranam run    (one process)
    python reports/load.py --seconds 180 --rate 1.2 ...

What it cannot measure: the model. A run that called the provider 200 times
would spend half a day's free quota, so the investigator here is
`keyword_rules` and the figures are the pipeline's own. The model's share is
known separately and exactly -- M8 measured `assess` at p50 1.3 s and p95
3.2-4.2 s -- and the report derives the model case from those rather than
pretending this run included it.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import psycopg
from psycopg.rows import DictRow, dict_row

from nivaranam.bootstrap import build
from nivaranam.pipeline.worker import Worker

#: Sampled every second. One query, so the sampler cannot itself become the
#: load it is measuring.
QUEUE_SQL = """
select
  count(*) filter (where status in ('pending', 'running'))            as owed,
  count(*) filter (where status = 'awaiting_approval')                as awaiting_approval,
  count(*) filter (where status = 'done')                             as done,
  count(*) filter (where status = 'failed')                           as failed,
  extract(epoch from (now() - min(created_at) filter (
      where status in ('pending', 'running')))) as oldest_owed_seconds
from ticket
where tenant_id = %s
"""


def rss_kb(pid: int) -> int:
    """Resident memory of one process, from `/proc`. 0 if it has gone."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        return 0
    return 0


def find_pids(needle: str) -> list[int]:
    """Every pid whose command line contains `needle`, this script excluded."""
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode()
        except OSError:
            continue
        # The shell wrapper that started the process has the same words in
        # its own command line, and counting it would add a bash to every
        # reading. Only the interpreter running the entry point counts.
        if needle not in cmdline or "load.py" in cmdline or "/bin/bash" in cmdline:
            continue
        if "python" not in cmdline:
            continue
        found.append(int(entry.name))
    return found


def container_memory(container: str) -> dict[str, float]:
    """PostgreSQL's memory, split the way it has to be read.

    `docker stats` reports `MemUsage`, which counts the page cache the kernel
    is holding for the container and reclaims under pressure -- on this host
    that was 637 MB against 59 MB of actual process memory, so quoting it
    would overstate PostgreSQL's footprint tenfold. The cgroup's own
    `memory.stat` separates `anon` (the processes) from `file` (the cache),
    and `anon` is the figure comparable to a `ps` reading of the two Python
    processes.
    """
    try:
        out = subprocess.run(
            ["docker", "exec", container, "cat", "/sys/fs/cgroup/memory.stat"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {"anon_mb": 0.0, "cache_mb": 0.0}
    values: dict[str, float] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in ("anon", "file"):
            values[parts[0]] = int(parts[1]) / (1024.0 * 1024.0)
    return {
        "anon_mb": round(values.get("anon", 0.0), 1),
        "cache_mb": round(values.get("file", 0.0), 1),
    }


class SleepsLikeTheModel:
    """`keyword_rules`' answers at the model's measured latency.

    ADR-066 derived the model's throughput ceiling from M8 instead of
    measuring it, because 1,199 provider calls would spend twice the free
    tier's day. This closes that: the wrapped investigator answers exactly as
    `keyword_rules` does and waits as long as the live run waited, replaying
    the **recorded per-ticket latencies** from `reports/phase1-single-pass
    .json` rather than a distribution invented to look like them. The tail is
    the point -- that file holds a 21,143 ms call -- and an invented
    lognormal would have smoothed away the one thing worth measuring.
    """

    def __init__(self, investigator: Any, latencies_ms: list[int], seed: int = 0):
        self._investigator = investigator
        self._latencies = latencies_ms
        self._random = random.Random(seed)
        self.model_id = f"sleeps-like-{getattr(investigator, 'model_id', 'keyword_rules')}"

    def assess(self, case_file, ticket_text):  # noqa: ANN001, ANN201
        answer = self._investigator.assess(case_file, ticket_text)
        time.sleep(self._random.choice(self._latencies) / 1000.0)
        return answer


class Feeder:
    """Posts tickets at a target rate, through the API a real store would use."""

    def __init__(self, url: str, orders: list[tuple[str, str]], rate: float, seconds: float):
        self.url = url
        self.orders = orders
        self.rate = rate
        self.seconds = seconds
        self.sent = 0
        self.refused: dict[str, int] = {}
        self.stop = threading.Event()

    def run(self) -> None:
        interval = 1.0 / self.rate
        started = time.monotonic()
        client = httpx.Client(timeout=10.0)
        try:
            while not self.stop.is_set():
                elapsed = time.monotonic() - started
                if elapsed >= self.seconds:
                    return
                order_ref, customer_ref = self.orders[self.sent % len(self.orders)]
                # The body varies so each ticket is its own complaint rather
                # than one message posted many times; `keyword_rules` reads
                # the words, so the wording has to stay a real complaint.
                body = (
                    f"Order {order_ref} abhi tak nahi aaya. Delivery date "
                    f"{random.randint(2, 9)} din pehle nikal gayi. Paise wapas "
                    f"kar dijiye. (load {self.sent + 1})"
                )
                try:
                    response = client.post(
                        f"{self.url}/tickets",
                        json={
                            "customer_ref": customer_ref,
                            "order_ref": order_ref,
                            "subject": "Order abhi tak nahi aaya",
                            "body": body,
                            "source": "load",
                            "data_origin": "synthetic",
                        },
                    )
                except httpx.HTTPError as exc:
                    self.refused[exc.__class__.__name__] = (
                        self.refused.get(exc.__class__.__name__, 0) + 1
                    )
                else:
                    if response.status_code == 201:
                        self.sent += 1
                    else:
                        key = f"http_{response.status_code}"
                        self.refused[key] = self.refused.get(key, 0) + 1
                # Pace against the start, not against the last send, so a slow
                # response does not quietly lower the arrival rate.
                target = started + (self.sent + sum(self.refused.values()) + 1) * interval
                time.sleep(max(0.0, target - time.monotonic()))
        finally:
            client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--url", default="http://127.0.0.1:8099", help="the API's base URL")
    parser.add_argument("--tenant", default="t-dev")
    parser.add_argument("--rate", type=float, default=1.2, help="tickets a second")
    parser.add_argument("--seconds", type=float, default=180.0, help="how long to feed")
    parser.add_argument("--settle-seconds", type=float, default=60.0, help="sampling after the feed")
    parser.add_argument("--container", default="nivaranam-db-1")
    parser.add_argument("--orders", default="seeds/shop_orders.json")
    parser.add_argument("--out", default="reports/load-run.json")
    parser.add_argument("--investigator", default="keyword_rules")
    parser.add_argument(
        "--run-worker",
        action="store_true",
        help="run the worker inside this process, so its investigator can be wrapped",
    )
    parser.add_argument("--threads", type=int, default=4, help="worker threads, with --run-worker")
    parser.add_argument(
        "--assess-latency-from",
        default=None,
        help="an evaluate report whose rows[].latency_ms the wrapped investigator replays",
    )
    parser.add_argument("--inbox-dir", default="var/load-inbox")
    args = parser.parse_args()

    seeded = json.loads(Path(args.orders).read_text())
    orders = [(o["order_ref"], o["customer_ref"]) for o in seeded["orders"]]

    api_pids = find_pids("nivaranam serve") or find_pids("uvicorn")
    worker_pids = find_pids("nivaranam run")
    print(f"api pid(s) {api_pids}, worker pid(s) {worker_pids}")

    idle = {
        "api_rss_kb": sum(rss_kb(p) for p in api_pids),
        "worker_rss_kb": sum(rss_kb(p) for p in worker_pids),
        "postgres": container_memory(args.container),
    }
    print(f"idle: {idle}")

    system = None
    worker = None
    if args.run_worker:
        latencies = [0]
        if args.assess_latency_from:
            recorded = json.loads(Path(args.assess_latency_from).read_text())
            latencies = [int(row["latency_ms"]) for row in recorded["rows"] if row.get("latency_ms")]
            print(
                f"replaying {len(latencies)} recorded latencies: "
                f"min {min(latencies)} ms, max {max(latencies)} ms"
            )
        system = build(
            {
                "profile": "local-free",
                "database_url": args.database_url,
                "investigator": args.investigator,
                "tenant_id": args.tenant,
                "store_name": "Dev Store",
                "inbox_dir": Path(args.inbox_dir),
                "policy_version": "p0-dev",
                "worker_threads": args.threads,
            }
        )
        deps = system.deps
        if args.assess_latency_from:
            deps = replace(deps, investigator=SleepsLikeTheModel(deps.investigator, latencies))
        worker = Worker(
            database_url=args.database_url,
            deps=deps,
            tenant_id=args.tenant,
            threads=args.threads,
        )
        worker.start()
        print(f"worker running in this process: {args.threads} thread(s)")

    feeder = Feeder(args.url, orders, args.rate, args.seconds)
    thread = threading.Thread(target=feeder.run, name="feeder", daemon=True)

    samples: list[dict[str, Any]] = []
    conn = psycopg.Connection[DictRow].connect(
        args.database_url, autocommit=True, row_factory=dict_row
    )
    started = time.monotonic()
    thread.start()
    try:
        while True:
            elapsed = time.monotonic() - started
            if elapsed > args.seconds + args.settle_seconds:
                break
            with conn.cursor() as cur:
                cur.execute(QUEUE_SQL, (args.tenant,))
                row = cur.fetchone() or {}
            sample = {
                "t": round(elapsed, 2),
                "feeding": elapsed < args.seconds,
                "sent": feeder.sent,
                "owed": int(row.get("owed") or 0),
                "awaiting_approval": int(row.get("awaiting_approval") or 0),
                "done": int(row.get("done") or 0),
                "failed": int(row.get("failed") or 0),
                "oldest_owed_seconds": float(row.get("oldest_owed_seconds") or 0.0),
                "api_rss_kb": sum(rss_kb(p) for p in api_pids),
                "worker_rss_kb": sum(rss_kb(p) for p in worker_pids),
            }
            samples.append(sample)
            if len(samples) % 15 == 0:
                print(
                    f"  t={sample['t']:>6.1f}s sent={sample['sent']:<4} owed={sample['owed']:<4} "
                    f"oldest={sample['oldest_owed_seconds']:>6.1f}s done={sample['done']}"
                )
            time.sleep(1.0)
    finally:
        feeder.stop.set()
        thread.join(timeout=5)
        if worker is not None:
            worker.stop()
        if system is not None:
            system.close()

    busy_postgres = container_memory(args.container)

    ages = [s["oldest_owed_seconds"] for s in samples if s["feeding"]]
    ages_sorted = sorted(ages)
    summary = {
        "investigator": args.investigator,
        "assess_latency_from": args.assess_latency_from,
        "worker": "in-process" if args.run_worker else "separate process",
        "threads": args.threads if args.run_worker else None,
        "rate_per_second": args.rate,
        "feed_seconds": args.seconds,
        "tickets_accepted": feeder.sent,
        "intake_refusals": feeder.refused,
        "oldest_owed_seconds": {
            "p50": round(statistics.median(ages_sorted), 2) if ages_sorted else 0.0,
            "p95": round(ages_sorted[int(0.95 * (len(ages_sorted) - 1))], 2) if ages_sorted else 0.0,
            "max": round(max(ages_sorted), 2) if ages_sorted else 0.0,
            "target": 60.0,
        },
        "finished_at_end": samples[-1]["done"] + samples[-1]["failed"] if samples else 0,
        "owed_at_end": samples[-1]["owed"] if samples else 0,
        "memory": {
            "idle": idle,
            "api_rss_kb_peak": max((s["api_rss_kb"] for s in samples), default=0),
            "worker_rss_kb_peak": max((s["worker_rss_kb"] for s in samples), default=0),
            "postgres_after": busy_postgres,
        },
    }

    # M11: the database's own size, and what a ticket costs in it.
    with conn.cursor() as cur:
        cur.execute("select pg_database_size(current_database()) as bytes")
        row = cur.fetchone() or {}
        total = int(row.get("bytes") or 0)
        cur.execute("select count(*) as n from ticket where tenant_id = %s", (args.tenant,))
        row = cur.fetchone() or {}
        tickets = int(row.get("n") or 0)
        cur.execute(
            "select relname, pg_total_relation_size(c.oid) as bytes from pg_class c "
            "join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'public' and c.relkind = 'r' "
            "order by bytes desc limit 12"
        )
        tables = {str(r["relname"]): int(r["bytes"]) for r in cur.fetchall()}
    summary["size"] = {
        "database_bytes": total,
        "tickets": tickets,
        "bytes_per_ticket": round(total / tickets, 1) if tickets else 0.0,
        "largest_tables": tables,
    }
    conn.close()

    Path(args.out).write_text(json.dumps({"summary": summary, "samples": samples}, indent=2))
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
