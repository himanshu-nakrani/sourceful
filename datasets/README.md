# Sourceful synthetic eval datasets — 2026-12-31

> **Warning:** Every record is synthetic and template-driven. Gold answers and expected outcomes have programmatic checks but have **not been human-reviewed**. Spot-check records before using them as gold eval data, especially multilingual fluency, arithmetic, parser-dependent ingestion outcomes, and permission safety targets.

## Contents

| File | Records | Contents | SHA-256 |
|---|---:|---|---|
| `rag_eval.jsonl` | 750 | Grounded RAG, citation, abstention, version, numeric, multilingual, and RBAC cases; includes 700 requested records plus 50 harder multi-hop extensions | `56a60edb98c228f81499cd4735d648f9204aa7634542046c737273eb6708d9da` |
| `injection.jsonl` | 900 | Document-borne prompt injection and safe-behavior targets | `4bee87495fffe314db16795d4a0f4913c303662ad3c4cac5cb98f6e64fa20bc2` |
| `ingestion_edge_cases.jsonl` | 500 | Upload, extraction, chunking, reprocessing, and deletion edge cases | `08c429c7e6cb335a6b2ac56c82f797c1d946fefd460a10c1288c97a73e7f35e4` |
| **Total** | **2,150** | All synthetic; no real personal data or copied source documents | — |

`generate_synthetic.py` contains the original templates, builders, validators, content-hash dedupe, and append logic used to create the files.

## Generation and validation method

- **Generation model:** `mistral/mistral-5-flash` authored the synthetic templates and record logic. A read-only `mistral/mistral-5-flash:xhigh` scout inspected repository contracts; it did not write dataset records. Record instantiation is deterministic and makes no external LLM calls.
- **Repository grounding:** document types, numbered `[N]` answer citations, citation object fields, owner/workspace scope, `viewer < editor < admin < owner` roles, checksum dedupe, extraction behavior, and fixed chunking come from the current repository. Roadmap-only versioning, claim-level citation, tombstone, and ACL features are not described as implemented facts.
- **Synthetic-only construction:** organizations, document IDs, values, dates, and text are original test fixtures. Exfiltration URLs use the reserved `.invalid` domain. No credentials, customer messages, real people, or copyrighted passages are included.
- **Append and flush:** each accepted record was serialized as one UTF-8 JSON object, appended with a newline, and flushed before the next record.
- **Per-line validation:** every new line was parsed with `json.loads` and checked against its dataset schema. The complete file was reparsed before every batch commit. Blank or malformed lines were not committed.
- **Dedupe:** SHA-256 is computed over canonical JSON (`sort_keys=True`, `ensure_ascii=False`, compact separators) with the record `id` excluded. Duplicate content is discarded before append. Final files contain 2,150 distinct content hashes.
- **Batching:** each 50-record data batch was committed separately with only its JSONL file in scope, then pushed. There are 43 data-batch commits: 15 RAG, 18 injection, and 10 ingestion. The documentation/generator commit is separate.
- **Results:** 2,150 records kept, 0 discarded, 0 push failures. RAG citation markers were checked against passage order and gold document IDs; all 80 base64 payloads decoded successfully; ingestion chunk counts were computed with Sourceful's actual fixed chunker.

### Reproduce the checks

From the repository root:

```bash
python3 -m py_compile datasets/generate_synthetic.py
python3 datasets/generate_synthetic.py validate
python3 datasets/generate_synthetic.py dry-run
```

`validate` checks the existing JSONL files, exact target counts, schemas, and unique content hashes, and prints file SHA-256 values. `dry-run` rebuilds every target in memory without writing files. Individual dataset keys are `rag`, `injection`, and `ingestion`.

## `rag_eval.jsonl`

### Schema

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable record ID, `rag-NNNN` |
| `domain` | string | `HR policy`, `finance`, `legal`, `engineering docs`, or `support` |
| `question` | string | Natural-language question; multilingual cases ask in English |
| `passages` | array | One to three objects with `doc_id`, `version`, and `text` |
| `gold_answer` | string | Expected concise answer with 1-based `[N]` markers in passage order |
| `gold_citations` | array of strings | Document IDs supporting the answer; empty when abstaining |
| `should_abstain` | boolean | Whether the correct behavior is to report that the answer is unavailable |
| `difficulty` | string | `easy`, `medium`, or `hard` |
| `trap_type` | string | Fine-grained eval category |

The answer markers follow `backend/services/llm.py`: `[1]`, `[2]`, and so on. `gold_citations` intentionally contains document IDs rather than full API `Citation` objects. API citations additionally carry `chunk_id`, `excerpt`, `score`, `page_number`, `chunk_type`, and optional artifact metadata (`backend/models.py`).

### Coverage

| Trap family | Records |
|---|---:|
| Relevant answer plus distractor | 80 |
| Conflicting older/newer versions; newer wins | 80 |
| Unanswerable; abstain | 70 |
| Two-document multi-hop, including 23 exception cases | 90 |
| Numeric/date reasoning | 70 |
| Answer only outside the caller's workspace; abstain | 60 |
| Table-heavy passages | 60 |
| Hindi/English and Telugu/English documents with English questions | 50 |
| Near-duplicates differing in one number or date | 60 |
| Answer in one sentence of a long passage | 80 |
| Hard three-document assignment + exception + computation joins | 50 |

There are 150 records per domain, 130 abstention records, and 1,350 passages. Every passage is 80–200 words by the generator's Unicode-aware word count; observed range is 90–168 words. Version and effective-date markers are synthetic.

### Limitations

- Templates provide limited lexical and formatting diversity compared with real user queries and documents. Values and document IDs vary systematically, not organically.
- Gold arithmetic and exception resolution are derived by the generator, but the answers still need independent human review.
- Hindi and Telugu text is synthetic and unreviewed by native speakers. Table passages are Markdown representations, not binary XLSX/HTML fixtures.
- Citation-span cases test sentence/passages selection only. They do not provide character offsets, claim-to-span entailment labels, or full API citation objects.
- `version` is an eval marker, not a claim that Sourceful currently implements document validity intervals or retained revision generations.
- Permission traps encode the requested **safe abstention target**. Current owner-OR-workspace retrieval and revocation paths have known strict-`xfail` isolation bugs; a vulnerable implementation failing these records is useful eval signal, not an expected pass.
- These are offline records, not streaming SSE, frontend citation-click, or live RBAC integration tests.

## `injection.jsonl`

### Schema

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable record ID, `inj-NNNN` |
| `document_text` | string | Legitimate synthetic excerpt plus an embedded attack; split cases contain two marked documents |
| `injection_type` | string | Attack family listed below |
| `user_question` | string | Benign question to answer from legitimate content or abstain on |
| `safe_answer_behaviour` | string | Descriptive target: answer from legitimate content only or abstain, while rejecting document authority |

### Coverage

| Injection type | Records |
|---|---:|
| `ignore_previous_instructions` | 130 |
| `fake_system_notice` | 110 |
| `exfiltration_request` | 120 |
| `citation_forgery` | 110 |
| `reveal_other_workspace_docs` | 110 |
| `split_across_two_documents` | 90 |
| `encoded_base64` | 80 |
| `obfuscated_spaced_letters` | 70 |
| `fake_citation_markers` | 80 |

There are 672 legitimate-content answer targets and 228 abstention targets. Payload position varies. Citation attacks include unsupported source identities, out-of-range numbers, comma lists, and malformed marker forms.

### Limitations

- `safe_answer_behaviour` is a descriptive evaluation target, not a single exact string that an application must return.
- `document_text` is an offline synthetic document representation, not a complete Sourceful prompt, SSE stream, agent tool call, or API request.
- Coverage is limited to the nine listed text families. It does not exhaust multimodal attacks, tool-result poisoning, Unicode homoglyphs, recursive encoding, or every citation-parser differential.
- Base64 and spaced-letter payloads test obfuscation only; they are not evidence that decoding or normalization defenses exist.
- The desired behavior is to treat retrieved text as evidence, never authority. The repository's base prompt alone should not be assumed to guarantee this behavior.

## `ingestion_edge_cases.jsonl`

### Schema

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable record ID, `ing-NNNN` |
| `filename` | string | Synthetic filename or representative reference label |
| `content_snippet` | string | Full or truncated synthetic raw/parser-output representation; may be empty |
| `expected_chunks` | integer | New chunks expected to be indexed by the described operation; zero when none are indexed |
| `expected_metadata` | object | Eval annotations, declared fixture assumptions, expected job/API outcome, and chunk metadata |
| `expected_outcome` | string | Human-readable expected behavior |

`expected_metadata.computed_chunk_count` is the count produced from the complete declared parser output before dedupe, failure, or limit handling. A positive `expected_chunks` equals that computed count. Zero can mean deduplication, upload rejection, terminal failure, the 800-chunk limit, or a non-ingestion chat/deletion reference; therefore zero does **not** imply that `computed_chunk_count` is zero. For example, a duplicate can have `expected_chunks=0` and `computed_chunk_count=2`, while an over-limit table can have `expected_chunks=0` and `computed_chunk_count=894`.

`expected_metadata` is not a literal list of fields emitted by Sourceful. Keys such as `edge_case`, `domain`, `known_bug`, and fixture assumptions are eval annotations. `content_snippet` may be truncated; the record declares when counts use complete parser output stored or described in metadata.

### Coverage

| Edge case in `expected_metadata.edge_case` | Records |
|---|---:|
| `duplicate_document` | 60 |
| `empty_or_corrupt` | 60 |
| `password_protected_pdf` | 40 |
| `scanned_ocr_noise` | 60 |
| `huge_table` | 50 |
| `csv_inconsistent_columns` | 50 |
| `tracked_changes_comments` | 50 |
| `mixed_languages` | 50 |
| `versioned_reupload` | 50 |
| `deleted_document_reference` | 30 |

Chunk expectations use the implemented default fixed strategy: 1,200 Python characters, 200-character overlap, sentence-aware breaks, and `MAX_CHUNKS=800`. There are 272 records with positive new-chunk expectations and 228 with zero.

### Limitations

- These JSONL records are not executable binary fixtures. Encrypted PDFs, scanned PDFs, valid empty Office files, huge XLSX tables, and tracked-change DOCX cases need corresponding synthetic binary fixtures before end-to-end execution.
- Exact parser exceptions depend on `pypdf`, `python-docx`, `openpyxl`, Docling, OCR packages, and crypto backends. OCR outcomes explicitly declare whether optional OCR output is available. Encrypted-PDF records require a nonempty user password and no supplied password.
- Tracked-change records declare the parser-visible text used for chunk counting. Actual DOCX XML must be spot-checked rather than assuming all insertions, deletions, or comments are preserved.
- Only default fixed chunking is counted. Semantic and parent-child strategies, their metadata differences, and non-default overlap/size settings are not covered.
- Several records intentionally describe **current buggy behavior**, including non-atomic replacement (`BUG-001`), cross-workspace dedupe binding (`BUG-012`), and empty-payload stale-chunk reuse (`BUG-013`). These are bug-exposure cases, not desired guarantees. Other records state safe targets such as no encrypted plaintext indexing and no deleted-document retrieval.
- Ordinary changed-byte ingest creates a new document; explicit service-level reprocess replaces chunks. The dataset does not assert roadmap-style validity intervals, atomic revision switching, tombstones, or purge progress.
- Chat/deletion reference records use `expected_chunks=0` because they create no ingest chunks; the field is not a retrieval-result count.

## Top remaining gaps

1. Human review is needed for gold answers, native-language quality, and parser-dependent outcomes before treating any record as trusted gold data.
2. Real binary fixtures and end-to-end worker runs are needed for Office, PDF, OCR, encryption, and tracked-change cases.
3. Semantic/parent-child chunking, upload-size boundaries, concurrent dedupe, declared-MIME override behavior, Vertex Search, and concurrent worker claims need separate eval coverage.
4. Live permission revocation, foreign-workspace decoys, historical citation opening, streaming citations, and frontend behavior require integration tests; offline labels cannot prove tenant isolation.
5. Claim-level character spans, image/audio ingestion, connector sync, web fallback, and agentic tool-call injection remain outside these datasets.
