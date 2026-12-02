"""The organisation's semantic layer (knowledge/semantic_layer.py): list, add, approve, reject.

    GET  /semantic-layer                      needs semantic_layer:view
    POST /semantic-layer                      needs semantic_layer:edit  (add, or replace by
                                              name + section; approve=true approves at once)
    POST /semantic-layer/{term_id}/approve    needs semantic_layer:edit
    POST /semantic-layer/{term_id}/reject     needs semantic_layer:edit

The organisation always comes from the session. Each write saves to Postgres, then indexes the
term in Qdrant so the next question can use it. `indexed: false` in a response means Qdrant was
unavailable: the term is saved and `python -m nlsql.worker.reindex glossary` indexes it.
"""

from typing import Annotated, Any, Literal

import anyio
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from nlsql.api.deps import require
from nlsql.core.accounts import User
from nlsql.core.config import get_settings
from nlsql.knowledge import semantic_layer
from nlsql.retrieval.glossary_search import client
from nlsql.worker.indexing import GlossaryRow

router = APIRouter(prefix="/semantic-layer", tags=["semantic-layer"])

Viewer = Annotated[User, Depends(require("semantic_layer:view"))]
Editor = Annotated[User, Depends(require("semantic_layer:edit"))]


class TermIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    section: Literal["metric", "business_definition"]
    description: str = Field(min_length=1, max_length=2000)
    synonyms: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list, max_length=50
    )
    sql_expression: str = Field(default="", max_length=2000)
    approve: bool = Field(default=False, description="Save as approved instead of proposed")


class TermOut(BaseModel):
    term_id: str
    name: str
    section: str
    description: str
    synonyms: list[str]
    sql_expression: str
    status: str
    origin: str
    version: int
    private: bool
    created_by: str | None
    updated_by: str | None
    approved_by: str | None
    updated_at: str
    approved_at: str | None
    indexed: bool


def _out(rec: dict[str, Any]) -> TermOut:
    return TermOut(
        term_id=rec["term_id"],
        name=rec["name"],
        section=rec["section"],
        description=rec["description"],
        synonyms=list(rec["synonyms"] or []),
        sql_expression=rec["sql_expression"] or "",
        status=rec["status"],
        origin=rec["origin"],
        version=rec["version"],
        private=rec["user_id"] is not None,
        created_by=rec["created_by"],
        updated_by=rec["updated_by"],
        approved_by=rec["approved_by"],
        updated_at=rec["updated_at"].isoformat(),
        approved_at=rec["approved_at"].isoformat() if rec["approved_at"] else None,
        indexed=rec["indexed_version"] == rec["version"],
    )


async def _index(rec: dict[str, Any]) -> TermOut:
    """Mirror one saved row to Qdrant; the response says whether that worked."""
    if get_settings().qdrant_url and await semantic_layer.sync(client(), [rec]):
        rec = {**rec, "indexed_version": rec["version"]}
    return _out(rec)


@router.get("")
async def list_terms(
    user: Viewer, status: Literal["proposed", "approved", "rejected"] | None = None
) -> dict[str, object]:
    recs = await anyio.to_thread.run_sync(
        semantic_layer.list_terms, user.organisation_id, user.user_id, status
    )
    return {
        "terms": [_out(r) for r in recs],
        "can_edit": user.can("semantic_layer:edit"),
        "glossary_enabled": bool(get_settings().qdrant_url),
    }


@router.post("", status_code=201)
async def save_term(body: TermIn, user: Editor) -> TermOut:
    row = GlossaryRow(
        name=body.name.strip(),
        section=body.section,
        description=body.description.strip(),
        synonyms=[s.strip() for s in body.synonyms if s.strip()],
        sql_expression=body.sql_expression.strip(),
        status="approved" if body.approve else "proposed",
    )
    rec = await anyio.to_thread.run_sync(
        semantic_layer.upsert_term, user.organisation_id, row, user.username
    )
    return await _index(rec)


async def _set(term_id: str, status: semantic_layer.Status, user: User) -> TermOut:
    if not semantic_layer.TERM_ID.match(term_id):
        raise HTTPException(422, "invalid term_id")
    rec = await anyio.to_thread.run_sync(
        semantic_layer.set_status,
        user.organisation_id,
        user.user_id,
        term_id,
        status,
        user.username,
    )
    if rec is None:
        raise HTTPException(404, "unknown term")
    return await _index(rec)


@router.post("/{term_id}/approve")
async def approve_term(term_id: str, user: Editor) -> TermOut:
    return await _set(term_id, "approved", user)


@router.post("/{term_id}/reject")
async def reject_term(term_id: str, user: Editor) -> TermOut:
    return await _set(term_id, "rejected", user)
