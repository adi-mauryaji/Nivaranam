"""Numbered .sql migrations, applied in order, recorded with their hash.

No migration framework and no ORM (blueprint ADR-9). The safety design is
made of locks, constraints and one careful transaction, and hiding the exact
statements behind a generator would mean not being able to defend them.

Each file runs in its own transaction. A file that has been edited after it
was applied is an error, not a warning: the schema in front of you would no
longer be the schema the file describes.
"""

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import LiteralString, cast

import psycopg

from nivaranam.store.db import DbConnection

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent.parent / "migrations"


class MigrationDrift(Exception):
    """An already-applied migration file no longer matches its recorded hash."""


@dataclass(frozen=True, slots=True)
class Migration:
    filename: str
    sql: str
    sha256: str


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    migrations: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        sql = path.read_text()
        migrations.append(
            Migration(
                filename=path.name,
                sql=sql,
                sha256=hashlib.sha256(sql.encode()).hexdigest(),
            )
        )
    return migrations


def applied(conn: DbConnection) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute("select to_regclass('public.schema_migration') as table_name")
        row = cur.fetchone()
        if row is None or row["table_name"] is None:
            return {}

        cur.execute("select filename, sha256 from schema_migration")
        return {r["filename"]: r["sha256"] for r in cur.fetchall()}


def apply_pending(conn: DbConnection, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply every migration not yet recorded. Returns the filenames applied."""
    already = applied(conn)
    done: list[str] = []

    for migration in discover(directory):
        recorded = already.get(migration.filename)
        if recorded is not None:
            if recorded != migration.sha256:
                raise MigrationDrift(
                    f"{migration.filename} was applied with hash {recorded[:12]} but the file "
                    f"now hashes to {migration.sha256[:12]}; the schema no longer matches it"
                )
            continue

        with conn.transaction():
            with conn.cursor() as cur:
                # psycopg types `query` as LiteralString so that SQL is not
                # built from runtime strings. Running a .sql file is the one
                # case where that is the whole job: these bytes come from
                # migrations/ in this repository, never from a request, and
                # the sha256 above is what guarantees they are unchanged.
                cur.execute(cast(LiteralString, migration.sql))
                cur.execute(
                    "insert into schema_migration (filename, sha256) values (%s, %s)",
                    (migration.filename, migration.sha256),
                )
        done.append(migration.filename)

    return done
