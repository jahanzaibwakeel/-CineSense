# CineSense architecture

**Status:** Phase 3–5 foundations and a limited deterministic Phase 6 discovery MVP are implemented. Live TMDB access remains gated on explicit operator terms/source acknowledgements; semantic processing separately requires source-specific AI-use permission. The current imported catalog has no AI permissions or vectors, and the Phase 5 relevance set remains unjudged. Model-assisted query understanding, reranking, and user accounts are future work.

## Product and engineering principles

- Users describe a feeling or story in natural language and may refine that intent over multiple turns.
- Search intent keeps required conditions, preferences, exclusions, and uncertain interpretations separate. A preference is never silently promoted to a hard filter.
- Unknown facts stay `UNKNOWN`; they are not converted into `NONE`. Imported, AI-inferred, and independently verified values retain distinct provenance and evidence.
- Only retrieved evidence can support a factual explanation. Similarity or a reranker score alone cannot prove a plot event or content attribute.
- Catalog providers, model implementations, and embedding versions are replaceable behind contracts. Large models and datasets are not part of source control or initial startup.
- Source terms travel with the data. An open identifier match does not grant rights to the matched source's overview, poster, or plot.

## System boundaries

```mermaid
flowchart LR
  Person[Viewer] --> Web[Next.js App Router<br/>JavaScript and JSX]
  Web -->|REST discovery contract| API[Spring Boot application API<br/>Java]
  API -->|JPA, Flyway and JDBC| DB[(PostgreSQL 17<br/>pgvector + full-text search)]
  API -->|query and retrieval contracts| AI[FastAPI AI service<br/>Python retrieval contract]
  AI -->|query embeddings on demand| HF[Versioned local model<br/>lazy load]
  Sources[Authorized catalog sources] --> Adapters[Python provider adapters<br/>TMDB implemented]
  Adapters -->|in-memory responses and hashes| Pipeline[Data validation and normalization<br/>implemented]
  Pipeline --> DB
  Pipeline -->|dataset and evaluation versions| DVC[DVC, planned]
  Pipeline -->|orchestrated jobs| Prefect[Prefect, planned]
  AI -->|experiments and approved model versions| MLflow[MLflow, planned]
  API -. current .-> APIHealth[Health and DB readiness<br/>ephemeral discovery sessions]
  AI -. current .-> AIHealth[Health, DB readiness and internal retrieval]
  DB -. current Compose service .-> PG[PostgreSQL 17 + pgvector 0.8.7]
```

### Current implementation

- `apps/web`: Next.js 16 App Router and React in JSX; a cinematic discovery interface with editable intent, clarification, refinement, results, and honest empty/error states. It calls Spring through a same-origin rewrite. Its scripts select the supported Webpack compiler because Turbopack's PostCSS child process exited during a Windows build in this environment.
- `services/api`: Spring Boot 4.2 / Java 21 with `/health`, Actuator database readiness, PostgreSQL JDBC/JPA, Flyway schema migrations, and anonymous bounded discovery/session endpoints. Sessions are in-memory; user authentication and durable accounts are not implemented.
- `services/ai`: FastAPI health/readiness, deterministic English query-understanding contracts, and internal retrieval endpoints; model inference is lazy and space-specific.
- `data-platform`: bounded ingestion, permission-aware enrichment, deterministic semantic documents, versioned embedding indexing, exact vector retrieval, PostgreSQL lexical retrieval, RRF and human-label evaluation.
- Retrieval rechecks permission/provenance snapshots. pgvector uses exact scans until real catalog benchmarks justify ANN.
- `docker-compose.yml`: local PostgreSQL 17 with pgvector 0.8.7. Migrations run on API startup. Monitoring, orchestration, and model services are later phases.
- `.github/workflows/ci.yml`: frontend build, API Maven verification, and AI health test checks.

See [Phase 5 retrieval](docs/phase-5-retrieval.md) for model, indexing, query contract, rights gates, evaluation and Windows commands.

## Component responsibilities

| Component | Owns | Must not own |
|---|---|---|
| Next.js web | Accessible discovery UI, intent refinement, and movie presentation | Provider credentials, source ingestion, model inference, backend authorization |
| Spring Boot API | Current application-facing discovery routes, bounded ephemeral sessions, orchestration, and REST contracts; future identity/user state | Embedding model internals or ingestion jobs |
| FastAPI AI | Current deterministic intent contracts and retrieval; embedding adapters and enrichment | Authentication or durable user profile state |
| Data platform | Provider adapters, raw snapshots where permitted, normalization, provenance, validation/quarantine, semantic documents | User-specific application state |
| PostgreSQL | Canonical catalog, evidence/provenance, app data, search state, full-text index and version-isolated vectors | Model downloads or large source archives |
| MLOps | Reproducible experiments, data/model version references, quality gates, model promotion and rollback | Silent model promotion based on successful inference alone |

## Data ingestion and evidence lifecycle

```mermaid
flowchart LR
  Src[Source API or licensed file] --> Capture[Checkpointed provider adapter]
  Capture --> Raw[Raw snapshot with source ID, retrieval time and terms]
  Raw --> Normalize[Normalize and deduplicate]
  Normalize --> Validate{Schema and rights checks}
  Validate -->|invalid| Quarantine[Quarantine with reasons]
  Validate -->|valid| Canonical[Canonical records + field-level provenance]
  Canonical --> Enrich[Optional AI enrichment<br/>explicitly inferred]
  Enrich --> Review[Evidence and human-review state]
  Canonical --> Documents[Versioned semantic document]
  Review --> Documents
  Documents --> Hash[Content hash and template version]
  Hash --> Embed[Versioned embedding job]
  Embed --> Index[(Candidate vector index)]
  Index --> Eval[Retrieval and regression evaluation]
  Eval -->|pass| Promote[Explicitly promote active index]
  Eval -->|fail| Retain[Keep prior active index]
```

Raw and processed assets are kept outside Git. DVC use and artifact storage will be selected only after source terms allow the proposed storage, access, and retention. Each field and each inferred enrichment needs a source/status, evidence or rationale, confidence where applicable, model/prompt version, and timestamps. Inferred attributes remain visibly inferred; human correction does not erase the original model output.

## Query, retrieval and grounded response

```mermaid
sequenceDiagram
  actor Viewer
  participant UI as Next.js
  participant API as Spring Boot
  participant AI as FastAPI
  participant Store as PostgreSQL / pgvector
  Viewer->>UI: Describe or refine a movie request
  UI->>API: Search turn + session context
  API->>AI: Context and current request
  AI->>AI: Parse required, preferred, excluded, uncertain intent
  AI->>Store: Hybrid candidates: vector + full text + exact metadata
  Store-->>AI: Candidate IDs and source evidence
  AI->>AI: Apply hard constraints; rerank eligible candidates
  AI->>AI: Draft explanations only from retrieved evidence
  AI-->>API: Results, evidence references, uncertainty and updated intent
  API->>Store: Persist session and interpretation (planned)
  API-->>UI: Validated response
  UI-->>Viewer: Ranked matches and honest unknowns
```

The retrieval plan is pgvector cosine similarity plus PostgreSQL full-text and exact metadata matching. Reciprocal Rank Fusion is the first fusion candidate; it must be evaluated against a labeled query set before being treated as an accepted default. Apply exclusions and required constraints using structured evidence, then rerank the eligible set. If a requirement cannot be verified, label the match partial/uncertain or omit it; do not claim the requirement is met. A rephrased user turn updates the stored interpretation instead of discarding the session.

## Embedding lifecycle and rollback

```mermaid
flowchart LR
  Doc[Versioned semantic document] --> Hash[Content hash]
  Config[Model ID + immutable revision + dimension + instruction] --> Key[Embedding identity]
  Hash --> Key
  Key --> Cache[Cache / idempotency check]
  Cache -->|unchanged| Skip[Skip recomputation]
  Cache -->|new or changed| Lazy[Lazy model load]
  Lazy --> Batch[Batch embed with checkpoint and retry]
  Batch --> Validate[Dimension, finite values, model ID checks]
  Validate --> Candidate[Write isolated candidate index]
  Candidate --> Compare[Quality, latency, resource evaluation]
  Compare -->|approved| Active[Promote active version]
  Compare -->|rejected| Prior[Keep current version]
```

Candidate models, not yet selected: `Qwen/Qwen3-Embedding-0.6B` (reported 1024 dimensions), `Qwen/Qwen3-4B-Instruct-2507`, and `Qwen/Qwen3-Reranker-0.6B`; benchmark alternatives include `BAAI/bge-m3` and `Qwen/Qwen3-Embedding-4B`. Exact immutable model revisions and embedding instructions must be chosen and recorded before downloading or indexing. Model startup is lazy, credentials come from environment/secret stores, and CPU support is required for small checks. No candidate is downloaded or presented as active during Phase 1.

## CI/CD and continuous-learning boundaries

```mermaid
flowchart LR
  Change[Code change] --> Static[Lint, unit tests, schema checks]
  Static --> Build[Build web, API and AI]
  Build --> Integration[Integration and contract checks]
  Integration --> Artifact[Versioned software artifact]
  Artifact --> Deploy[Deployment after environment gate]
```

```mermaid
flowchart LR
  Data[Permitted versioned dataset] --> Train[Enrichment or embedding workflow]
  Prompt[Versioned prompt/template] --> Train
  Model[Candidate model revision] --> Train
  Train --> Eval[Offline retrieval, safety, quality and latency evaluation]
  Eval --> Gate{All quality gates pass?}
  Gate -->|no| Reject[Keep active version; record failure]
  Gate -->|yes| Review[Explicit review and promotion]
  Review --> Registry[Register candidate and rollback reference]
  Registry --> Monitor[Monitor latency, quality and data drift]
  Monitor --> Feedback[User feedback as evaluation signal]
  Feedback --> Eval
```

Feedback can inform evaluation or a reviewed annotation queue; it never silently retrains or changes the active model. The GitHub workflow is build/test CI in this foundation, not a production deployment pipeline.

## Phase 1 decisions and open questions

1. Keep the monorepo and the requested three runtime languages. Avoid adding a service for each infrastructure tool.
2. Treat TMDB as the primary candidate catalog API, subject to developer approval, current API terms, request limits, attribution, and a future commercial license if needed.
3. Use MovieLens only as a research/evaluation source after selecting a release and accepting that release's terms; never treat ratings or tags as verified plot facts.
4. Use Wikidata for sourced structured facts and identifier reconciliation, not as a complete catalog or a plot source.
5. Treat CMU plot summaries as optional research/enrichment input because CC BY-SA and the underlying source/metadata chain need explicit review before derived artifacts are published.
6. Do not choose corpus size, retain source text, build embeddings, or publish assets until provider coverage, rights, and permitted storage/derived use have been verified.
7. Phase 2 selected PostgreSQL 17 + pgvector 0.8.7 and Flyway. The schema captures source records, field-level provenance, normalized identity, narrative taxonomy, content assertions, and model-versioned semantic documents/embeddings. No movie dataset or model was added.

## Current workspace map

See the actual paths in [README](README.md), [Phase 1 source research](DATA_SOURCES.md), [data dictionary](DATA_DICTIONARY.md), and [progress record](docs/PROGRESS.md). Model cards, pipeline runbooks, MLOps, deployment, and production operations are deferred until their designs are backed by implementation.
