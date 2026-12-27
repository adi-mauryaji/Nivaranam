"""Connections. One place that knows psycopg exists.

The URL is always passed in, never read from the environment here: the
blueprint gives that job to the composition root alone, so `nivaranam check`
can print the resolved configuration and mean it.

Rows come back as dicts, and the aliases below put that in every signature
rather than leaving it to a runtime argument. Without the type parameter
psycopg means `TupleRow`, and `row["captured_paise"]` would type-check as a
tuple index everywhere.
"""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.rows import DictRow, dict_row

type DbConnection = psycopg.Connection[DictRow]
type DbCursor = psycopg.Cursor[DictRow]


def connect(url: str, *, autocommit: bool = False) -> DbConnection:
    """One connection. Nothing maps its rows to objects (blueprint ADR-9)."""
    return psycopg.Connection[DictRow].connect(
        url, autocommit=autocommit, row_factory=dict_row
    )


@contextmanager
def connection(url: str, *, autocommit: bool = False) -> Iterator[DbConnection]:
    conn = connect(url, autocommit=autocommit)
    try:
        yield conn
    finally:
        conn.close()
