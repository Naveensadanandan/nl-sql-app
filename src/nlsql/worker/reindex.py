"""Rebuild derived indexes from Postgres.

    python -m nlsql.worker.reindex glossary [--org ORG] [--all]
        Write semantic_terms rows to Qdrant: the ones Qdrant is behind on, or --all of them.
    python -m nlsql.worker.reindex import-glossary
        One-time backfill: copy entries that exist only in Qdrant (indexed before the
        semantic_terms table existed) into Postgres. Run this once before `glossary --all`.

Value indexes (Elasticsearch) are rebuilt by the admin server's /admin/values endpoints.
"""

import argparse
import asyncio
import logging

from qdrant_client import AsyncQdrantClient

from nlsql.core.config import get_settings
from nlsql.core.tenant import normalize_organisation_id
from nlsql.knowledge import semantic_layer


async def _run(args: argparse.Namespace) -> None:
    s = get_settings()
    if not s.qdrant_url:
        raise SystemExit("NLSQL_QDRANT_URL is not set")
    qdrant = AsyncQdrantClient(url=s.qdrant_url)
    try:
        if args.command == "import-glossary":
            print(f"imported {await semantic_layer.import_from_qdrant(qdrant)} terms")
        else:
            org = normalize_organisation_id(args.org) if args.org else None
            n = await semantic_layer.reindex(qdrant, org, everything=args.all)
            print(f"indexed {n} terms")
    finally:
        await qdrant.close()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m nlsql.worker.reindex")
    sub = parser.add_subparsers(dest="command", required=True)
    g = sub.add_parser("glossary", help="Postgres semantic_terms -> Qdrant")
    g.add_argument("--org", help="only this organisation")
    g.add_argument("--all", action="store_true", help="every term, not only stale ones")
    sub.add_parser("import-glossary", help="Qdrant-only entries -> Postgres (one-time)")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run(parser.parse_args()))


if __name__ == "__main__":
    main()
