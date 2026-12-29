"""Registering a store: who it is, and which limits it runs under.

`seed.py` writes stores too, but only invented ones. It refuses any tenant
whose money is not `simulated`, which is exactly right for data nobody should
be able to refund against -- and it left no way at all to create the other
kind. `nivaranam import` writes into `shop` and nothing else, so a seller's
orders could be imported into a database that had never heard of their store:
the orders landed, and the first ticket failed on the tenant foreign key.

Phase 3 is where that stops being theoretical. A Razorpay sandbox store holds
real payment ids and can move money, so it is the first store that must exist
without the seeder having invented it.

Two refusals live here rather than in the caller. A store that already exists
may not quietly change what kind of money it moves, and `live` is not a flag
anybody should be able to set from a command line -- a live store is Phase 6
and 7 work (hosted PostgreSQL, reviewer login, row-level security), and the
blueprint says so.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from psycopg import sql

from nivaranam.store.db import DbConnection

#: What `tenant.money_mode` may say, in the order of how much they can cost.
MONEY_MODES: tuple[str, ...] = ("simulated", "test", "live")

#: The limit columns, in the order the insert below writes them. Listed once
#: so a seed file and the table cannot drift apart silently: a missing key is
#: a KeyError naming the column, not a default quietly substituted.
POLICY_COLUMNS = (
    "currency",
    "auto_refund_ceiling_paise",
    "unprovable_ceiling_paise",
    "unprovable_daily_store_cap_paise",
    "unprovable_window_days",
    "damage_claim_window_days",
    "customer_refund_window_days",
    "max_refunds_in_window",
    "not_delivered_grace_days",
)


class RefusedToRegister(Exception):
    """Something about this store is not safe to write."""


@dataclass(frozen=True, slots=True)
class Registered:
    tenant_id: str
    name: str
    money_mode: str
    policy_version: str
    #: False when the store was already there. The command prints it, because
    #: "nothing happened" and "a store was created" are different answers.
    created: bool


def write_policy_version(conn: DbConnection, policy: Mapping[str, Any]) -> str:
    """Write the limits a store runs under. Append-only, so never updated.

    The numbers come from the caller -- a seed file, or the defaults in
    `policy/` by way of the composition root -- because `store/` may not
    import `policy/`, and because a label and the `policy_version` row it
    assumes should have exactly one source.
    """
    version = str(policy["version"])
    # Composed with `sql.Identifier` rather than f-strings. The column names
    # come from a constant here, but the habit is the point: psycopg types
    # `execute` to refuse a plain `str` exactly so this question gets asked.
    statement = sql.SQL(
        "insert into policy_version (version, {columns}) values ({places}) "
        "on conflict do nothing"
    ).format(
        columns=sql.SQL(", ").join(sql.Identifier(c) for c in POLICY_COLUMNS),
        places=sql.SQL(", ").join(sql.Placeholder() * (len(POLICY_COLUMNS) + 1)),
    )
    with conn.cursor() as cur:
        cur.execute(statement, (version, *(policy[column] for column in POLICY_COLUMNS)))

        # **`on conflict do nothing` is silent about disagreement.** If a
        # second caller claims the same version name with different numbers,
        # the first one written wins and everything the second decides is
        # being judged against limits it was not written for -- with nothing
        # in any output to say so. The row is append-only, so the only safe
        # answer is to refuse.
        cur.execute(
            sql.SQL("select {columns} from policy_version where version = %s").format(
                columns=sql.SQL(", ").join(sql.Identifier(c) for c in POLICY_COLUMNS)
            ),
            (version,),
        )
        stored = cur.fetchone()

    if stored is not None:
        differs = {
            column: (stored[column], policy[column])
            for column in POLICY_COLUMNS
            if str(stored[column]) != str(policy[column])
        }
        if differs:
            detail = ", ".join(
                f"{column}: stored {was!r}, this caller says {wants!r}"
                for column, (was, wants) in sorted(differs.items())
            )
            raise RefusedToRegister(
                f"policy_version {version!r} already exists with different limits ({detail}). "
                f"The row is append-only, so give these limits their own version name rather "
                f"than reusing one."
            )

    return version


def register(
    conn: DbConnection,
    *,
    tenant_id: str,
    name: str,
    money_mode: str,
    policy: Mapping[str, Any],
) -> Registered:
    """Create a store and the policy version it runs under, or confirm them.

    Safe to run again: the same arguments a second time change nothing and
    report `created = False`. Different arguments for an existing store are
    refused rather than applied, because money_mode is the one field whose
    quiet change would turn pretend refunds into real ones.
    """
    if money_mode not in MONEY_MODES:
        raise RefusedToRegister(
            f"money_mode {money_mode!r} is not one of {', '.join(MONEY_MODES)}"
        )
    if money_mode == "live":
        raise RefusedToRegister(
            "money_mode = live is not something to set from a command line. A live store "
            "needs hosted PostgreSQL with backups, reviewer login and row-level security "
            "(blueprint section 9, phases 6 and 7); until those exist, a store registered "
            "live would be a real customer's money behind a laptop's password."
        )
    if not tenant_id or not name:
        raise RefusedToRegister("a store needs both an id and a name")

    version = write_policy_version(conn, policy)

    with conn.cursor() as cur:
        cur.execute(
            "insert into tenant (tenant_id, name, money_mode) values (%s, %s, %s) "
            "on conflict (tenant_id) do nothing returning tenant_id",
            (tenant_id, name, money_mode),
        )
        created = cur.fetchone() is not None

        cur.execute(
            "select name, money_mode from tenant where tenant_id = %s", (tenant_id,)
        )
        row = cur.fetchone()

    if row is None:  # pragma: no cover - the insert above just put it there
        raise RefusedToRegister(f"{tenant_id} was neither created nor found")
    if str(row["money_mode"]) != money_mode:
        raise RefusedToRegister(
            f"{tenant_id} already exists with money_mode {row['money_mode']!r}, and this "
            f"asks for {money_mode!r}. Changing it would change what every refund already "
            f"recorded against this store means, so it is refused."
        )

    return Registered(
        tenant_id=tenant_id,
        name=str(row["name"]),
        money_mode=money_mode,
        policy_version=version,
        created=created,
    )
