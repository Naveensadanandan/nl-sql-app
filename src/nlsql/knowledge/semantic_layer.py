"""The organisation's semantic layer: business terms and metrics, stored in Postgres.

Table `semantic_terms` (core/app_db.py) is the source of truth. The Qdrant `glossary`
collection (retrieval/glossary_search.py) is a derived index that the agent searches. A
term's `term_id` is its Qdrant point id (`indexing.point_id`: organisation, owner, section,
lower(name)), so a term has exactly one row and one point.

Every write goes to Postgres first, then to Qdrant (`sync`). If Qdrant is down, the row is saved
with `indexed_version < version` and `python -m nlsql.worker.reindex glossary` catches it up.

Where terms come from (`origin`):
- user     added or edited in the app (POST /semantic-layer); proposed, or approved at once
- learned  drafted by define_terms and saved after a successful answer (remember_definitions).
           Inserted only if missing: a draft never overwrites an existing entry.
- upload   admin CSV upload; replaces the entry with the same name and section

Lifecycle: proposed -> approved, or rejected. Proposed and approved terms are both used by the
agent (approved first). Rejected terms stay in Qdrant with status `rejected`, which search never
returns. Every change bumps `version`.
"""

import asyncio
import logging
import re
from typing import Any, Literal

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from nlsql.core import app_db
from nlsql.core.config import get_settings
from nlsql.worker.indexing import GlossaryRow, index_glossary, point_id

Origin = Literal["user", "learned", "upload"]
Status = Literal["proposed", "approved", "rejected"]
TERM_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

log = logging.getLogger(__name__)

_COLS = (
    "term_id, organisation_id, user_id, name, section, description, synonyms, sql_expression, "
    "status, origin, version, created_by, updated_by, approved_by, created_at, updated_at, "
    "approved_at, indexed_version"
)
# Shared entries, plus private ones only for their owner (same rule as glossary_search).
_VISIBLE = "organisation_id = %s AND (user_id IS NULL OR user_id = %s)"
# On approve, record who and when; leaving approved clears it.
_APPROVAL = (
    "approved_by = CASE WHEN EXCLUDED.status = 'approved' THEN EXCLUDED.updated_by END, "
    "approved_at = CASE WHEN EXCLUDED.status = 'approved' THEN now() END"
)


def to_row(rec: dict[str, Any]) -> GlossaryRow:
    return GlossaryRow(
        name=rec["name"],
        description=rec["description"],
        section=rec["section"],
        synonyms=list(rec["synonyms"] or []),
        status=rec["status"],
        user_id=rec["user_id"],
        sql_expression=rec["sql_expression"] or "",
    )


def _params(org: str, row: GlossaryRow, origin: Origin, actor: str | None) -> tuple[Any, ...]:
    return (
        point_id(org, row),
        org,
        row.user_id,
        row.name.strip(),
        row.section,
        row.description.strip(),
        Jsonb(row.synonyms),
        row.sql_expression.strip(),
        row.status,
        origin,
        actor,
        actor,
        actor if row.status == "approved" else None,
    )


_INSERT = (
    "INSERT INTO {s}.semantic_terms (term_id, organisation_id, user_id, name, section, "
    "description, synonyms, sql_expression, status, origin, created_by, updated_by, approved_by, "
    "approved_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
    "CASE WHEN %s::text IS NOT NULL THEN now() END) "
)
# Replace the entry with the same name/section (the user's edit or an upload wins). The org
# check is belt and braces: term_id already includes the organisation.
_REPLACE = (
    "ON CONFLICT (term_id) DO UPDATE SET name = EXCLUDED.name, "
    "description = EXCLUDED.description, synonyms = EXCLUDED.synonyms, "
    "sql_expression = EXCLUDED.sql_expression, status = EXCLUDED.status, "
    "updated_by = EXCLUDED.updated_by, updated_at = now(), "
    "version = semantic_terms.version + 1, " + _APPROVAL + " "
    "WHERE semantic_terms.organisation_id = EXCLUDED.organisation_id "
)


def _insert_params(
    org: str, row: GlossaryRow, origin: Origin, actor: str | None
) -> tuple[Any, ...]:
    p = _params(org, row, origin, actor)
    return (*p, p[-1])  # approved_at follows approved_by


def list_terms(
    organisation_id: str, user_id: str | None, status: Status | None = None
) -> list[dict[str, Any]]:
    """Terms visible to the user, sorted by section and name."""
    with app_db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            app_db.q(
                f"SELECT {_COLS} FROM {{s}}.semantic_terms WHERE {_VISIBLE} "  # noqa: S608 - constants only
                "AND (%s::text IS NULL OR status = %s) ORDER BY section, lower(name)"
            ),
            (organisation_id, user_id, status, status),
        )
        return list(cur.fetchall())


def upsert_term(
    organisation_id: str, row: GlossaryRow, actor: str, origin: Origin = "user"
) -> dict[str, Any]:
    """Add a term, or replace the one with the same name and section. Returns the row."""
    with app_db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            app_db.q(_INSERT + _REPLACE + f"RETURNING {_COLS}"),
            _insert_params(organisation_id, row, origin, actor),
        )
        rec = cur.fetchone()
    if rec is None:  # only if term_id belonged to another organisation (cannot happen)
        raise ValueError("term id conflict")
    return rec


def upsert_many(
    organisation_id: str, rows: list[GlossaryRow], actor: str, origin: Origin
) -> list[dict[str, Any]]:
    """Admin upload: replace each row's entry, in one transaction."""
    out: list[dict[str, Any]] = []
    with app_db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        for row in rows:
            cur.execute(
                app_db.q(_INSERT + _REPLACE + f"RETURNING {_COLS}"),
                _insert_params(organisation_id, row, origin, actor),
            )
            if rec := cur.fetchone():
                out.append(rec)
    return out


def insert_missing(
    organisation_id: str, rows: list[GlossaryRow], origin: Origin, actor: str | None = None
) -> list[dict[str, Any]]:
    """Insert only the rows with no entry yet (drafts never overwrite). Returns the new rows."""
    out: list[dict[str, Any]] = []
    with app_db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        for row in rows:
            cur.execute(
                app_db.q(_INSERT + f"ON CONFLICT (term_id) DO NOTHING RETURNING {_COLS}"),
                _insert_params(organisation_id, row, origin, actor),
            )
            if rec := cur.fetchone():
                out.append(rec)
    return out


def set_status(
    organisation_id: str, user_id: str | None, term_id: str, status: Status, actor: str
) -> dict[str, Any] | None:
    """Approve / reject / reopen a visible term. None if there is no such term."""
    with app_db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            app_db.q(
                "UPDATE {s}.semantic_terms SET status = %s, updated_by = %s, updated_at = now(), "  # noqa: S608 - constants only
                "version = version + 1, "
                "approved_by = CASE WHEN %s::text = 'approved' THEN %s::text END, "
                "approved_at = CASE WHEN %s::text = 'approved' THEN now() END "
                f"WHERE term_id = %s AND {_VISIBLE} RETURNING {_COLS}"
            ),
            (status, actor, status, actor, status, term_id, organisation_id, user_id),
        )
        return cur.fetchone()


def mark_indexed(recs: list[dict[str, Any]]) -> None:
    """Record that these versions are in Qdrant (a newer edit keeps its row stale)."""
    if not recs:
        return
    with app_db.connection() as conn, conn.cursor() as cur:
        cur.executemany(
            app_db.q(
                "UPDATE {s}.semantic_terms SET indexed_version = %s "
                "WHERE term_id = %s AND version = %s"
            ),
            [(r["version"], r["term_id"], r["version"]) for r in recs],
        )


def stale_terms(
    organisation_id: str | None = None, everything: bool = False
) -> list[dict[str, Any]]:
    """Rows Qdrant is behind on (or all rows), optionally for one organisation."""
    with app_db.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            app_db.q(
                f"SELECT {_COLS} FROM {{s}}.semantic_terms "  # noqa: S608 - constants only
                "WHERE (%s::text IS NULL OR organisation_id = %s) "
                "AND (%s::boolean OR indexed_version IS DISTINCT FROM version) "
                "ORDER BY organisation_id"
            ),
            (organisation_id, organisation_id, everything),
        )
        return list(cur.fetchall())


# ---------------------------------------------------------------------------- Qdrant mirror


async def sync(qdrant: AsyncQdrantClient, recs: list[dict[str, Any]]) -> bool:
    """Upsert these rows into Qdrant. False (logged, not raised) if Qdrant is unavailable."""
    if not recs:
        return True
    try:
        by_org: dict[str, list[dict[str, Any]]] = {}
        for r in recs:
            by_org.setdefault(r["organisation_id"], []).append(r)
        for org, group in by_org.items():
            await index_glossary(qdrant, org, [to_row(r) for r in group])
        await asyncio.to_thread(mark_indexed, recs)
    except Exception as e:  # noqa: BLE001 - Postgres has it; reindex catches Qdrant up
        log.warning("semantic layer: Qdrant sync failed: %s", type(e).__name__)
        return False
    return True


async def save_drafts(
    qdrant: AsyncQdrantClient, organisation_id: str, rows: list[GlossaryRow]
) -> int:
    """Save define_terms drafts as `proposed`, org-wide. Never overwrites an existing entry.

    An entry that exists only in Qdrant (indexed before this table existed) also counts as
    existing. Returns how many drafts were saved.
    """
    fresh = [r.model_copy(update={"status": "proposed", "user_id": None}) for r in rows]
    ids = [point_id(organisation_id, r) for r in fresh]
    try:
        found = await qdrant.retrieve(
            get_settings().glossary_collection, ids=ids, with_payload=False
        )
        in_qdrant = {str(p.id) for p in found}
    except UnexpectedResponse as e:
        if e.status_code != 404:  # 404: no collection yet, so nothing exists
            raise
        in_qdrant = set()
    new = [r for r, pid in zip(fresh, ids, strict=True) if pid not in in_qdrant]
    if not new:
        return 0
    inserted = await asyncio.to_thread(insert_missing, organisation_id, new, "learned")
    await sync(qdrant, inserted)
    return len(inserted)


async def reindex(
    qdrant: AsyncQdrantClient, organisation_id: str | None = None, everything: bool = False
) -> int:
    """Write Postgres terms to Qdrant: the stale ones, or all of them. Returns the count."""
    recs = await asyncio.to_thread(stale_terms, organisation_id, everything)
    if recs and not await sync(qdrant, recs):
        raise RuntimeError("Qdrant sync failed")
    return len(recs)


async def import_from_qdrant(qdrant: AsyncQdrantClient) -> int:
    """One-time backfill: copy glossary entries that exist only in Qdrant into Postgres.

    For deployments that indexed glossaries before `semantic_terms` existed. Existing rows are
    left alone. The demo organisation is skipped (it is seeded from code).
    """
    s = get_settings()
    if not await qdrant.collection_exists(s.glossary_collection):
        return 0
    added, offset = 0, None
    while True:
        points, offset = await qdrant.scroll(
            s.glossary_collection,
            scroll_filter=models.Filter(
                must_not=[
                    models.FieldCondition(
                        key="organisation_id",
                        match=models.MatchValue(value=s.demo_organisation_id),
                    )
                ]
            ),
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        by_org: dict[str, list[GlossaryRow]] = {}
        for p in points:
            pl = p.payload or {}
            try:
                row = GlossaryRow.model_validate(pl)
            except ValueError:
                continue
            org = pl.get("organisation_id")
            if org and point_id(org, row) == str(p.id):  # only well-formed points
                by_org.setdefault(org, []).append(row)
        for org, rows in by_org.items():
            recs = await asyncio.to_thread(insert_missing, org, rows, "upload", "import")
            await asyncio.to_thread(mark_indexed, recs)  # they came from Qdrant
            added += len(recs)
        if offset is None:
            return added
