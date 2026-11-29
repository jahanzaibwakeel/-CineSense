# API documentation

The Spring application API exposes health checks and the anonymous, bounded Phase 6 discovery-session API described below. The current API has no account authentication or durable user profile. The AI service exposes internal interpretation, validation, refinement, and retrieval routes; the browser never calls it directly.

## AI internal retrieval (Phase 5)

`POST /internal/retrieval/search` accepts a 2–500 character query, an explicit active `embedding_space_id`, `limit` 1–50, mode (`semantic`, `lexical`, or `hybrid`), and optional genre/year/language filters. It returns movie IDs, titles, years, separate channel ranks, hybrid rank, observed matched fields/signals, embedding-space ID, configuration version, and latency. Ranks are not probabilities.

Query understanding routes: `POST /internal/query/interpret`, `/validate`, `/refine`, and `/resolve`. Public discovery orchestration: `POST /internal/discovery/search`. The deterministic parser is intentionally bounded. Unsupported hard requirements fail closed; any explicit exclusion currently returns an empty `EXCLUSION_STATUS_UNVERIFIABLE` response because the catalog cannot establish negative facts. The service uses lexical retrieval without loading a model when there are no eligible vectors. Model loading remains lazy.

`GET /ready` checks database connectivity without initializing a model. `/health` is liveness only. The first semantic/hybrid request may initialize local weights lazily. See [Phase 5 retrieval](docs/phase-5-retrieval.md) for the request schema and PowerShell example.

## Spring Boot application API

Base URL: `http://localhost:8080`

| Method | Path | Current response |
|---|---|---|
| `GET` | `/health` | `{"status":"ok","service":"api"}` |
| `GET` | `/actuator/health` | Spring Boot readiness, including database status (`UP`/`DOWN` without connection details) |
| `POST` | `/api/v1/discovery/sessions` | Create an ephemeral session and parse query intent |
| `POST` | `/api/v1/discovery/sessions/{sessionId}/refine` | Refine the current session intent |
| `POST` | `/api/v1/discovery/sessions/{sessionId}/clarifications` | Resolve the pending focused clarification |
| `PUT` | `/api/v1/discovery/sessions/{sessionId}/intent` | Validate and update editable intent |
| `POST` | `/api/v1/discovery/sessions/{sessionId}/search` | Run bounded discovery (limit 1–20) |

`/health` is a lightweight liveness response. Use `/actuator/health` to check PostgreSQL readiness; the application starts after Flyway has applied pending migrations.

## FastAPI AI service

Base URL: `http://localhost:8000`

| Method | Path | Current response |
|---|---|---|
| `GET` | `/health` | `{"status":"ok","service":"ai"}` |
| `GET` | `/docs` | FastAPI-generated interactive docs for the current health route |
| `GET` | `/openapi.json` | OpenAPI document for currently implemented routes |

The session store is in-memory, capped at 2,000 entries, and expires idle sessions after 30 minutes. Restarts clear sessions. Spring forwards to FastAPI using `CINESENSE_AI_BASE_URL` (default `http://localhost:8000`). These routes do not provide user authentication and should not be treated as an authorization boundary for personal data.

## Discovery contract principles

- A query interpretation will express required, preferred, excluded, and uncertain conditions separately and include a schema/prompt/model version.
- Refinements reference a search session and preserve prior turns.
- Results include evidence references, source and verification state, and explicit unknowns. A match explanation cannot assert a condition from vector similarity alone.
- Detailed examples and the query-understanding schema are in `docs/phase-6-query-understanding.md` and generated OpenAPI at `/openapi.json`.
