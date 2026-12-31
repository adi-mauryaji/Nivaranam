"""Reviewer accounts and their sessions.

The signature on an approval used to be whatever the desk's name box
contained, and the page said so in as many words. This module is what turns
that name into an account: the row recording who released money the policy
refused to release by itself is now signed by somebody who proved they are
that somebody.

**Nothing new was installed for this.** `hashlib.scrypt` is in the standard
library and backed by OpenSSL; `secrets` makes the tokens and
`hmac.compare_digest` compares them. There is no passlib, no argon2-cffi and
no JWT library in this project, which is the same answer the desk itself got
when it wanted a router (ADR-080) -- the cost of a dependency is paid every
time somebody audits the tree, and the standard library already does this one.

Two secrets, two different treatments, for two different reasons:

- **A password is hashed with scrypt**, because it is chosen by a person and
  therefore guessable. The cost is the defence: ~176 ms a verification on the
  laptop this runs on, so roughly six guesses a second.
- **A session token is hashed with SHA-256**, because it is 256 bits from
  `secrets.token_urlsafe` and there is nothing to guess. It is hashed anyway
  so the table is not a set of live sessions somebody can paste into their own
  browser, and it is hashed *cheaply* because a 176 ms hash on every single
  request would be absurd.

What this module does not do: roles, permissions, lockouts, password rules. A
reviewer has exactly one power -- answering a waiting case -- so there is no
distinction for a role column to describe, and a lockout is a way to put a
reviewer out of their own desk from outside.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from psycopg.rows import DictRow

from nivaranam.store.db import DbConnection, DbCursor

#: scrypt's cost, measured on the machine this runs on rather than copied from
#: a blog post: n=2**15 is 176 ms and 32 MiB a verification here, against 76 ms
#: at 2**14 and 347 ms at 2**16. Sign-in happens once a shift, so 176 ms is
#: invisible to the person and is the whole throttle against guessing.
#:
#: These are written into every hash (see `_encode`), so raising them later
#: does not invalidate anybody's password: an old row still says how to check
#: itself, and `sign_in` rewrites it at the new cost on the next success.
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
_SALT_BYTES = 16
_KEY_BYTES = 32

#: Long enough to cover a shift at the desk, short enough that a laptop left
#: open overnight is not an open desk in the morning.
SESSION_HOURS = 12

#: Spent on a sign-in attempt for an address that has no account, so that the
#: reply takes the same time either way. Without it, a fast "no" and a slow
#: "no" tell an outsider which addresses are real -- and the addresses are
#: people's work emails.
_ABSENT = "scrypt${}${}${}${}${}".format(
    SCRYPT_N, SCRYPT_R, SCRYPT_P, base64.b64encode(b"\x00" * _SALT_BYTES).decode(),
    base64.b64encode(b"\x00" * _KEY_BYTES).decode(),
)


class RefusedToAdd(Exception):
    """An account was not created, and the message says what to fix."""


@dataclass(frozen=True, slots=True)
class Reviewer:
    """An account. `display_name` is what gets written onto the approval."""

    id: int
    tenant_id: str
    email: str
    display_name: str
    disabled: bool


@dataclass(frozen=True, slots=True)
class Session:
    """A sign-in that worked.

    `token` is the only copy of the raw value anywhere: it is returned here,
    handed to the browser as a cookie, and never written down. Losing it means
    signing in again, which is the correct consequence.
    """

    token: str
    reviewer: Reviewer
    expires_at: datetime


# --- hashing -----------------------------------------------------------


def _encode(password: str, *, salt: bytes, n: int, r: int, p: int) -> str:
    """`scrypt$n$r$p$salt$key`, so the row says how to check itself."""
    key = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=_KEY_BYTES,
        # scrypt needs 128 * n * r bytes and OpenSSL's default ceiling is
        # lower than that at n=2**15, so it is stated rather than left to a
        # default that would refuse the parameters above.
        maxmem=128 * n * r * 2,
    )
    return "scrypt${}${}${}${}${}".format(
        n, r, p, base64.b64encode(salt).decode(), base64.b64encode(key).decode()
    )


def _matches(password: str, stored: str) -> bool:
    """Constant-time, and False rather than an exception on a damaged row.

    A row that cannot be parsed is a row nobody can sign in against, which is
    the safe direction: the alternative is a 500 that tells an outsider their
    address exists.
    """
    try:
        scheme, n, r, p, salt, _ = stored.split("$")
        if scheme != "scrypt":
            return False
        candidate = _encode(
            password, salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, stored)


def _is_current(stored: str) -> bool:
    """Whether this hash was made at today's cost."""
    try:
        scheme, n, r, p, _, _ = stored.split("$")
    except ValueError:
        return False
    return scheme == "scrypt" and (int(n), int(r), int(p)) == (SCRYPT_N, SCRYPT_R, SCRYPT_P)


def _fresh_hash(password: str) -> str:
    return _encode(password, salt=secrets.token_bytes(_SALT_BYTES), n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _row_to_reviewer(row: DictRow, tenant_id: str) -> Reviewer:
    return Reviewer(
        id=int(row["id"]),
        tenant_id=tenant_id,
        email=str(row["email"]),
        display_name=str(row["display_name"]),
        disabled=row["disabled_at"] is not None,
    )


# --- accounts ----------------------------------------------------------


def add(
    conn: DbConnection, tenant_id: str, *, email: str, display_name: str, password: str
) -> Reviewer:
    """Create an account. Refuses rather than overwriting an existing one.

    An upsert here would let `nivaranam reviewer add` silently reset a
    colleague's password, which is a way to take over a desk by typo.
    """
    address = email.strip().lower()
    name = display_name.strip()
    if not address:
        raise RefusedToAdd("an account needs an email address to sign in with")
    if not name:
        raise RefusedToAdd("an account needs a display name; it is what goes on the approval")
    if not password.strip():
        raise RefusedToAdd("a blank password is not a password")

    with conn.cursor() as cur:
        cur.execute(
            "select 1 from reviewer where tenant_id = %s and lower(email) = %s",
            (tenant_id, address),
        )
        if cur.fetchone() is not None:
            raise RefusedToAdd(
                f"{address} already has an account at {tenant_id}; "
                f"use `nivaranam reviewer passwd` to change its password"
            )

        cur.execute(
            "insert into reviewer (tenant_id, email, display_name, password_hash) "
            "values (%s, %s, %s, %s) returning id, email, display_name, disabled_at",
            (tenant_id, address, name, _fresh_hash(password)),
        )
        row = cur.fetchone()

    assert row is not None
    return _row_to_reviewer(row, tenant_id)


def everyone(conn: DbConnection, tenant_id: str) -> list[Reviewer]:
    """Every account, disabled ones included. Disabled is a state, not a delete."""
    with conn.cursor() as cur:
        cur.execute(
            "select id, email, display_name, disabled_at from reviewer "
            "where tenant_id = %s order by email",
            (tenant_id,),
        )
        rows = cur.fetchall()
    return [_row_to_reviewer(row, tenant_id) for row in rows]


def anybody(conn: DbConnection, tenant_id: str) -> bool:
    """Whether anyone can sign in at all.

    A fresh clone has no accounts, and the honest thing for the desk to do
    then is say which command makes one -- the same way `/desk` names the
    build commands instead of returning a 404. What it must not do is let
    everybody in because nobody is registered.
    """
    with conn.cursor() as cur:
        cur.execute(
            "select 1 from reviewer where tenant_id = %s and disabled_at is null limit 1",
            (tenant_id,),
        )
        return cur.fetchone() is not None


def set_password(conn: DbConnection, tenant_id: str, *, email: str, password: str) -> bool:
    """Change a password and end every session it opened.

    Both halves, because somebody changing a password is usually somebody who
    thinks the old one leaked, and a cookie that keeps working until it
    expires on its own is the whole of what they were trying to close.
    """
    if not password.strip():
        raise RefusedToAdd("a blank password is not a password")

    with conn.cursor() as cur:
        cur.execute(
            "update reviewer set password_hash = %s "
            "where tenant_id = %s and lower(email) = %s returning id",
            (_fresh_hash(password), tenant_id, email.strip().lower()),
        )
        row = cur.fetchone()
        if row is None:
            return False
        _revoke_every_session(cur, tenant_id, int(row["id"]))
    return True


def disable(conn: DbConnection, tenant_id: str, *, email: str) -> bool:
    """Stop an account signing in, and end the sessions it already has.

    The row stays. Every approval this person signed has to keep naming
    somebody, so deleting it would turn an answered case into an anonymous
    one -- and ending the live sessions is the part that makes "disabled"
    mean today rather than whenever the cookie happens to run out.
    """
    with conn.cursor() as cur:
        cur.execute(
            "update reviewer set disabled_at = now() "
            "where tenant_id = %s and lower(email) = %s and disabled_at is null returning id",
            (tenant_id, email.strip().lower()),
        )
        row = cur.fetchone()
        if row is None:
            return False
        _revoke_every_session(cur, tenant_id, int(row["id"]))
    return True


def enable(conn: DbConnection, tenant_id: str, *, email: str) -> bool:
    """Put a disabled account back. False if it was not disabled.

    The sessions `disable` revoked stay revoked: somebody off the desk for
    three weeks should not come back to a laptop in a drawer still holding a
    working one. Signing in again is the whole of what this restores.
    """
    with conn.cursor() as cur:
        cur.execute(
            "update reviewer set disabled_at = null "
            "where tenant_id = %s and lower(email) = %s and disabled_at is not null returning id",
            (tenant_id, email.strip().lower()),
        )
        return cur.fetchone() is not None


def _revoke_every_session(cur: DbCursor, tenant_id: str, reviewer_id: int) -> None:
    """Mark, rather than delete: when a session ended stays answerable."""
    cur.execute(
        "update reviewer_session set revoked_at = now() "
        "where tenant_id = %s and reviewer_id = %s and revoked_at is null",
        (tenant_id, reviewer_id),
    )


# --- sessions ----------------------------------------------------------


def sign_in(conn: DbConnection, tenant_id: str, *, email: str, password: str) -> Session | None:
    """Check a password and open a session, or return None.

    One None for every way of failing -- no such address, wrong password,
    disabled account -- and the same work done in each case, so neither the
    answer nor its timing says which. The caller turns it into one sentence.
    """
    address = email.strip().lower()

    with conn.cursor() as cur:
        cur.execute(
            "select id, email, display_name, disabled_at, password_hash from reviewer "
            "where tenant_id = %s and lower(email) = %s",
            (tenant_id, address),
        )
        row = cur.fetchone()

        if row is None:
            # Spend the same time as a real check. Otherwise a fast refusal
            # and a slow one sort real work addresses from invented ones.
            _matches(password, _ABSENT)
            return None

        stored = str(row["password_hash"])
        if not _matches(password, stored) or row["disabled_at"] is not None:
            return None

        if not _is_current(stored):
            # The parameters in the row are older than today's. This is the
            # moment the cost can be raised for this account without anybody
            # resetting anything -- the password just arrived in plaintext and
            # will not again until the next sign-in.
            cur.execute(
                "update reviewer set password_hash = %s where id = %s",
                (_fresh_hash(password), int(row["id"])),
            )

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(tz=UTC) + timedelta(hours=SESSION_HOURS)
        cur.execute(
            "insert into reviewer_session (token_sha256, tenant_id, reviewer_id, expires_at) "
            "values (%s, %s, %s, %s)",
            (_digest(token), tenant_id, int(row["id"]), expires_at),
        )

    return Session(
        token=token, reviewer=_row_to_reviewer(row, tenant_id), expires_at=expires_at
    )


def whoever_holds(conn: DbConnection, tenant_id: str, token: str) -> Reviewer | None:
    """The account a token belongs to, if the session is still live.

    Live means all four at once: the token hashes to a row, that row is not
    revoked, it has not expired, and the account behind it is not disabled.
    The last one is checked here rather than trusted to `disable` having
    revoked the sessions, because this is the query that runs on every
    request and it should not depend on another function having been careful.
    """
    if not token:
        return None

    with conn.cursor() as cur:
        cur.execute(
            "select r.id, r.email, r.display_name, r.disabled_at "
            "from reviewer_session s "
            "join reviewer r on r.id = s.reviewer_id "
            "where s.token_sha256 = %s and s.tenant_id = %s "
            "  and s.revoked_at is null and s.expires_at > now() "
            "  and r.disabled_at is null",
            (_digest(token), tenant_id),
        )
        row = cur.fetchone()

    return None if row is None else _row_to_reviewer(row, tenant_id)


def sign_out(conn: DbConnection, tenant_id: str, token: str) -> None:
    """End one session. Silent about a token that was not live anyway.

    Signing out has to be the one request that cannot fail: a reviewer told
    "could not sign out" will walk away from the desk believing they have.
    """
    if not token:
        return
    with conn.cursor() as cur:
        cur.execute(
            "update reviewer_session set revoked_at = now() "
            "where token_sha256 = %s and tenant_id = %s and revoked_at is null",
            (_digest(token), tenant_id),
        )
