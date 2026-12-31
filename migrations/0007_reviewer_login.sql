-- 0007_reviewer_login: the signature on an approval becomes a real one.
--
-- Until now `approval.reviewer` was whatever the desk's name box contained.
-- Nothing checked it, the page said so, and the row it produced was worth
-- exactly as much as a sticky note -- which is a problem, because that row is
-- the record of who released money the policy refused to release by itself.
--
-- Two tables, no new dependency. Password hashing is `hashlib.scrypt`, which
-- is in the standard library and backed by OpenSSL; there is no passlib, no
-- argon2-cffi and no JWT library in this project and this migration does not
-- add a reason for one.
--
-- What is deliberately NOT here:
--   * no role or permission column. There is one power -- answering a waiting
--     case -- so a role column would describe a distinction the code does not
--     make, and a column nothing reads is a claim nothing keeps true.
--   * no `last_login_at` on `reviewer`. The sessions are rows; the newest one
--     is the answer, and a denormalised copy is a second truth to keep.
--   * no failed-attempt counter and no lockout. A lockout is a way to put a
--     reviewer out of their own desk from outside, and the throttle here is
--     scrypt itself: ~176 ms a verification on the laptop this runs on, so
--     about 6 guesses a second against a listener that bootstrap still
--     refuses to bind anywhere but 127.0.0.1. A failed login writes an
--     `event` row instead, where the audit can see it.

-- --------------------------------------------------------------- people --

create table reviewer (
    id            bigint      generated always as identity primary key,
    tenant_id     text        not null references tenant (tenant_id),

    -- The login name. An email because that is what a person at a store has;
    -- lowercased by the application before it ever gets here, so the unique
    -- index below is the whole of the uniqueness rule.
    email         text        not null,

    -- What goes on the approval row. Separate from `email` because an
    -- approval is read by a person later -- "Priya Nair" explains itself and
    -- "p.nair@lamploom.example" has to be looked up.
    display_name  text        not null,

    -- The hash and the parameters it was made with, in one field:
    --     scrypt$<n>$<r>$<p>$<salt-b64>$<hash-b64>
    -- Parameters travel with the hash so the cost can be raised later without
    -- a migration and without invalidating anybody's password -- an old hash
    -- still says how to check it, and the application rewrites it on the next
    -- successful sign-in. A bare hash column is the thing that makes raising
    -- the cost a flag day.
    password_hash text        not null,

    created_at    timestamptz not null default now(),

    -- Set rather than deleting the row. The approvals this person signed must
    -- keep naming somebody, so the row cannot go; `disabled_at` is how they
    -- stop being able to sign in. Revoking their live sessions is a separate
    -- act and the application does both.
    disabled_at   timestamptz,

    -- So a child can reference this row tenant-first, the way `approval`
    -- references `decision`. 0001's convention is that tenant_id is part of
    -- every foreign key, and this is what makes that possible here.
    constraint reviewer_tenant_key unique (tenant_id, id),

    constraint reviewer_email_lowercase check (email = lower(email)),
    constraint reviewer_email_not_blank check (length(trim(email)) > 0),
    constraint reviewer_display_name_not_blank check (length(trim(display_name)) > 0)
);

-- One account per address per store. Two stores may have the same person.
create unique index reviewer_email_key on reviewer (tenant_id, lower(email));


-- ------------------------------------------------------------- sessions --

create table reviewer_session (
    -- The session's identity is the SHA-256 of the token, never the token.
    -- The raw value exists in one place, the reviewer's cookie, so a database
    -- dump -- or this table on a screen during a demonstration -- is not a
    -- set of live sessions. SHA-256 and not scrypt on purpose: the token is
    -- 256 bits from `secrets.token_urlsafe`, so there is no guessing to slow
    -- down, and a 176 ms hash on every single request would be absurd.
    token_sha256  text        primary key,

    tenant_id     text        not null,
    reviewer_id   bigint      not null,

    created_at    timestamptz not null default now(),

    -- Always set. A session with no end is a password that never expires and
    -- a laptop left open is the ordinary case this is about.
    expires_at    timestamptz not null,

    -- Signing out, or an administrator revoking. Kept rather than deleted so
    -- "this session was ended at 18:40" stays answerable.
    revoked_at    timestamptz,

    constraint reviewer_session_ends_after_it_starts check (expires_at > created_at),

    -- Tenant-first, like every other foreign key in this schema. It also makes
    -- the separate reference to `tenant` unnecessary: a row cannot name a
    -- store its own reviewer does not belong to.
    foreign key (tenant_id, reviewer_id) references reviewer (tenant_id, id)
);

-- The query on every authenticated request is by primary key, so it needs no
-- index. This one serves "every live session of this person", which is what
-- disabling an account and signing out everywhere both have to do.
--
-- Tenant-first, so it also serves the foreign key above --
-- `tests/test_rebuild.py` requires every foreign key column to lead an index,
-- and the first draft of this file had single-column foreign keys that no
-- index led. The fix was the keys, not the indexes.
create index reviewer_session_owner_idx
    on reviewer_session (tenant_id, reviewer_id, expires_at desc);


-- ------------------------------------------------- the signature itself --

-- `approval.reviewer` keeps its text, because every approval already written
-- has a name in it and those rows are history. New rows get this as well: the
-- account that was signed in. Null for the rows that predate this migration,
-- and null is the honest value -- there was no account, so there is no id to
-- backfill and inventing one would make an unchecked name look checked.
-- Nullable, and the composite key is MATCH SIMPLE, so a row from before this
-- migration -- tenant set, reviewer_id null -- satisfies it without naming an
-- account that does not exist.
alter table approval
    add column reviewer_id bigint,
    add foreign key (tenant_id, reviewer_id) references reviewer (tenant_id, id);

comment on column approval.reviewer is
    'The name written onto this approval. Before migration 0007 it was typed '
    'into a box nothing checked; from 0007 the application copies it from the '
    'signed-in account named by reviewer_id, and the two agree by '
    'construction. Kept as text so the row still reads on its own after an '
    'account is renamed.';

comment on column approval.reviewer_id is
    'The account that was signed in when this answer was recorded. Null means '
    'the row predates reviewer login (migration 0007) and its name was never '
    'checked against anything.';

-- "Every approval this person signed", and it serves the key above.
create index approval_reviewer_idx on approval (tenant_id, reviewer_id);
