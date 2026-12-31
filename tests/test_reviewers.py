"""Accounts and sessions: what a password is worth once it is stored.

These are tests of the store layer. What they are mostly checking is that
secrets do not survive being written down -- the password is not in the
`reviewer` row and the session token is not in the `reviewer_session` row --
because those two properties are the entire difference between a login and a
name box, and neither of them is visible from the outside once it is wrong.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nivaranam.store import reviewers
from nivaranam.store.db import DbConnection
from tests.conftest import TENANT, seed_store

PASSWORD = "correct horse battery staple"
EMAIL = "priya@lamploom.example"


def make(conn: DbConnection, email: str = "priya@lamploom.example", **kw: object) -> reviewers.Reviewer:
    seed_store(conn)
    created = reviewers.add(
        conn,
        TENANT,
        email=email,
        display_name=str(kw.pop("display_name", "Priya Nair")),
        password=str(kw.pop("password", PASSWORD)),
    )
    conn.commit()
    return created


def stored_hash(conn: DbConnection, reviewer_id: int) -> str:
    with conn.cursor() as cur:
        cur.execute("select password_hash from reviewer where id = %s", (reviewer_id,))
        row = cur.fetchone()
    assert row is not None
    return str(row["password_hash"])


# --- the password ------------------------------------------------------


def test_the_password_itself_is_not_in_the_row(db: DbConnection) -> None:
    """The one property that makes a stolen dump less than a list of logins."""
    priya = make(db)
    assert PASSWORD not in stored_hash(db, priya.id)


def test_the_stored_hash_says_how_to_check_it(db: DbConnection) -> None:
    """Parameters travel with the hash, so the cost can be raised later.

    A bare hash column makes raising the work factor a flag day: nothing in
    the database says which cost an old row was made with, so every password
    has to be reset at once. This format says it per row.
    """
    priya = make(db)
    scheme, n, r, p, salt, digest = stored_hash(db, priya.id).split("$")
    assert scheme == "scrypt"
    assert (int(n), int(r), int(p)) == (2**15, 8, 1)
    assert salt and digest and salt != digest


def test_the_same_password_twice_is_not_the_same_hash(db: DbConnection) -> None:
    """Salted. Otherwise two people sharing a password are visibly a pair."""
    priya = make(db)
    dev = make(db, email="dev@lamploom.example", display_name="Dev Rao")
    assert stored_hash(db, priya.id) != stored_hash(db, dev.id)


def test_a_blank_password_is_refused(db: DbConnection) -> None:
    seed_store(db)
    with pytest.raises(reviewers.RefusedToAdd, match="password"):
        reviewers.add(db, TENANT, email="x@y.example", display_name="X", password="   ")


def test_two_accounts_cannot_share_an_address(db: DbConnection) -> None:
    make(db)
    with pytest.raises(reviewers.RefusedToAdd, match="already"):
        reviewers.add(
            db, TENANT, email="PRIYA@lamploom.example", display_name="Someone", password=PASSWORD
        )


# --- signing in --------------------------------------------------------


def test_the_right_password_opens_a_session(db: DbConnection) -> None:
    priya = make(db)
    opened = reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD)
    db.commit()
    assert opened is not None
    assert opened.reviewer.id == priya.id
    assert opened.reviewer.display_name == "Priya Nair"
    assert len(opened.token) >= 32


def test_a_wrong_password_opens_nothing(db: DbConnection) -> None:
    make(db)
    assert reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password="guess") is None


def test_an_address_with_no_account_opens_nothing(db: DbConnection) -> None:
    """Same answer as a wrong password, so the reply is not an account oracle."""
    make(db)
    assert reviewers.sign_in(db, TENANT, email="nobody@lamploom.example", password=PASSWORD) is None


def test_an_address_is_matched_without_case(db: DbConnection) -> None:
    """Nobody remembers how they capitalised their own email."""
    make(db)
    assert reviewers.sign_in(db, TENANT, email="Priya@LampLoom.example", password=PASSWORD)


def test_the_session_token_is_not_in_the_database(db: DbConnection) -> None:
    """The raw token lives in one place: the reviewer's cookie.

    So this table on a screen during a demonstration, or in a dump, is not a
    set of live sessions somebody can put in their own browser.
    """
    make(db)
    opened = reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD)
    db.commit()
    assert opened is not None

    with db.cursor() as cur:
        cur.execute("select token_sha256 from reviewer_session")
        stored = [str(row["token_sha256"]) for row in cur.fetchall()]
    assert stored
    assert opened.token not in stored
    assert not any(opened.token in value for value in stored)


# --- using and ending a session ----------------------------------------


def test_a_live_session_names_its_reviewer(db: DbConnection) -> None:
    priya = make(db)
    opened = reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD)
    db.commit()
    assert opened is not None

    found = reviewers.whoever_holds(db, TENANT, opened.token)
    assert found is not None
    assert found.id == priya.id


def test_a_token_nobody_was_given_names_nobody(db: DbConnection) -> None:
    make(db)
    assert reviewers.whoever_holds(db, TENANT, "not-a-token-anyone-was-issued") is None


def test_an_expired_session_is_not_a_session(db: DbConnection) -> None:
    make(db)
    opened = reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD)
    db.commit()
    assert opened is not None

    # Moved whole, not just its end: `reviewer_session_ends_after_it_starts`
    # refuses a row that expired before it began, and so it should -- so this
    # is a session opened thirteen hours ago rather than an impossible one.
    opened_at = datetime.now(tz=UTC) - timedelta(hours=13)
    with db.cursor() as cur:
        cur.execute(
            "update reviewer_session set created_at = %s, expires_at = %s",
            (opened_at, opened_at + timedelta(hours=reviewers.SESSION_HOURS)),
        )
    db.commit()

    assert reviewers.whoever_holds(db, TENANT, opened.token) is None


def test_signing_out_ends_the_session(db: DbConnection) -> None:
    make(db)
    opened = reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD)
    db.commit()
    assert opened is not None

    reviewers.sign_out(db, TENANT, opened.token)
    db.commit()
    assert reviewers.whoever_holds(db, TENANT, opened.token) is None


def test_a_session_is_not_a_session_at_another_store(db: DbConnection) -> None:
    """Every other query in this project is scoped by tenant; so is this one."""
    make(db)
    opened = reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD)
    db.commit()
    assert opened is not None

    seed_store(db, tenant_id="t2", customer_ref="c2", order_ref="O2")
    assert reviewers.whoever_holds(db, "t2", opened.token) is None


# --- taking an account away ---------------------------------------------


def test_a_disabled_account_cannot_sign_in(db: DbConnection) -> None:
    make(db)
    reviewers.disable(db, TENANT, email="priya@lamploom.example")
    db.commit()
    assert reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD) is None


def test_disabling_an_account_ends_the_sessions_it_already_had(db: DbConnection) -> None:
    """Otherwise "disabled" means "cannot sign in again", which is not the ask.

    The person being removed from the desk is already at the desk. A cookie
    that keeps working until it expires on its own is the whole of the hole.
    """
    make(db)
    opened = reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD)
    db.commit()
    assert opened is not None
    assert reviewers.whoever_holds(db, TENANT, opened.token) is not None

    reviewers.disable(db, TENANT, email="priya@lamploom.example")
    db.commit()
    assert reviewers.whoever_holds(db, TENANT, opened.token) is None


def test_a_disabled_account_still_names_the_approvals_it_signed(db: DbConnection) -> None:
    """The row is disabled, never deleted: an approval must keep naming somebody."""
    priya = make(db)
    reviewers.disable(db, TENANT, email="priya@lamploom.example")
    db.commit()

    listed = reviewers.everyone(db, TENANT)
    assert [(r.email, r.disabled) for r in listed] == [("priya@lamploom.example", True)]
    assert listed[0].id == priya.id


def test_a_new_password_ends_the_old_sessions(db: DbConnection) -> None:
    """Changing a password is what somebody does when they think it leaked."""
    make(db)
    opened = reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD)
    db.commit()
    assert opened is not None

    reviewers.set_password(db, TENANT, email="priya@lamploom.example", password="a longer one now")
    db.commit()

    assert reviewers.whoever_holds(db, TENANT, opened.token) is None
    assert reviewers.sign_in(db, TENANT, email="priya@lamploom.example", password=PASSWORD) is None
    assert reviewers.sign_in(
        db, TENANT, email="priya@lamploom.example", password="a longer one now"
    )


def test_nobody_signed_up_is_a_question_the_desk_can_ask(db: DbConnection) -> None:
    """A fresh clone is closed, not open, and has to say which command opens it."""
    seed_store(db)
    assert reviewers.anybody(db, TENANT) is False
    make(db)
    assert reviewers.anybody(db, TENANT) is True


def test_an_account_can_be_put_back(db: DbConnection) -> None:
    """Disabling by mistake, and coming back from leave, are both ordinary.

    Without this the only way back from `disable` is SQL by hand, which is a
    trap rather than a policy -- nothing about taking somebody off the desk
    says they are never returning to it.
    """
    make(db)
    reviewers.disable(db, TENANT, email=EMAIL)
    db.commit()
    assert reviewers.sign_in(db, TENANT, email=EMAIL, password=PASSWORD) is None

    assert reviewers.enable(db, TENANT, email=EMAIL) is True
    db.commit()
    assert reviewers.sign_in(db, TENANT, email=EMAIL, password=PASSWORD) is not None


def test_putting_back_an_account_does_not_revive_its_old_sessions(db: DbConnection) -> None:
    """The cookies were revoked when the account was disabled; they stay revoked.

    Otherwise "disabled for three weeks" ends with a laptop in a drawer still
    holding a working session.
    """
    make(db)
    opened = reviewers.sign_in(db, TENANT, email=EMAIL, password=PASSWORD)
    db.commit()
    assert opened is not None

    reviewers.disable(db, TENANT, email=EMAIL)
    reviewers.enable(db, TENANT, email=EMAIL)
    db.commit()

    assert reviewers.whoever_holds(db, TENANT, opened.token) is None


def test_putting_back_an_account_nobody_disabled_changes_nothing(db: DbConnection) -> None:
    make(db)
    assert reviewers.enable(db, TENANT, email=EMAIL) is False
