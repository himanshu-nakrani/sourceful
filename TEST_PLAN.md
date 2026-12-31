# Sourceful comprehensive test plan

## 1. Scope and test objectives

This plan extends the existing suite rather than replacing it. It targets observable correctness, tenant isolation, credential safety, resource limits, and stream contracts across the Next.js + FastAPI application. Production behavior is not changed by this test work. A defect reproduced by a new test remains visible as a strict `xfail` (pytest) or `todo` (Node test runner) with a bug ID and reason in section 10.

### Architecture and entry points

| Area | Entry points and implementation |
|---|---|
| Frontend | Next.js App Router in `app/`; proxy rewrites in `next.config.ts`; HTTP/SSE client in `app/lib/api.ts`; session state in `app/lib/store.tsx`; stream consumption in `app/components/ChatArea.tsx` |
| API | FastAPI lifespan, middleware, error handlers, and router mounts in `backend/main.py`; request schemas in `backend/models.py`; routers in `backend/routers/` |
| Identity | Cookie/Bearer sessions and anonymous HMAC scopes in `backend/auth.py` and `backend/routers/deps.py`; workspace roles in `backend/services/workspace_rbac.py` and `workspace_members.py` |
| Ingestion | `POST /api/ingest`, workspace URL routes, `backend/services/jobs.py`, `extract.py`, `chunking.py`, `embeddings.py`, `url_ingest.py`, and `backend/worker.py` |
| Persistence | SQLite fallback and PostgreSQL+pgvector through `backend/database.py`, `migrations.py`, and `services/vectorstore.py` |
| Retrieval | `services/retrieval_pipeline.py`, `vectorstore.py`, `hybrid.py`, `reranker.py`, `mmr.py`, `agent.py`, `agent_tools.py`, and `artifact_retrieval.py` |
| Answering | JSON/SSE routes in `routers/chat.py`; prompts/providers in `services/llm.py`; optional verification in `grounding.py`; persistence/export in `routers/conversations.py` |
| Connectors | Library-only Notion, Confluence, Google Drive, and S3 adapters in `backend/connectors/`; no public connector CRUD router |
| Existing automation | pytest with default `not eval` selection; GitHub Actions SQLite and PostgreSQL jobs; separate marked retrieval eval workflows; frontend lint/typecheck/build; no existing code-coverage or frontend behavioral-test command |

### Priorities

- **P0:** data loss, cross-tenant access, authentication/credential compromise, invalid grounding, missing security guard, or broken primary ingest/chat/stream path.
- **P1:** important contract, boundary, retry, pagination, metadata, and provider-failure behavior.
- **P2:** lower-risk parity, optional feature lanes, scale/performance, and broader UI/E2E coverage.

### Test types

- **unit:** one function or class with storage/provider boundaries faked.
- **integration:** real router/service/database interaction with external providers mocked.
- **contract:** request/response, SSE, RBAC, or cross-backend behavior at a public boundary.
- **e2e:** upload → worker → retrieval → answer → persisted citation flow using small known-answer fixtures and fake embeddings/LLM output.

New tests carry `unit`/`integration`/`contract`/`e2e` and `p0`/`p1`/`p2` markers so counts are reproducible. Existing tests remain unmodified and are not retroactively relabeled.

## 2. Frameworks, fixtures, determinism, and dependencies

### Existing conventions reused

- `backend/tests/conftest.py`: disposable SQLite database, guarded PostgreSQL truncation, schema setup, worker heartbeat, and `TestClient` lifespan.
- `backend/tests/dbcompat.py`: SQLite JSON versus pgvector column/value helpers.
- Existing `AsyncMock`/`patch` style, patching providers where they are imported by the consumer.
- `httpx.MockTransport` and fake SDK modules for connectors/providers.
- Deterministic 1536-dimensional vectors and small text fixtures with known answers. New shared fixtures live in `backend/tests/critical_helpers.py` and `backend/tests/fixtures/rag/`; binary DOCX/XLSX/PPTX fixtures are generated in memory with the already-required libraries.

### Hermetic rules

1. No test calls real OpenAI, Gemini, OAuth, Langfuse, Cohere, Jina, AWS, Notion, Confluence, or Google Drive.
2. Mock `jobs.embed_texts`, `chat.embed_query`, `agent_tools.embed_query`, LLM generation/streaming, rerankers, and connector HTTP/SDK boundaries.
3. Verification commands set outbound HTTP/gRPC proxies to a closed loopback port; loopback remains exempt for disposable local fixtures.
4. URL tests use `httpx.MockTransport` and fake DNS answers, never public or metadata IPs.
5. PostgreSQL tests require an explicitly disposable database whose name contains `test`; the existing truncation guard remains mandatory.

### Determinism and speed

- Freeze middleware/auth/invitation clocks by monkeypatching the consuming module; advance a mutable fake clock directly.
- Use fixed vectors, IDs, content, attempt counts, and retry timestamps. Use `asyncio.Event`/barriers for concurrency, never timing-based sleeps.
- New tests contain no `sleep`, real retry backoff, polling loop, or network timeout wait. Existing sleeps in old tests are left untouched.
- Target <1 second per new test. Phase 4 records every new test exceeding 1 second with `--durations=0`; any unavoidable case is marked `slow` and justified here in the final verification record.
- Fixtures are not safe for xdist/parallel execution because the existing suite uses fixed SQLite paths and truncates shared PostgreSQL schemas. Do not add xdist.

### New dependencies and justification

| Dependency | Scope | Justification |
|---|---|---|
| `coverage>=7.6,<8` in `backend/requirements-dev.txt` | test only | The request requires before/after code coverage and the repository currently has only docstring coverage. Used as `coverage run -m pytest`; `pytest-cov` is unnecessary. |
| `tsx` in frontend `devDependencies` | test only | There is no frontend runner. Node 20's built-in `node:test` plus `tsx` supplies TypeScript execution without adding Vitest/Jest, jsdom, or a React rendering stack. |

No production dependency is added. Optional Docling, OCR, RAGAS, boto3, and cloud SDK integrations are not installed for this suite.

## 3. Module test matrix

### 3.1 Ingestion and document lifecycle

**Files:** `backend/tests/test_ingestion_critical.py`; implementation under test includes `routers/ingest.py`, `routers/documents.py`, `services/jobs.py`, `extract.py`, `chunking.py`, `embeddings.py`, `url_ingest.py`, and `vectorstore.py`.

| Behavior | Type | Priority | Risk covered |
|---|---|---|---|
| Successful TXT/MD/CSV/HTML/DOCX/XLSX/PPTX and text-bearing PDF extraction; page/section metadata | unit + integration | P1 | Supported-file regressions and false confidence from blank-only PDF tests |
| Unsupported extension, bad magic, non-UTF-8, corrupt parser input, empty/whitespace input | unit + contract | P0/P1 | Invalid bytes reaching the index or crashing the API |
| Exact upload size limit and limit+1; reduced `MAX_CHUNKS` boundary | contract + integration | P0/P1 | Memory/resource exhaustion and overlarge indexes |
| Declared MIME cannot change a text file into active HTML; `ALLOWED_FILE_TYPES` behavior | contract | P1 | Stored XSS/content sniffing and dead security configuration |
| Duplicate key by owner+checksum+provider+model; ready/queued/processing/error statuses; changed bytes/model | integration | P0/P1 | Duplicate work, incorrect version identity, cross-owner dedup |
| Concurrent first-time duplicate enqueue; partial-write recovery | integration/concurrency | P0 | Unique-key races and stranded queued documents |
| Duplicate content across workspaces never creates an unresolvable/cross-workspace source binding | integration | P0 | Cross-workspace metadata/content exposure |
| Reprocess creates a new job; changed payload replaces old chunks; historical citations remain unchanged | integration/e2e | P1 | Stale vectors and citation/version drift |
| Delete is owner-scoped and cascades jobs/chunks/conversations/messages/sources; repeated/cross-owner delete | integration/contract | P0 | Orphaned vectors and cross-owner deletion |
| Extraction/embedding/storage failure schedules retry; future retry is not claimable; due retry succeeds | integration | P0 | Permanent failure, duplicate processing, stale status |
| Terminal failure and success clear payload/provider key; attempts/backoff/error truncation | integration + unit | P0/P1 | Credential retention and incorrect job state |
| Concurrent job claim remains single-winner (existing test retained); stale processing recovery is P2 | integration | P0/P2 | Double ingestion and worker-crash recovery |
| URL scheme/host validation, HTML text extraction, empty content, PDF versus text refresh | contract + integration | P0/P1 | Invalid remote content and stale re-ingestion |
| SSRF: loopback/private/link-local/IPv6/mixed DNS answers and public→restricted redirects | unit + contract | P0 | Internal-network and cloud-metadata access |
| URL exact size limit/+1, chunked body, false content length, timeout/HTTP error | contract | P0 | Unbounded download and misleading limits |
| Empty PDF refresh cannot reuse old chunks with a new empty checksum | integration | P0 | Silent indexing of stale content |

**Existing coverage retained:** basic extraction/validation/chunking in `tests/eval/test_ingestion.py` (unmarked and therefore in the default suite), TXT API flow, retry/terminal status, concurrent claim, stored-chunk re-embedding, and URL refetch reindexing.

### 3.2 Chunking, embeddings, and retrieval

**Files:** `backend/tests/test_retrieval_critical.py`.

| Behavior | Type | Priority | Risk covered |
|---|---|---|---|
| Exact fixed-window content/overlap/sentence breaks; empty input; contiguous section indexes/page/metadata | unit | P1 | Lost/duplicated text and wrong citation locations |
| Parent/child containment, overlap, fallback, and metadata propagation | unit | P1 | Citation context and table metadata loss |
| Semantic chunking exact grouping and hard size limit | unit | P2 | Optional-strategy regressions |
| Hand-computed cosine ordering, top-k, inclusive minimum score, mismatched legacy dimensions, empty corpus | unit + integration | P0/P1 | Incorrect ranking and unbounded/empty results |
| Single versus multi-document dispatch; workspace/min-score/top-k propagation; optional lanes off by default | unit | P1 | Scope parameters dropped between pipeline stages |
| PostgreSQL FTS applies the same workspace/owner scope as dense retrieval for shared members and same-owner foreign-workspace decoys | integration, PostgreSQL required | P1 follow-up | Shared-member recall loss and possible cross-workspace FTS leakage; no bug ID or xfail until reproduced on PostgreSQL |
| Embedding provider exception, empty/short/long output, batch ordering, and query-error HTTP/SSE mapping | unit + contract | P0/P1 | Wrong vector-to-chunk association and inconsistent failures |
| Chunk/embedding count mismatch and insert failure preserve the previous good index | integration | P0 | Destruction of a valid corpus during re-ingestion |
| Owner-only and workspace-scoped `query_similar`/`query_similar_multi`; foreign owner and same-owner foreign workspace decoys | integration | P0 | Cross-owner/cross-workspace leakage |
| `document_id`, `document_ids`, and `source_ids` are narrowing allowlists, including unknown/duplicate/mixed IDs | contract + integration | P0 | Accidental broadening to every workspace document |
| Agent search drops unknown IDs and never broadens an unknown-only selection to all allowed documents | unit | P0 | Planner-driven scope escalation |
| Viewer member can retrieve shared documents; outsider/revoked member cannot trigger embedding/retrieval | contract/e2e | P0 | RBAC bypass and revoked-access retention |
| Rerun preserves workspace/document scope for a shared non-uploader | contract/e2e | P0/P1 | Shared chat failure or cross-workspace context |
| RRF/rerank/MMR preserve citation type/metadata and deterministic top-k | unit | P1 | Citation downgrade and unstable answers |
| Empty ready document returns no chunks and chat returns `NO_MATCHING_CONTEXT` without LLM generation | integration/contract | P0 | Hallucination from an empty corpus |
| Equal-score ordering, graph/FTS threshold parity, imbalanced compare Documents, invalid direct top-k | unit/integration | P2 | Optional-lane determinism and fairness |

### 3.3 Answering, citations, grounding, and streaming

**Files:** `backend/tests/test_answering_critical.py` and `app/lib/api.test.ts`.

| Behavior | Type | Priority | Risk covered |
|---|---|---|---|
| Known two-chunk RAG answer: prompt numbering, response sources, conversation GET, and export preserve chunk/document/page/excerpt mapping | e2e/contract | P0 | Incorrect or unstable citations |
| Valid positional citation markers resolve to the returned retrieved-source ordering; missing/out-of-range marker policy remains an explicit P2 contract decision | contract | P1 | Hallucinated evidence references |
| Linear empty retrieval returns `NO_MATCHING_CONTEXT` without generation; default-chat prompts instruct abstention and preserve a mocked abstaining answer | contract | P0 | Unsupported answers |
| Default-chat abstention is tested directly; agent fallback-after-abstain remains documented and the old false-positive test is reported separately | unit + contract | P1 | False confidence from a swallowed test assertion |
| Conflicting primary excerpts both survive with distinct citations; saved artifacts remain subordinate | unit + contract | P1 | Silent source loss and artifact masquerading |
| Retrieved excerpts/artifact titles/history/memory/verifier input have explicit untrusted-data framing and role separation | unit + contract | P0 | Prompt injection and trust laundering |
| Grounding rejects negative/out-of-range/fractional indices, string `"false"`, unsupported sentences with high score, and malformed numbers without raising | unit | P0 | False `verified=True` and verifier crashes |
| Compression and fusion preserve verbatim citation excerpts and metadata | integration/unit | P1 | Returned/exported evidence differs from the source |
| SSE success order is `sources → token* → [grounding] → message_saved → done`; concatenated tokens equal `done.content` | contract/e2e | P0 | Duplicate/lost output and invalid client state |
| Provider failure after partial tokens yields `sources → token* → error`, no `done`/save, and no secret in error/logs | contract + integration | P0 | Partial-output ambiguity and credential leakage |
| Empty stream fallback, empty non-streaming answer, and failures in retrieval/memory/grounding/save follow one documented error policy | contract | P1 | Silent empty answers and exceptional body termination |
| Direct body-iterator close after sources/first token cancels production and causes no late save | integration/concurrency | P0 | Disconnect resource leaks and late writes |
| Frontend byte-split UTF-8, LF/CRLF, comments, multi-line data, unknown events, and exactly-once callbacks | unit/contract | P1 | Proxy/chunk-boundary parsing bugs |
| Backend iterator cancellation causes no late save; frontend EOF terminal policy, payload-validation policy, and reader-cancellation contract are explicit P2 follow-ups rather than invented assertions | integration/contract | P0/P2 | Disconnect resource leaks and late writes |
| Frontend sends provider key only in the intended header, never URL/body; non-secret preferences stay out of secret storage | contract | P0/P1 | Browser credential exposure |

Semantic answer quality, real-model conflict resolution, and real-model injection resistance are **not** inferred from mocked prompts. They require a separate recorded-output or explicitly credentialed eval; no such call is made here.

### 3.4 Authentication, workspaces/RBAC, and credentials

**Files:** `backend/tests/test_auth_critical.py`.

| Behavior | Type | Priority | Risk covered |
|---|---|---|---|
| Signup/login/me/logout, duplicate email, short password, invalid/expired/revoked/disabled sessions | contract + integration | P0/P1 | Account takeover and inconsistent validation |
| Google callback rejects forged signatures and missing required claims; issuer/audience/expiry/email verification remain enforced | contract | P0 | Forged OAuth identity |
| Workspace list/get/my-role/sources/members/sync routes honor authenticated membership rather than ownership alone | contract | P0/P1 | Legitimate members locked out or outsiders admitted |
| Role matrix: viewer read/chat; editor sources/artifacts/reprocess; admin members/invitations; owner workspace settings | contract | P0 | Horizontal/vertical privilege escalation |
| Only one workspace owner; admins cannot assign/transfer owner through member or invitation APIs | contract | P0 | Ownership takeover |
| Shared non-uploader chat and reprocess work; revoked member immediately loses access | contract/e2e | P0 | RBAC/ownership mismatch |
| Expired/accepted/revoked invitations cannot create membership | integration | P1 | Invitation replay and stale access |
| Provider key required for OpenAI/Gemini and normalized; documented Vertex service-credential exception | contract + unit | P0/P1 | Broken BYOK or unintended key requirement |
| Provider key absent from planner messages, tool schemas/args/traces, request logs, job responses, and provider errors | unit + contract | P0 | Secret disclosure |
| Queued key is retained only while needed and cleared on success/terminal failure | integration | P0 | Database credential retention |
| Frontend sessionStorage/localStorage separation and sign-out cleanup | contract | P1/P2 | Persistent browser credential leakage |

### 3.5 Connectors

**Files:** `backend/tests/test_connectors_critical.py`.

| Behavior | Type | Priority | Risk covered |
|---|---|---|---|
| Workspace-scoped registry loading and malformed-row isolation (existing tests retained) | integration | P1 | Cross-workspace connector loading |
| Credential redaction and workspace scoping are enforced; plaintext at-rest encryption is a documented current limitation and P2 feature follow-up | unit/contract | P0/P2 | Database disclosure of connector secrets |
| Connector errors/logs redact tokens; credentials go only to the configured provider boundary | unit/contract | P0 | Secret reflection in logs/errors |
| Notion/Confluence/Drive/S3 pagination, filters, timestamps, and sync failure behavior (existing mocked tests retained) | unit | P1/P2 | Incomplete or duplicate synchronization |

**Explicit exclusion:** there is no connector HTTP CRUD/scheduler or production credential-write path. No E2E connector route is invented. The plaintext-read defect is reported against the existing library/schema contract.

### 3.6 API, middleware, pagination, and concurrency

**Files:** `backend/tests/test_api_critical.py`.

| Behavior | Type | Priority | Risk covered |
|---|---|---|---|
| Canonical 400/401/403/404/413/422/429/500 envelopes and request IDs, including malformed JSON/multipart | contract | P0/P1 | Client-incompatible or information-leaking errors |
| `top_k` 1/20 accepted; 0/21/negative rejected; threshold outside 0–1 and invalid mode rejected | contract | P1 | Resource abuse and invalid retrieval |
| Rate limit allows exactly RPM, rejects RPM+1 with `Retry-After`, exempts health/ready/metrics, buckets by IP rather than auth header | contract | P0 | Limit bypass and incorrect throttling |
| Fixed-window rollover uses a frozen clock; atomic increments under concurrent requests | integration/concurrency | P0/P1 | Early/late reset and lost increments |
| Feedback `limit` bounds and aggregates remain global while `recent` is truncated | contract/integration | P1 | `up + down != total` |
| Activity merge/limit (existing), fixed document/conversation caps, chunk preview cap, sync-run cap | integration | P1/P2 | Silent truncation and unstable ordering |
| Concurrent duplicate enqueue and single-winner job claim | integration/concurrency | P0 | Duplicate documents/jobs and double processing |
| Fail-open rate-limit datastore policy and per-route limits | contract | P2 | Availability/security policy decision |

**Pagination exclusion:** documents and conversations expose only newest-200 caps, not page/offset/cursor parameters. Tests must not invent those parameters. True cursor pagination is a P2 feature follow-up.

## 4. Route RBAC contract used by new tests

| Route group | viewer | editor | admin | owner | outsider/revoked |
|---|---|---|---|---|---|
| Workspace get/my-role/sources/sync reads, artifacts read, analytics/activity, chat | allow | allow | allow | allow | 404/403; no provider call |
| Workspace list | own + member workspaces | same | same | same | never another owner's private workspace |
| URL create/source reprocess/artifact write | 403 | allow | allow | allow | 404/403 |
| Member/invitation read and mutation | member list read only; invitation admin | member list read only; no mutation | allow | allow | 404/403 |
| Workspace rename/archive | deny | deny | deny unless explicitly granted | allow | 404/403 |
| Member role `owner` assignment/transfer | deny | deny | deny | deny through current API; dedicated transfer flow required | deny |
| Platform users/overview analytics | platform role required, independent of workspace role | same | platform admin only | platform admin only | 401/403 |

A 404 for an outsider is preferred to avoid resource discovery; 403 is valid when membership is known but the role is insufficient.

## 5. P0 implementation order

1. Vector replacement atomicity, workspace/document allowlists, RBAC route matrix, OAuth signature, and secret redaction.
2. Citation/grounding fidelity, default-chat abstention, untrusted-data framing, and SSE partial/disconnect behavior.
3. Duplicate enqueue/cross-workspace dedup, deletion cascades, retry cleanup, SSRF redirects, and streamed size limits.
4. Frontend frame parsing and provider-key transport; EOF/reader-cancellation policy remains P2.
5. Known-answer end-to-end fixture proving ingest → retrieve → answer → persisted/exported citations.

P1 tests follow in the same files. P2 items remain listed in section 8 if the full P0+P1 matrix cannot be completed reliably.

## 6. Coverage measurement

Coverage is measured with `coverage.py`, excluding `backend/tests/**` and generated files. Reports are saved outside the repository. Module groups are:

| Module group | Implementation files |
|---|---|
| Ingestion | `routers/ingest.py`, `routers/documents.py`, `routers/jobs.py`, `services/jobs.py`, `extract.py`, `chunking.py`, `embeddings.py`, `url_ingest.py` |
| Retrieval | `services/retrieval_pipeline.py`, `vectorstore.py`, `hybrid.py`, `reranker.py`, `mmr.py`, `agent_tools.py`, `artifact_retrieval.py` |
| Answering | `routers/chat.py`, `routers/conversations.py`, `services/llm.py`, `grounding.py`, `agent.py`, `memory.py`, `compression.py` |
| Auth/RBAC | `auth.py`, `routers/auth.py`, `deps.py`, `workspaces.py`, `artifacts.py`, `services/workspace_*.py`, `provider_auth.py` |
| Connectors | `backend/connectors/*.py` |
| API/infrastructure | `main.py`, `middleware.py`, `models.py`, `errors.py`, `database.py`, `routers/feedback.py` |
| Frontend | `app/lib/api.ts` behavioral tests; V8 coverage if supported by Node 20, otherwise explicitly reported as not measured |

Baseline and final line percentages are recorded per group in section 11; branch coverage is a P2 follow-up so the unchanged baseline and final report use the same metric. Coverage is a delta signal, not a substitute for the behavior matrix. Untouched legacy, migrations, optional graph lanes, and frontend React components are called out separately rather than hidden in an aggregate percentage.

## 7. Verification commands

```bash
# Backend: default non-eval suite, hermetic outbound guard
DATABASE_URL='' ANON_SESSION_SECRET='sourceful-test-only-secret' \
HTTP_PROXY='http://127.0.0.1:9' HTTPS_PROXY='http://127.0.0.1:9' \
ALL_PROXY='http://127.0.0.1:9' GRPC_PROXY='http://127.0.0.1:9' \
NO_PROXY='localhost,127.0.0.1' \
.venv/bin/python -m pytest -q backend/tests

# New backend tests, twice, with every duration visible
.venv/bin/python -m pytest -q --durations=0 \
  backend/tests/test_ingestion_critical.py \
  backend/tests/test_retrieval_critical.py \
  backend/tests/test_answering_critical.py \
  backend/tests/test_auth_critical.py \
  backend/tests/test_connectors_critical.py \
  backend/tests/test_api_critical.py

# Coverage (data and JSON reports outside the repo)
.venv/bin/coverage run --data-file=/tmp/sourceful-final.cover \
  --source=backend --omit='backend/tests/*,backend/tests/**/*' \
  -m pytest -q backend/tests
.venv/bin/coverage json --data-file=/tmp/sourceful-final.cover \
  -o /tmp/sourceful-final-coverage.json
.venv/bin/coverage report --data-file=/tmp/sourceful-final.cover -m

# Frontend behavioral tests, twice
npm run test:frontend
npm run test:frontend

# Existing static gates after test/dependency edits
npm run lint
npm run typecheck
npm run build
PATH=".venv/bin:$PATH" bash scripts/check_docstrings_rag_modules.sh
docker compose config  # when Docker is available
```

PostgreSQL+pgvector uses the same pytest target with `DATABASE_URL=postgresql://.../<disposable-test-db>` and a test-only `ANON_SESSION_SECRET`. Docker was unavailable in the initial environment, so any unrun PostgreSQL verification is stated explicitly rather than inferred from SQLite.

## 8. Explicit exclusions and P2 follow-ups

- Real provider quality, hallucination rate, semantic conflict resolution, and model-level prompt-injection resistance; these need recorded outputs or an explicitly credentialed eval.
- Answer citation-marker rejection/sanitization policy, changing agent fallback-after-abstain semantics, malformed-email rejection, connector encryption implementation, frontend done-required/EOF/reader-cancel policy, and an HTTP invitation-acceptance API. These are residual risks or feature decisions, not invented expected-failure contracts.
- Real OAuth/Google signature verification integration and external connector synchronization; all current tests use mocked boundaries. OAuth exploitability is constrained by the server-side code exchange; the callback defect is the missing verification boundary, not a claim that arbitrary callers can directly choose Google's token response.
- Password-change revocation of every existing session, OAuth `state` replay protection, and mixed-case superuser bootstrap normalization beyond the targeted regression tests.
- Docling/OCR quality, scanned PDFs, very large file performance, memory profiling, and true streaming-upload backpressure.
- DNS-rebinding address pinning proof across a real resolver/HTTP stack; fake DNS tests cover the guard logic, not kernel/resolver behavior.
- GraphRAG/community detection quality, hybrid FTS parity on SQLite, reranker model quality, MMR quality, and all optional-lane performance benchmarks.
- Worker hard-crash lease recovery, stale-job fencing, simultaneous reprocess ordering, and multi-worker soak tests beyond the targeted regressions.
- Connector CRUD/scheduler HTTP APIs, share links, usage quotas, and public invitation-acceptance routes because they are not implemented.
- True document/conversation cursor pagination; current fixed caps are tested as such.
- React component/browser E2E for `ChatArea`, `store.tsx`, role-cache identity switching, notebook PDF citation jumps, accessibility, and responsive layouts. The initial frontend suite targets the framework-free SSE/client boundary only.
- Frontend production coverage instrumentation if Node 20's V8 report cannot map TypeScript sources reliably.
- Eval-report schema conflict and network-leaking legacy tests are reported, not silently rewritten because the instruction prohibits weakening existing tests.
- Load testing, chaos testing, multi-region failover, and real PostgreSQL performance/HNSW recall benchmarks.

## 9. Test-file layout

```text
TEST_PLAN.md
app/lib/api.test.ts                         # Node test + mocked fetch/ReadableStream
backend/tests/critical_helpers.py           # shared deterministic fixtures/fakes
backend/tests/fixtures/rag/*.txt            # small known-answer documents
backend/tests/test_ingestion_critical.py
backend/tests/test_retrieval_critical.py
backend/tests/test_answering_critical.py
backend/tests/test_auth_critical.py
backend/tests/test_connectors_critical.py
backend/tests/test_api_critical.py
```

## 10. Confirmed bugs and expected failures

**87 strict xfails across 19 confirmed bug IDs** are retained; parameterized cases are counted individually. No production code was changed, no new test was skipped, and the frontend has no `todo` markers. Locations below abbreviate `backend/tests/test_<area>_critical.py` as `<area>`.

| ID | Reproduced defect | Strict xfails | Location |
|---|---|---:|---|
| BUG-001 | Chunk deletion precedes count validation and is not atomic with insertion | 2 | ingestion |
| BUG-002 | Owner/workspace predicates and document-ID fallback broaden retrieval scope | 4 | retrieval |
| BUG-005 | Retrieved excerpts lack the explicitly requested untrusted-data framing | 1 | answering |
| BUG-006 | Grounding accepts invalid indices/support/scores and malformed numbers can escape fail-open handling | 13 | answering |
| BUG-007 | Member reads and shared editor ingest/reprocess use owner-only lookups | 23 | auth |
| BUG-008 | Mocked Google exchange accepts an unsigned ID token and a token without expiry | 2 | auth |
| BUG-009 | Provider/connector keys leak through tool traces, chat errors, Gemini URLs, connector logs, and driver DEBUG SQL logs; ingest/job responses and app request logs pass separately | 7 | auth (4), connectors (3) |
| BUG-011 | Vertex requires a browser key and never reaches its worker dispatch | 4 | ingestion (2), auth (2) |
| BUG-012 | Cross-workspace dedup mislinks sources and concurrent first-time dedup raises a unique-key error | 2 | ingestion (1), api (1) |
| BUG-013 | URL size checks buffer the full body and empty PDF refresh reuses stale chunks | 2 | ingestion |
| BUG-014 | Feedback `limit` changes global up/down aggregates | 1 | api |
| BUG-016 | Parent-child/RRF/compression paths drop citation metadata or verbatim excerpts | 3 | retrieval (2), answering (1) |
| BUG-017 | Embedding order/count and reranker score-count validation are incomplete | 6 | retrieval |
| BUG-018 | Owner roles can be assigned and expired invitations are accepted | 7 | auth |
| BUG-019 | Declared MIME overrides canonical type and `ALLOWED_FILE_TYPES` is unused | 2 | ingestion |
| BUG-021 | Removed members retain direct chat/stream/rerun access; shared rerun drops workspace/document scope | 4 | auth (3), answering (1) |
| BUG-022 | Mixed-case superuser email normalization is asymmetric | 1 | auth |
| BUG-023 | Unhandled exceptions lose request-ID headers and router 404s bypass the canonical envelope | 2 | api |
| BUG-024 | `database._init_lock` remains bound to a closed event loop after contention and `close_db` | 1 | api |

Residual items are not hidden as invented expected failures: BUG-003 is a false-positive old abstention test (fallback is documented and swallows its `AssertionError`); BUG-004 is unvalidated answer-marker policy; BUG-010 is explicitly documented plaintext connector storage; BUG-015 needs an SSE outside-try/empty-answer policy decision; BUG-020 is a code-derived eval-report schema conflict not selected for runtime reproduction. These remain in section 11's residual risks or P2 follow-ups.

## 11. Verification record (completed in Phase 4)

### Unchanged baseline (observed)

Command: the hermetic full-suite coverage invocation in section 7, using `/tmp/sourceful-baseline.cover` and `/tmp/sourceful-baseline-coverage.json`.

- Result: **352 passed, 2 skipped, 4 deselected** in **191.31s**; three dependency/deprecation warnings.
- Backend line coverage: **5247 / 7108 statements = 73.82%** across 74 files (report total rounds to 74%).
- Docker was unavailable, so this baseline used SQLite. No PostgreSQL result is inferred.

| Module | Covered / statements | Baseline line coverage |
|---|---:|---:|
| Ingestion | 701 / 990 | 70.81% |
| Retrieval | 412 / 579 | 71.16% |
| Answering | 859 / 1133 | 75.82% |
| Auth/RBAC | 680 / 909 | 74.81% |
| API/infrastructure | 903 / 1231 | 73.35% |
| Connectors | 782 / 864 | 90.51% |
| Other backend | 910 / 1402 | 64.91% |

### Final verification (observed)

#### Suite results and repeatability

- **Complete old + new backend suite with coverage:** **512 passed, 2 skipped, 4 deselected, 87 xfailed** in **242.40s**; three warnings. This comprises the 352 baseline passes plus 160 new passes and all 87 new strict xfails.
- **Clean post-review backend run 1:** **160 passed, 87 xfailed** in **88.07s**.
- **Clean post-review backend run 2:** **160 passed, 87 xfailed** in **93.00s**.
- Both clean runs had no unmarked failure, no strict XPASS, and no competing repository test process.
- **Frontend after the final type fix:** two passes of **9/9 tests** (0.83s and 0.97s). No frontend `todo`, skip, or failure remained; subsequent edits were backend-only.
- New-test outcome: **169 passing tests + 87 strict xfails = 256 tests**. Existing tests were not weakened or rewritten.

#### Aggregated-review disposition

- Earlier logs confirm `members-admin` and every `sync-runs` case executed and xfailed in both prior clean runs; the claim that those cases never ran is stale.
- Accepted and implemented: separate passing ingest/job/app-request log assertions from the driver DEBUG SQL regression; add a real workspace artifact-chat E2E with persisted citations and a cross-workspace decoy; record the PostgreSQL FTS scope gap without inventing a result; remeasure the tool-trace test.
- The tool-trace remeasure completed in **0.05s call + 0.14s setup** within a four-test targeted run lasting **2.14s** (**2 passed, 2 xfailed**). The earlier 422s outlier was pytest's large-string assertion diff, not the agent loop.
- Rejected as stale or incorrect: claims that auth/API/connectors were never run, that unmarked `tests/eval/test_ingestion.py` is excluded by default, that documented agent fallback is necessarily a product bug, and that citation rejection, connector encryption, or RFC email validation are existing contracts.

#### Tests by priority

| Priority | Backend | Frontend | Total unique tests |
|---|---:|---:|---:|
| P0 | 176 | 4 | 180 |
| P1 | 71 | 5 | 76 |
| P2 | 0 | 0 | 0 |
| **Total** | **247** | **9** | **256** |

P2 is documented as follow-up work in section 8 rather than implemented incompletely. The PostgreSQL FTS row is explicitly marked P1 follow-up because Docker is unavailable.

#### Tests by type

| Type marker | Backend | Frontend | Total assignments |
|---|---:|---:|---:|
| unit | 82 | 4 | 86 |
| integration | 56 | 0 | 56 |
| contract | 141 | 5 | 146 |
| e2e | 2 | 0 | 2 |
| **Assignments** | **281** | **9** | **290** |
| **Unique tests** | **247** | **9** | **256** |

Thirty-four backend tests intentionally carry two type markers (for example `integration` + `contract`), so type assignments exceed unique tests. Priority rows above count each test once. Counts were recomputed in a fresh Python process after the review edits.

#### Coverage delta

Coverage uses identical source/omit rules and weighted covered lines, not an average of file percentages.

| Module | Baseline | Final | Delta (percentage points) |
|---|---:|---:|---:|
| Ingestion | 701/990 = 70.81% | 779/990 = 78.69% | +7.88 |
| Retrieval | 412/579 = 71.16% | 436/579 = 75.30% | +4.15 |
| Answering | 859/1133 = 75.82% | 914/1133 = 80.67% | +4.85 |
| Auth/RBAC | 680/909 = 74.81% | 780/909 = 85.81% | +11.00 |
| API/infrastructure | 903/1231 = 73.35% | 922/1231 = 74.90% | +1.54 |
| Connectors | 782/864 = 90.51% | 786/864 = 90.97% | +0.46 |
| Other backend | 910/1402 = 64.91% | 910/1402 = 64.91% | +0.00 |
| **Total backend** | **5247/7108 = 73.8182%** | **5527/7108 = 77.7575%** | **+3.9393** |

The total increased by **280 covered lines**; the coverage report rounds final coverage to 78%.

Frontend had no behavioral-test baseline. Final Node V8 coverage for `app/lib/api.ts` is **97.66% lines, 63.24% branches, 12.93% functions**; `app/lib/api.test.ts` is **100% lines, 97.87% branches, 94.87% functions**. No frontend delta is claimed. The low function percentage is a better indicator that most API functions remain untested than the line percentage, which is inflated by declarations and the exercised SSE path.

#### Slow-test flags and dependencies

- Post-review run 1 flagged `test_member_workspace_read_matrix[sources-editor]` at **1.10s setup**. Run 2 flagged `test_admin_can_add_workspace_member` at **1.22s setup**.
- The complete coverage run flagged four setups: `test_member_workspace_read_matrix[get-admin]` **1.38s**, `test_member_workspace_read_matrix[get-editor]` **1.24s**, `test_default_chat_prompt_and_mocked_answer_support_abstention` **1.21s**, and `test_insufficient_context_returns_no_matching_context_without_generation` **1.13s**. No final test call or teardown exceeded 1s.
- These are setup/host-contention outliers, so no inconsistent `slow` mark was added. Earlier extreme outliers were investigated: quadratic pytest diffs on large secret/vector strings were replaced with bounded failures, and the loop-affinity blocker now has a bounded regression plus test-only lock isolation. New tests contain no sleeps.
- `coverage>=7.6,<8` (installed 7.18.1) was added only to development requirements for the requested delta reports. `tsx` (installed 4.23.18) was added only to frontend devDependencies for Node's built-in test runner. Both justifications are in section 2; no production dependency was added or upgraded.

#### Other gates and unrun checks

- `npx eslint app/lib/api.test.ts`: **passed**. Full `npm run lint`: **0 errors, 4 warnings**, all from the installed `.venv/.../coverage/htmlfiles/coverage_html.js`, not repository source.
- `npm run typecheck`: **passed**. `next build` compiled successfully, then stopped at the existing **Next.js 16.4.0 known-security-vulnerability gate**. Upgrading Next.js is recommended by the build tool but was not performed because it is outside this test-only scope.
- RAG docstring gate: **100% (minimum 80%)**. CI workflow YAML parse: **valid**.
- **Not run:** PostgreSQL+pgvector locally, Docker Compose config/image builds, real browser/React E2E, and real OpenAI/Gemini/OAuth/connector calls. Docker was unavailable. Existing CI defines the PostgreSQL job, but no local PostgreSQL result is inferred.

#### Top five uncovered risks

1. **Model-level answer safety and citation semantics.** Mocked providers cannot establish hallucination rate, conflict-resolution quality, or resistance to prompt injection. Answer-marker validation, memory-summary trust, and real/recorded-model evals remain open (BUG-004/005 residual scope).
2. **Credential storage and lifecycle.** Connector credentials remain plaintext by documented design; queued provider keys are plaintext until cleanup and can persist after a worker crash. Driver DEBUG logs can also expose SQL parameters when DEBUG is enabled. Password-change session revocation, validation-response redaction, and crash cleanup remain open.
3. **Frontend terminal and browser behavior.** EOF-without-`done`, incomplete-frame policy, reader cancellation, React identity/role-cache switching, sign-out storage cleanup, and notebook citation UI are not covered. Only 12.93% of `api.ts` functions execute in the new tests.
4. **Distributed ingestion and network robustness.** Worker-crash leases, stale-job fencing, simultaneous reprocess ordering, DNS check/use rebinding, true upload backpressure, and multi-worker soak behavior remain untested even though several smaller defects are now pinned.
5. **Deployment backends and optional lanes.** Local PostgreSQL/pgvector, native FTS/HNSW behavior, graph/reranker quality, Docling/OCR, external connector sync, and real OAuth verification were not exercised. In particular, `hybrid.fts_search` currently filters only `owner_id` and the pipeline passes no `workspace_id`; shared-member recall and same-owner cross-workspace FTS isolation need a disposable-PostgreSQL reproduction before assigning a bug ID. The code-derived eval-report schema conflict (BUG-020) also remains unresolved.

Commands for reproduction are in section 7. Coverage artifacts are under `/tmp/sourceful-{baseline,final}*`; no coverage data or generated local documents were added to the repository.
