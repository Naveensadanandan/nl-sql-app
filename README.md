# Meridian

Meridian is a natural-language analytics app. Ask questions about your data in plain English and get back a SQL result table, along with an
explanation of how the question was read. The app works over uploaded CSVs or a connected Postgres
database. Generated SQL is read-only and validated before it runs. Every business term in an answer
traces back to a definition you can see.

> New to the project? [PROJECT.md](PROJECT.md) covers what Meridian does and why, without the
> technical detail. This file covers architecture, deployment and conventions.
>
> In the code, the Python package is still `nlsql` and settings use the `NLSQL_` prefix.

**Status:** v0.1 MVP (`0.1.0`). The roadmap and exit criteria are in
[docs/development-plan.md](docs/development-plan.md).

---

## Contents

- [Architecture](#architecture)
- [How a question is answered](#how-a-question-is-answered)
- [Tech stack](#tech-stack)
- [Repository layout](#repository-layout)
- [Deployment](#deployment)
- [Configuration](#configuration)
- [API](#api)
- [SQL safety](#sql-safety)
- [Business definitions (semantic layer)](#business-definitions-semantic-layer)
- [Auth and tenant isolation](#auth-and-tenant-isolation)
- [Evals and testing](#evals-and-testing)
- [Development conventions](#development-conventions)
- [Further reading](#further-reading)

---

## Architecture

```
 Browser ──▶ Streamlit UI ──HTTPS + Bearer token──▶ FastAPI
                                                              │
                                                              ▼
                                                     LangGraph agent ──▶ OpenRouter (LLMs)
                                                              │
        ┌──────────────────────┬──────────────────────┬───────┴───────────────┐
        ▼                      ▼                      ▼                       ▼
  App Postgres           Elasticsearch           Qdrant              User's Postgres
  users, sessions,       distinct column values  glossary,           (read-only role,
  sources, glossary,     per organisation        schema_docs,        URL stored
  query_log, CSV data    (value resolution)      query_examples      Fernet-encrypted)
  in ws_<id> schemas
```

- **Postgres is the source of truth.** Elasticsearch and Qdrant are derived indexes that can be
  rebuilt from it.
- The **UI is only a front end**. It holds a login token and never sees a database URL.
- A separate **admin server** (`nlsql.admin.main`) loads glossary CSVs, indexes category values
  into Elasticsearch, and manages user permissions. Every call needs `X-Admin-Key`. It is
  deployed on a private network only and is never exposed publicly.

## How a question is answered

The agent is a LangGraph state graph in [src/nlsql/agent/graph.py](src/nlsql/agent/graph.py).
Each node is a small function `(state) -> partial state update`.

```
START ─┬─ guard ──────────────────────────────────────────┐
       ├─ fetch_schema (cached) ──────────────────────────┤
       └─ extract_entities ─┬─ resolve_values (ES) ───────┼─▶ gather ─┬─▶ reject ─▶ save_result
                            └─ retrieve_glossary (Qdrant) ┘           │
                                                                      ▼
                                                               define_terms
                                                                      │
                                    generate_sql ─▶ validate_sql ─▶ execute_sql ─▶ respond
                                                         ▲    │          │            │
                                                         │    ▼          ▼            ├─▶ save_result
                                                         └── debug_sql ◀─┘            └─▶ remember_definitions
```

| Node | What it does |
|---|---|
| `guard` | Rejects questions that are out of scope or unsafe (fast model) |
| `fetch_schema` | Reflects the target tables. The result is cached (`NLSQL_SCHEMA_CACHE_TTL_SECONDS`) |
| `extract_entities` | Pulls literal values, business terms, and vague periods or cutoffs ("recently", "high") out of the question (fast model) |
| `resolve_values` | Matches literal values to stored ones through Elasticsearch, for example "5l coconut oil" to `5000 ml Coconut Oil` |
| `retrieve_glossary` | Finds glossary definitions in Qdrant above `glossary_min_score` |
| `define_terms` | Drafts definitions for terms the glossary missed. Drafts must cite real schema columns, or they are dropped |
| `generate_sql` | Writes SQL from the schema, resolved values and definitions (strong model) |
| `validate_sql` | Runs the sqlglot AST checks (see [SQL safety](#sql-safety)) |
| `execute_sql` | Runs the query in a read-only transaction with a timeout and row cap |
| `debug_sql` | Repairs failing SQL, up to `sql_max_debug_attempts` (default 3) times (strong model) |
| `respond` | Builds the `Interpretation` without an LLM: SQL, definitions, value matches, assumptions and repairs |
| `save_result` | Writes the `query_log` row now. Result rows are written in the background |
| `remember_definitions` | Saves new drafts as `proposed` glossary entries in the background |

The first four branches start in parallel, so the guard does not delay anything else. Slow work
(result rows, saved definitions) runs off the response path through `core/background.spawn`.

`POST /ask` returns a summary and a `question_id`. The client then reads the full answer (SQL,
rows, `interpretation`) from `GET /questions/{id}`, polling while `rows_status` is `saving`.

## Tech stack

| Area | Technology |
|---|---|
| Agent | LangGraph (`langgraph>=1.0`) on LangChain |
| LLMs | OpenRouter via `langchain-openrouter`. Fast and strong model tiers are built only in `core/llm.py` |
| API | FastAPI + Uvicorn, Pydantic v2, pydantic-settings |
| UI | Streamlit |
| App database | Postgres 16 (SQLAlchemy 2 + psycopg 3) |
| Value search | Elasticsearch 8 |
| Vector search | Qdrant, with fastembed embeddings |
| SQL safety | sqlglot |
| Secrets | `cryptography` (Fernet) for stored database URLs |
| Observability and evals | LangSmith |
| Tooling | ruff, mypy (strict), pytest + pytest-asyncio, langgraph-cli, locust |

Redis is provisioned for the planned job queue (arq). v0.1 code does not use it yet.
Dependencies that the design plans but v0.1 does not import yet are in the `[later]` extra.

## Repository layout

```
src/nlsql/
  agent/        LangGraph graph, state, nodes/, prompts/*.md, prompting + grounding helpers
  api/          FastAPI app, deps (CurrentUser, permissions), routes/{auth,sources,ask,semantic_layer}
  admin/        Admin server (glossary CSVs, ES values, permissions)
  core/         config, db pools, llm factory, accounts, permissions, query_store, background tasks
  knowledge/    semantic_layer.py (glossary writes: Postgres first, then Qdrant), demo glossary
  retrieval/    embeddings, glossary_search (Qdrant), value_search (Elasticsearch)
  sources/      CSV upload, Postgres connections, Fernet crypto, source registry
  sql/          validator.py (sqlglot), executor.py (read-only execution)
  worker/       reindex.py (rebuild Qdrant from Postgres), indexing helpers
  suggestions/  follow-up question suggestions (planned)
ui/             Streamlit app (app.py) and API client
evals/          datasets/*.jsonl and evaluators/
tests/          unit/ and integration/
docs/           system design, roadmap, auth/UI guide, release review, samples
```

## Deployment

### Components

| Component | Entry point | Exposure |
|---|---|---|
| Web UI | `streamlit run ui/app.py` | Public, the only service users reach directly |
| API | `uvicorn nlsql.api.main:app` | Reached by the UI. Stateless, so it scales horizontally |
| Admin server | `uvicorn nlsql.admin.main:app` | Private network only. Every call needs `X-Admin-Key` |
| App database | Postgres 16 | Private |
| Value index | Elasticsearch 8 | Private |
| Vector index | Qdrant | Private |
| Queue (planned) | Redis | Private. Not used by v0.1 |

External services: [OpenRouter](https://openrouter.ai) for LLM calls, and LangSmith for traces
and evals.

### Requirements

- Python 3.11+ for the API, admin server and UI (`pip install .`)
- Managed or self-hosted Postgres 16, Elasticsearch 8 and Qdrant
- Two Postgres roles for the app database: a read-only role for queries
  (`NLSQL_DATABASE_URL`) and a writer role for the query store (`NLSQL_RESULTS_DATABASE_URL`)
- Secrets supplied through the platform's secret store: `NLSQL_OPENROUTER_API_KEY`,
  `NLSQL_FERNET_KEY`, `NLSQL_ADMIN_API_KEY`, `LANGSMITH_API_KEY`, and the database credentials

Generate the Fernet key once and keep it stable. Changing it makes every stored connection
unreadable.

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### First use

Users open the app, sign up (this creates their organisation), and either try the shared demo
dataset on **Get started** or add a CSV or Postgres source on **Workspace**. Organisation
glossaries and category values can be preloaded through the admin server.

### Local development

`docker-compose.yml` starts the backing services for development, and `langgraph dev` opens
LangGraph Studio for graph debugging. The commands are in [CLAUDE.md](CLAUDE.md).

### Maintenance

```bash
python -m nlsql.worker.reindex glossary [--org ORG] [--all]   # rebuild Qdrant glossary from Postgres
python -m nlsql.worker.reindex import-glossary                # one-time backfill from Qdrant to Postgres
```

Elasticsearch value indexes are rebuilt through the admin server's `/admin/values` endpoints.

## Configuration

All settings are environment variables with the `NLSQL_` prefix, read by
[src/nlsql/core/config.py](src/nlsql/core/config.py). [.env.example](.env.example) documents every
one. The main ones:

| Variable | Purpose |
|---|---|
| `NLSQL_OPENROUTER_API_KEY` | Key for all LLM calls |
| `NLSQL_FAST_MODEL` / `NLSQL_STRONG_MODEL` | OpenRouter model slugs. Fast for routing and extraction, strong for SQL generation and repair |
| `NLSQL_DATABASE_URL` | App Postgres, read-only role used for queries |
| `NLSQL_RESULTS_DATABASE_URL` | Writer role for `query_log` and result tables. Falls back to `NLSQL_DATABASE_URL` with a warning |
| `NLSQL_DATA_SCHEMA` / `NLSQL_DATA_TABLES` | Shared demo data the agent may query (v0.1) |
| `NLSQL_SHARED_DATA_ENABLED` | Lets questions without a source use the shared demo data |
| `NLSQL_ES_URL` / `NLSQL_QDRANT_URL` | Index services |
| `NLSQL_FERNET_KEY` | Encrypts stored user database URLs. If unset, Postgres connections are turned off |
| `NLSQL_SESSION_TTL_HOURS` | Login session lifetime (default 12) |
| `NLSQL_UPLOAD_MAX_MB` | CSV upload size limit (default 20) |
| `NLSQL_ADMIN_API_KEY` | Required `X-Admin-Key` for the admin server |
| `NLSQL_API_URL` | Where the Streamlit UI finds the API |
| `LANGSMITH_TRACING` / `LANGSMITH_API_KEY` / `LANGSMITH_PROJECT` | LangSmith tracing |

SQL limits are set in `core/config.py`: `sql_row_cap` (1000), `sql_timeout_seconds` (15),
`sql_max_cost` (EXPLAIN cost ceiling, 1e7) and `sql_max_debug_attempts` (3).

## API

All data endpoints need `Authorization: Bearer <token>` from `/auth/login`. Interactive OpenAPI
docs are served at `/docs` on the API.

| Method and path | Purpose |
|---|---|
| `POST /auth/signup` · `POST /auth/login` · `POST /auth/logout` · `GET /auth/me` | Accounts and sessions |
| `POST /ask` | Ask a question. Returns a summary and a `question_id` |
| `GET /questions/{id}` | Full answer: SQL, rows, `interpretation`, `rows_status` |
| `GET /sources` · `DELETE /sources/{id}` | List or remove data sources |
| `POST /sources/csv` · `POST /sources/{id}/csv` | Upload CSVs as a new source, or add them to an existing one |
| `POST /sources/postgres/discover` · `POST /sources/postgres` | Inspect, then register, a Postgres connection |
| `GET`/`PUT /sources/{id}/tables` | Choose which tables the agent may query |
| `GET /sources/preview` · `GET /sources/knowledge` | Preview data, and see what the agent knows about it |
| `GET`/`POST /semantic-layer` | List or add glossary definitions (`semantic_layer:view` / `:edit`) |
| `POST /semantic-layer/{id}/approve` · `/reject` | Confirm or reject a definition |

## SQL safety

The safety layers overlap on purpose. Never run model output directly.

1. **Validation** ([src/nlsql/sql/validator.py](src/nlsql/sql/validator.py)): parses the SQL into a
   sqlglot AST. It allows a single read statement and rejects any write, DDL, transaction, `SET`,
   `COPY`, `GRANT` or similar node. It blocks dangerous or leaky functions (`pg_*`, `dblink`,
   `lo_*`, `*xml*`, `set_config`, `current_user`, `version`, ...) and applies a `LIMIT`.
2. **Execution** ([src/nlsql/sql/executor.py](src/nlsql/sql/executor.py)): uses a
   `SET TRANSACTION READ ONLY` transaction with a `statement_timeout`. An EXPLAIN cost guard runs
   first, the transaction is always rolled back, and rows are fetched up to the row cap. Error
   messages are reduced to the primary message and SQLSTATE, so no row data or host details leak.
3. **Least privilege**: user databases are connected with a read-only role. Uploaded CSV tables
   are read through a per-organisation reader role.

Result rows and connection strings are never logged.

## Business definitions (semantic layer)

Every business term in an answer ("best customers", "super routes") comes from a source shown in
`interpretation.definitions`. The agent tries these in order:

1. an **approved** glossary entry above the similarity threshold, then
2. a **proposed** entry saved from an earlier question, then
3. a new **draft** from `define_terms`, grounded in real schema columns. If it cites a column that
   doesn't exist, the draft is dropped.

After a successful answer, new drafts are saved as `proposed`, so the same term gives the same
answer next time. Users edit definitions on the **Semantic layer** page, or by uploading a CSV
with the same name and section, and confirm them by approving. A draft never overwrites an
existing entry. If the schema can't support a term, the answer asks the user to define it instead
of guessing.

The glossary is stored in the `semantic_terms` table. Every write goes through
`knowledge/semantic_layer.py`, which writes to Postgres first and then to Qdrant. A sample upload
file is in [docs/samples/glossary_sample.csv](docs/samples/glossary_sample.csv).

## Auth and tenant isolation

- Passwords are hashed with scrypt. Session tokens are stored only as SHA-256 hashes, with an expiry.
- `organisation_id` and `user_id` always come from the session, never from the request body.
  Agent state carries only a `source_id`, and nodes resolve the connection through
  `sources.registry.target_for`.
- Every Qdrant query filters on `organisation_id`. Elasticsearch uses one index per organisation.
  Uploaded CSVs go into a `ws_<id>` schema per organisation.
- Permissions (`core/permissions.py`) gate endpoints only. They never filter what answers use or show.

Details: [docs/ui-and-auth.md](docs/ui-and-auth.md).

## Evals and testing

- **Evals** are the main quality gate. Datasets live in `evals/datasets/` (`guard`, `entities`,
  `values`, `definitions`) and run in LangSmith at deployment time, against the exact models and
  prompts being deployed. The runbook is in
  [docs/v0.1-release-review.md §5.4](docs/v0.1-release-review.md). The `evals/run.py` harness is
  still being built.
- **Unit tests**: `pytest tests/unit`. Integration tests are marked `integration` and need the
  backing services (Postgres, Elasticsearch, Qdrant). The project adds no new test suites before v1.
- **Lint and types**: `ruff check .` and `mypy src`.

A new node or prompt change should ship with new cases in `evals/datasets/`.

## Development conventions

The full list is in [CLAUDE.md](CLAUDE.md). The key ones:

- **Read-only, always.** Every generated statement goes through `nlsql.sql.validator`. Never add
  write or DDL paths to user databases.
- **Every LLM call** goes through `core/llm.py` (`fast_llm` / `strong_llm`) and uses structured
  output. Model IDs come only from `core/config.py`.
- **Prompts** live in `agent/prompts/*.md` and load through `prompting.load_prompt`. Untrusted
  text goes into a prompt only through `prompting.block` / `prompting.line`. Nodes never import
  each other. Shared prompt facts live in `agent/grounding.py`.
- **Latency**: nothing slow sits on the response path. A node that calls `spawn` must be `async`.
- **Unresolved values** may be matched loosely (`ILIKE`), but must be listed in `assumptions`.
- **Secrets**: database credentials are Fernet-encrypted at rest. Never log connection strings or
  result rows.
- Build in roadmap phase order, and tick off exit criteria in `docs/development-plan.md`.

## Further reading

| Document | Contents |
|---|---|
| [docs/system-design.md](docs/system-design.md) | Full architecture, data onboarding, retrieval, agent and data model |
| [docs/development-plan.md](docs/development-plan.md) | Phased roadmap with exit criteria |
| [docs/ui-and-auth.md](docs/ui-and-auth.md) | Logins, data sources, running everything together |
| [docs/entity-extraction.md](docs/entity-extraction.md) | How values and terms are extracted from questions |
| [docs/v0.1-release-review.md](docs/v0.1-release-review.md) | Release review, eval metrics and runbook |
| [docs/v0.1-changes.md](docs/v0.1-changes.md) | Changes in v0.1 |
