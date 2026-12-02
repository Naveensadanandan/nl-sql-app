"""App tables for users, sessions and data sources, in schema <settings.app_schema>.

    organisations(organisation_id)                one row per tenant (created at sign-up)
    users(user_id, username, password_hash, ...)  login accounts; password is scrypt-hashed
    sessions(token_hash, user_id, expires_at)     login tokens; only the SHA-256 is stored
    data_sources(source_id, organisation_id, kind, dsn_enc, schema_name, tables, ...)
                                                  what the agent may query; DSN Fernet-encrypted
    user_permissions(user_id, permission)         what a user may do (core/permissions.py)
    semantic_terms(term_id, organisation_id, ...) the organisation's semantic layer (glossary);
                                                  source of truth, Qdrant `glossary` mirrors it
                                                  (knowledge/semantic_layer.py)

These tables are written, so they use the query store's writer connection
(results_database_url, falling back to database_url). The read-only query role never needs them.
"""

import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

from psycopg import Connection, errors, sql
from psycopg_pool import ConnectionPool

from nlsql.core.config import get_settings

_SCHEMA = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_LOCK_KEY = 727_002  # advisory lock so concurrent first-time DDL cannot race
_ready = False
_ready_lock = threading.Lock()

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS {s}.organisations (
        organisation_id text PRIMARY KEY,
        created_at      timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS {s}.users (
        user_id         text PRIMARY KEY,
        username        text NOT NULL UNIQUE,
        password_hash   text NOT NULL,
        organisation_id text NOT NULL REFERENCES {s}.organisations,
        created_at      timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS {s}.sessions (
        token_hash  text PRIMARY KEY,
        user_id     text NOT NULL REFERENCES {s}.users ON DELETE CASCADE,
        expires_at  timestamptz NOT NULL,
        created_at  timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS {s}.data_sources (
        source_id       text PRIMARY KEY,
        organisation_id text NOT NULL REFERENCES {s}.organisations,
        created_by      text NOT NULL,
        kind            text NOT NULL CHECK (kind IN ('postgres', 'csv')),
        name            text NOT NULL,
        dsn_enc         text,
        schema_name     text NOT NULL,
        tables          jsonb NOT NULL DEFAULT '[]',
        values_status   text NOT NULL DEFAULT 'pending',
        created_at      timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS {s}.user_permissions (
        user_id     text NOT NULL REFERENCES {s}.users ON DELETE CASCADE,
        permission  text NOT NULL,
        granted_by  text,
        granted_at  timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (user_id, permission)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS {s}.semantic_terms (
        term_id         text PRIMARY KEY,  -- = the Qdrant point id (indexing.point_id)
        organisation_id text NOT NULL,
        user_id         text,              -- private entry owner; NULL = whole organisation
        name            text NOT NULL,
        section         text NOT NULL CHECK (section IN ('metric', 'business_definition')),
        description     text NOT NULL,
        synonyms        jsonb NOT NULL DEFAULT '[]',
        sql_expression  text NOT NULL DEFAULT '',
        status          text NOT NULL CHECK (status IN ('proposed', 'approved', 'rejected')),
        origin          text NOT NULL CHECK (origin IN ('user', 'learned', 'upload')),
        version         integer NOT NULL DEFAULT 1,
        created_by      text,
        updated_by      text,
        approved_by     text,
        created_at      timestamptz NOT NULL DEFAULT now(),
        updated_at      timestamptz NOT NULL DEFAULT now(),
        approved_at     timestamptz,
        indexed_version integer          -- version last written to Qdrant; NULL = never
    )
    """,
    "CREATE INDEX IF NOT EXISTS data_sources_org ON {s}.data_sources (organisation_id)",
    "CREATE INDEX IF NOT EXISTS semantic_terms_org ON {s}.semantic_terms (organisation_id, status)",
    "CREATE INDEX IF NOT EXISTS sessions_expiry ON {s}.sessions (expires_at)",
)


def schema() -> sql.Identifier:
    name = get_settings().app_schema
    if not _SCHEMA.match(name):
        raise ValueError("app_schema must match [a-z_][a-z0-9_]{0,62}")
    return sql.Identifier(name)


def q(text: str) -> sql.Composed:
    """SQL with `{s}` replaced by the quoted app schema."""
    return sql.SQL(text).format(s=schema())


@lru_cache
def _pool() -> ConnectionPool:
    s = get_settings()
    return ConnectionPool(
        s.results_psycopg_url, min_size=1, max_size=s.store_pool_size, open=True, name="app"
    )


def close_pool() -> None:
    if _pool.cache_info().currsize:
        _pool().close()
        _pool.cache_clear()


def ensure_tables() -> None:
    """Create the schema and tables once per process (idempotent)."""
    global _ready
    if _ready:
        return
    with _ready_lock:
        if _ready:
            return
        with _pool().connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
            cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema()))
            cur.execute(
                "SELECT to_regclass(%s)", (f"{get_settings().app_schema}.user_permissions",)
            )
            had_permissions = (row := cur.fetchone()) is not None and row[0] is not None
            for ddl in _DDL:
                cur.execute(q(ddl))
            if not had_permissions:
                # One-time backfill when permissions are introduced: every existing user created
                # their own organisation (no invites in v0.1), so each gets the owner grants.
                # Runs only when the table is new, so a later revoke is never undone.
                from nlsql.core.permissions import OWNER_PERMISSIONS

                cur.execute(
                    q(
                        "INSERT INTO {s}.user_permissions (user_id, permission, granted_by) "
                        "SELECT u.user_id, p, 'backfill' FROM {s}.users u "
                        "CROSS JOIN unnest(%s::text[]) AS p ON CONFLICT DO NOTHING"
                    ),
                    (list(OWNER_PERMISSIONS),),
                )
        _ready = True


@contextmanager
def connection() -> Iterator[Connection[Any]]:
    """A pooled connection; the block runs in one transaction (commit on success)."""
    global _ready
    ensure_tables()
    with _pool().connection() as conn:
        try:
            yield conn
        except (errors.UndefinedTable, errors.InvalidSchemaName):
            # The schema was dropped while this process ran (e.g. a DB reset). Forget the
            # cached "ready" so the next call recreates it instead of failing until restart.
            _ready = False
            raise
