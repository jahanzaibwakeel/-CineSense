# CineSense data platform

The Python package in `data-platform/` ingests bounded TMDB discovery/search results and provides a separate review-first annotation pipeline. It normalizes provider payloads into Pydantic contracts and stores assertions in the existing PostgreSQL schema through the same Flyway migrations as the Spring API. It never stores complete response bodies or raw debug snapshots.

## Windows 11 / PowerShell setup

From the repository root:

```powershell
py -3.14 -m venv data-platform/.venv
data-platform/.venv/Scripts/Activate.ps1
python -m pip install -r data-platform/requirements-test.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

The package reads process environment variables; PowerShell does not automatically export `.env` into a process. To load the TMDB and datasource settings without echoing them:

```powershell
Get-Content .env | Where-Object { $_ -match '^(TMDB_API_READ_ACCESS_TOKEN|TMDB_API_KEY|TMDB_USAGE_SCOPE|TMDB_TERMS_ACKNOWLEDGED|TMDB_ATTRIBUTION_ACKNOWLEDGED|TMDB_LOGO_ACKNOWLEDGED|TMDB_POLICY_REVIEWED_ON|TMDB_SOURCE_POLICY|TMDB_PERSISTENCE_ACKNOWLEDGED|TMDB_TIMEOUT_SECONDS|TMDB_MAX_RETRIES|TMDB_MIN_REQUEST_INTERVAL_SECONDS|CINESENSE_DATABASE_URL|SPRING_DATASOURCE_URL|SPRING_DATASOURCE_USERNAME|SPRING_DATASOURCE_PASSWORD)=' } | ForEach-Object { $name, $value = $_ -split '=', 2; Set-Item -Path "Env:$name" -Value $value }
```

Or set values in the current process explicitly (fill only after reviewing current terms and product attribution):

```powershell
$env:TMDB_API_READ_ACCESS_TOKEN = '<TMDB read access token>'
$env:TMDB_USAGE_SCOPE = 'non-commercial'
$env:TMDB_TERMS_ACKNOWLEDGED = 'true'
$env:TMDB_ATTRIBUTION_ACKNOWLEDGED = 'true'
$env:TMDB_LOGO_ACKNOWLEDGED = 'true'
$env:TMDB_POLICY_REVIEWED_ON = (Get-Date -Format 'yyyy-MM-dd')
```

The app currently displays the required TMDB statement in the home footer. TMDB's FAQ also requires its approved logo in an About/Credits location for non-commercial use. Add the official supplied logo and complete that review before setting `TMDB_LOGO_ACKNOWLEDGED=true`; all provider requests remain blocked without it. The exact statement is: **This product uses the TMDB API but is not endorsed or certified by TMDB.** Review [TMDB terms](https://www.themoviedb.org/documentation/api/terms-of-use), [API FAQ and attribution](https://developer.themoviedb.org/docs/faq), [authentication](https://developer.themoviedb.org/docs/authentication-application), and applicable caching, storage, redistribution and commercial-use terms yourself. The policy gate intentionally defaults to unknown/false; successful API access is not permission to persist. This project does not assert a retention period or license that has not been confirmed.

## Commands

The defaults never write to PostgreSQL. If database settings are available, dry-run opens a read-only connection to report likely insert/update/skip actions and scored duplicate candidates; without them, database match assessment is explicitly unavailable. Provider access requires a credential and explicit terms/scope/attribution acknowledgements.

```powershell
python -m data_platform.cli tmdb discover --limit 20 --dry-run
python -m data_platform.cli tmdb search --query 'Arrival' --limit 20 --dry-run
python -m data_platform.cli tmdb genres --dry-run
```

Persistence additionally requires an explicit `--execute`, configured database, `TMDB_SOURCE_POLICY=PERMITTED`, and `TMDB_PERSISTENCE_ACKNOWLEDGED=true` after checking permitted uses. Set `CINESENSE_DATABASE_URL` or use `SPRING_DATASOURCE_URL`, `SPRING_DATASOURCE_USERNAME`, and `SPRING_DATASOURCE_PASSWORD`. Then:

```powershell
$env:TMDB_SOURCE_POLICY = 'PERMITTED'
$env:TMDB_PERSISTENCE_ACKNOWLEDGED = 'true'
python -m data_platform.cli tmdb discover --limit 20 --execute
```

The limit is constrained to 1–250. Checkpoints are keyed by operation, query and language; a later run resumes from the last transactionally committed page. An API page is read before its movie claims and checkpoint are committed together. Failed detail/normalization records are quarantined with a sanitized summary. No full-catalog import runs automatically. `retry-failures --execute` retries bounded open/retryable movie IDs, updates attempts and resolves failures after persistence. Its dry-run states that no database query was made.

## Provider and ingestion architecture

```mermaid
flowchart LR
  CLI[Bounded CLI] --> Gate[Terms and scope gate]
  Gate --> Adapter[TMDB provider adapter]
  Adapter --> API[TMDB API]
  Adapter --> Normalize[Pydantic normalization]
  Normalize --> Policy[Persistence policy gate]
  Policy --> Repo[Transactional repository]
  Repo --> DB[(PostgreSQL / Flyway catalog)]
  Repo --> Evidence[Evidence and provenance]
  Repo --> Runs[Runs, checkpoints, failures, quality metrics]
```

```mermaid
sequenceDiagram
  participant C as CLI
  participant P as Provider adapter
  participant N as Normalizer
  participant R as PostgreSQL repository
  C->>P: bounded discover/search page
  P-->>C: provider candidates
  loop Each candidate
    C->>P: details + credits + external IDs
    P-->>C: in-memory provider responses
    C->>N: validate and canonicalize
  end
  C->>R: begin page transaction
  R->>R: upsert provider identity, assertions and provenance
  R->>R: checkpoint page and run counters
  R-->>C: commit page atomically
```

```mermaid
flowchart TD
  Start[Read saved page cursor] --> Fetch[Fetch bounded provider page]
  Fetch --> Process[Normalize and validate each record]
  Process --> Tx[Persist valid claims, quarantine failures, advance cursor in one transaction]
  Tx -->|Commit| Next[Continue at next page]
  Tx -->|Rollback / process interruption| Retry[Cursor remains unchanged; refetch that page]
  Retry --> Process
  Next -->|Run completes| Done[Close run with status and summary]
```

## Phase 4 enrichment

Phase 4 reads only eligible persisted overview assertions from a source with a separate, reviewed `AI_ENRICHMENT=PERMITTED` database permission. Existing TMDB terms, attribution and persistence gates remain required for TMDB operations; none of them grants AI rights. Inference is lazy and optional. Startup, tests and dry-runs do not load Transformers or download models. Model outputs require strict schema validation and exact source-quote evidence, remain pending until human review, and are never written into provider fields. See [Phase 4 AI enrichment](../docs/phase-4-ai-enrichment.md) for setup, commands, rights gating and evaluation input requirements.

```powershell
python -m data_platform.cli enrich inspect --movie-id <movie-uuid>
python -m data_platform.cli enrich run --limit 20 --dry-run
```

Install local inference dependencies only when ready to execute an approved model run: `python -m pip install -e "data-platform[hf]"`. See the Phase 4 guide before using `--execute`.

## Phase 5 embeddings and retrieval

Indexing reuses Phase 4 source-use permissions and only includes permitted, current source records plus approved annotations. Run `python -m data_platform.cli embeddings spaces create`, explicitly activate the returned planned space, then use `embeddings index --dry-run` before the separately acknowledged `--execute`. The AI service exposes `POST /internal/retrieval/search`; use an explicit active space ID. Exact operating instructions, JSON contract, evaluation input format, recovery, resource notes, and diagrams are in [Phase 5 retrieval](../docs/phase-5-retrieval.md).

Embedding inference packages are optional and are not installed by ordinary tests. No model weights or evaluation labels are included. No ANN index is created until measured catalog-scale recall and latency support one.

## CMU catalog expansion (bounded)

The official archive is `https://www.cs.cmu.edu/~ark/personas/data/MovieSummaries.tar.gz`. On Windows PowerShell, download it into the ignored local cache; the importer extracts only the required corpus files into that cache. CMU ingestion defaults to a read-only database-aware dry run. `--execute --resume` is required to persist a selected set. The expansion performed in November 2026 selected 500 records by deterministic round-robin across decade and first genre, withheld five possible title/year duplicates for review, and inserted 445 new canonical movies alongside the original 50. The local ignored manifest `data-platform/.cache/cmu_movie_summary_corpus/phase8a-selection-manifest.json` records the source hashes and selected IDs.

```powershell
Set-Location data-platform
New-Item -ItemType Directory -Force .cache/cmu_movie_summary_corpus/raw | Out-Null
Invoke-WebRequest -Uri 'https://www.cs.cmu.edu/~ark/personas/data/MovieSummaries.tar.gz' -OutFile '.cache/cmu_movie_summary_corpus/raw/MovieSummaries.tar.gz'
python -m data_platform.cli cmu ingest --archive .cache/cmu_movie_summary_corpus/raw/MovieSummaries.tar.gz --data-dir .cache/cmu_movie_summary_corpus/extracted --limit 500 --wikidata
# Review the dry-run output before separately authorizing persistent writes.
python -m data_platform.cli cmu ingest --archive .cache/cmu_movie_summary_corpus/raw/MovieSummaries.tar.gz --data-dir .cache/cmu_movie_summary_corpus/extracted --limit 500 --wikidata --execute --resume
python -m data_platform.cli embeddings index --space-id <active-space-uuid> --limit 250 --offset 0 --dry-run
python -m data_platform.cli embeddings index --space-id <active-space-uuid> --limit 250 --offset 0 --execute
python -m data_platform.cli embeddings index --space-id <active-space-uuid> --limit 250 --offset 250 --dry-run
python -m data_platform.cli embeddings index --space-id <active-space-uuid> --limit 250 --offset 250 --execute
```

The indexer accepts pages up to 250 eligible documents; `--offset` advances through the deterministic eligible order. Re-running a page is idempotent. Exact Freebase-ID reconciliation produced 485 Wikidata QID links, zero ambiguous matches, and ten unmatched records. The existing Wikidata workflow persists exact entity identifiers and statement/reference provenance; it does not yet import other Wikidata claims as movie facts. CMU attribution is retained. An internal source-policy decision is not a legal conclusion about rights or licensing.

## Assertion review and scoped AI-use decisions

After the additive V17 migration has been applied through the approved Flyway process, imported assertions can be reviewed individually. These commands write review decisions or permission decisions only when the explicit command is run; listing, inspection, history, and summary are read-only. A review decision never grants AI-use permission. Permission decisions are separate, scoped by source, source record, movie, or assertion type, and require an explicit policy, reviewer, and rationale.

```powershell
python -m data_platform.cli assertions pending --source CMU --limit 25
python -m data_platform.cli assertions inspect --assertion-id <assertion-uuid>
python -m data_platform.cli assertions review --assertion-id <assertion-uuid> --decision ACCEPT --reviewer '<reviewer>' --rationale '<reason>'
python -m data_platform.cli assertions history --assertion-id <assertion-uuid>
python -m data_platform.cli assertions summary
python -m data_platform.cli permissions history --source CMU
```

Review one assertion at a time. `ACCEPT` changes its provenance state to `ACCEPTED`; `REJECT` changes it to `REJECTED`; `NEEDS_REVIEW` returns it to `UNREVIEWED`. Concurrent decisions serialize on the provenance row, identical repeated requests are idempotent, and every accepted command is retained in append-only audit history. Enrichment requires an accepted current overview, evidence/provenance, a current source payload, and independent effective `AI_ENRICHMENT` permission. Embedding separately requires `AI_EMBEDDING`; accepted dataset genres remain excluded from semantic documents. Permission revocation immediately makes dependent snapshots ineligible to retrieval, while physical document/vector cleanup is performed only by the explicit indexing cleanup path. No review decisions or AI permission grants are made by migration or by these read-only commands.

V17 deliberately invalidates semantic documents created before scoped assertion and permission snapshots existed: it preserves evidence/provenance, clears derived document text, marks the documents stale/unknown, and deletes their vectors so they must be rebuilt under the new checks. V17 is additive and must be applied before using these workflows. Do not apply it to an operational database without the project’s normal backup and migration approval process.

## Provenance and data quality

Movie/provider stable IDs anchor source-record identity. Each field/claim creates an evidence row with a field locator and payload SHA-256, then a `PROVIDER` provenance row. Canonical title, date/runtime/language/status/adult/budget/revenue, overview/tagline, genre, country, company, external identifier, person-name and credit claims point to this provenance. The raw response is handled in memory; plot text is stored only in the dedicated canonical text assertion and only after policy acknowledgement. Person IDs are reused across movie credits. TMDB genre IDs map to the existing `genre` category as `tmdb-<id>`.

Repeated identical revisions reuse evidence and provenance and are protected by database uniqueness constraints. Changed text/facts keep superseded assertions with validity timestamps; current credits, countries, and genre mappings are expired on changed provider snapshots. Semantic document rows are marked stale when canonical input changes; embeddings are not generated. Similar title/year records receive a scored `REVIEW_REQUIRED` candidate and are never merged automatically.

Run summaries are stored in `ingestion_runs`; committed pages update `ingestion_checkpoints`; invalid and failed movie records are stored in `ingestion_failures`. Rejected/failure detail is constrained and never includes a provider response body. Per-run quality metrics include discovered, accepted, rejected, failed, invalid dates, missing fields, duplicate identities, missing credits and source-mapping failure counts.

## Migrations and tests

- V9 adds canonical movie text assertions, run/checkpoint/failure/quality tables, and semantic-document stale markers.
- V10 adds provider entity identity support, idempotency indexes, temporal relationship assertions, genre source links, external IDs, and production-company tables.
- V11 records reviewable fuzzy title/year identity candidates; matching never merges canonical movies automatically.
- V12 adds validity ranges to movie/company membership so later provider corrections can expire stale relationships.
- V13 adds purpose-specific AI source permissions, approved taxonomy aliases, enrichment generations/candidates/evidence and human review events.
- V14 adds embedding runtime configuration hashes and document input fingerprints, source/permission snapshots, indexing checkpoints and failures, and short-prefix B-tree indexes.
- V15 separates AI embedding permission from AI enrichment permission and records enrichment permission snapshots.
- V16 adds temporal validity and current-row uniqueness for movie titles, person names, and content attributes, plus source-policy timestamps on semantic document traces.
- Existing V1–V8 are unchanged.

Run mocked tests and PostgreSQL Testcontainers integration tests:

```powershell
python -m pytest data-platform/tests -v
```

The Python integration tests use the existing `pgvector/pgvector:0.8.7-pg17-bookworm` test image and apply the Flyway SQL files in order. They need Docker. Live TMDB ingestion is not part of automated tests.
