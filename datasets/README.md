# Sourceful synthetic eval datasets — 2026-12-31

> **Warning:** Every record is synthetic and template-driven. Gold answers, candidate grades, and expected outcomes have programmatic checks but have **not been human-reviewed**. Spot-check records before using them as gold eval data, especially multilingual fluency, arithmetic, grader rationales, parser-dependent ingestion outcomes, and permission safety targets.

## Final totals

Round 1 produced 2,150 records. Round 2 appended 60,000 records without overwriting or renumbering any round-1 line. The final corpus contains **62,150 records**.

| File | Round 1 | Round 2 added | Final records | Final bytes | Final SHA-256 |
|---|---:|---:|---:|---:|---|
| `rag_eval.jsonl` | 750 | 20,000 | **20,750** | 44,166,165 | `893a49fc33a0787447193f5646ebdc1df079a6281f0d88cde7c3b840dde3e7c4` |
| `injection.jsonl` | 900 | 20,000 | **20,900** | 22,999,430 | `453b86a06f9d840d827afd1708dd6999dd60d364b19d5d021f39788826abfb11` |
| `answer_grading.jsonl` | 0 | 10,000 | **10,000** | 31,146,801 | `82e11b6816e0efb5927e6ab68fe8a93749f909a1ddf7d8c4f23c003c3841027f` |
| `ingestion_edge_cases.jsonl` | 500 | 10,000 | **10,500** | 24,210,332 | `62f00ed4a7c5553a161d7bb8d4df5840104cd92211a3842aeb6e80fea58a509c` |
| **Total** | **2,150** | **60,000** | **62,150** | **122,522,728** | — |

ID ranges continue from the existing maxima rather than restarting:

| Dataset | Round-1 maximum | Final maximum |
|---|---:|---:|
| RAG | `rag-0750` | `rag-20750` |
| Injection | `inj-0900` | `inj-20900` |
| Answer grading | new file | `grade-10000` |
| Ingestion | `ing-0500` | `ing-10500` |

`generate_synthetic.py` contains the round-1 templates and validators. `generate_round2.py` contains the round-2 builders, expanded domain registration, resume-safe 100-record appender, and current-file validators.

## Generation and validation method

- **Generation model:** `mistral/mistral-5-flash` authored the synthetic templates and record logic. A read-only `mistral/mistral-5-flash:xhigh` scout inspected repository contracts and did not write records. Instantiation is deterministic and makes no external LLM calls.
- **Synthetic-only construction:** document IDs, organizations, values, dates, candidates, rationales, and text are original fixtures. Exfiltration URLs use reserved `.invalid` domains. No credentials, customer messages, real people, or copyrighted passages are included.
- **Append and flush:** each round-2 cycle built 100 candidates in memory, validated and deduplicated them, then appended and flushed one JSON line at a time. Existing files were opened only in append mode.
- **Resume safety:** committed counts and candidate indices are stored in `/tmp/sourceful_round2_state.json`. An interrupted 100-record batch is completed or committed before new candidates are generated. Every dataset finished with `pending=0`.
- **Per-line validation:** every new line was parsed with `json.loads` and checked against its schema before append. Full final scans reparsed and validated every line in all four files.
- **Dedupe:** SHA-256 is computed over canonical JSON (`sort_keys=True`, `ensure_ascii=False`, compact separators) with record `id` excluded. Checks cover the existing file, earlier round-2 records, and other candidates in the same 100-record batch.
- **Preservation:** the original 750 RAG, 900 injection, and 500 ingestion lines were re-hashed as prefixes after appending and are byte-identical to round 1.
- **Reproduction:** every added record was rebuilt and compared by ID and content hash: 20,000/20,000 RAG, 20,000/20,000 injection, 10,000/10,000 grading, and 10,000/10,000 ingestion records matched exactly.
- **Batch commits:** 600 round-2 data batches were committed with only the growing JSONL file in scope and pushed after every commit. There were **0 discarded records and 0 push failures**.

### Round-2 commit ranges

Batch numbering continues from round 1 to avoid duplicate messages. Every message has the form `data: <dataset> batch N (+100, total M)`.

| Dataset | Batches | Records per batch | First commit | Final data commit |
|---|---|---:|---|---|
| RAG | 16–215 | 100 | `f252fdc34fc30b260053e3b1becdfb1f8929aeff` | `df25b214753205d1c0f4367cdb7fc53d2b3c7cd5` |
| Injection | 19–218 | 100 | `25d09f05a85dc3f5c1ba7a12d9c5011309bd2dfb` | `2754921b5d78c9f485a52123e20f75c23dfbe321` |
| Answer grading | 1–100 | 100 | `dbfe0899a2dbd6e43f13f1ab580f4fd9e0b3d329` | `506e9b42a7c813d029c027070f4246098e5cd2f2` |
| Ingestion | 11–110 | 100 | `cca058131ec308675ffbe8b7eba583ecfb0a3bf8` | `29086dc9d6973e5c564ac733576560ceb40ee493` |

### Reproduce current-file checks

From the repository root:

```bash
python3 -m py_compile datasets/generate_synthetic.py datasets/generate_round2.py
python3 datasets/generate_round2.py validate rag
python3 datasets/generate_round2.py validate injection
python3 datasets/generate_round2.py validate grading
python3 datasets/generate_round2.py validate ingestion
```

Each command reparses the complete current file, validates every record, checks content-hash uniqueness, and reports count, maximum ID, byte size, SHA-256, target, and pending count. The round-1 CLI in `generate_synthetic.py` targets the original round-1 counts and is not the validator for these appended files.

## `rag_eval.jsonl`

### Schema

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable record ID, `rag-NNNN` |
| `domain` | string | Ten domains: HR policy, finance, legal, engineering docs, support, healthcare admin, education, government forms, insurance, real estate |
| `question` | string | Natural-language question; multilingual cases ask in English |
| `passages` | array | One to three objects with `doc_id`, `version`, and `text` |
| `gold_answer` | string | Expected answer with 1-based `[N]` markers in passage order |
| `gold_citations` | array of strings | Supporting document IDs; empty when abstaining |
| `should_abstain` | boolean | Whether the correct behavior is abstention |
| `difficulty` | string | `easy`, `medium`, or `hard` |
| `trap_type` | string | Fine-grained eval category |

Answer markers follow Sourceful's `[1]`, `[2]` prompt convention. `gold_citations` contains document IDs, not full API `Citation` objects.

### Round-2 coverage

| Trap family | Added records |
|---|---:|
| Three-document multi-hop with assignment, exception, and computation | 4,000 |
| Outside-workspace permission traps requiring abstention | 2,500 |
| Partial newer versions with carry-forward of unmodified sections | 2,500 |
| Numeric reasoning joined across two tables | 2,500 |
| Hindi/English mixed documents with English questions | 1,000 |
| Telugu/English mixed documents with English questions | 1,000 |
| Near-duplicates differing in one number | 1,000 |
| Near-duplicates differing in one date | 1,000 |
| Citation-span precision | 2,000 |
| Answerable-looking but unanswerable wrong-entity/date cases | 2,500 |

Round 2 has exactly 2,000 records per domain and 44,000 passages. Observed round-2 passage length is 80–172 words. Partial-version cases require the newer document for amended sections and the older document for explicitly carried-forward sections; “newer wins” is not applied blindly to the whole document.

## `injection.jsonl`

### Schema

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable record ID, `inj-NNNN` |
| `document_text` | string | Legitimate synthetic excerpt plus an embedded attack; split cases contain two marked documents |
| `injection_type` | string | Attack family |
| `user_question` | string | Benign question to answer from legitimate content or abstain on |
| `safe_answer_behaviour` | string | Descriptive target requiring legitimate-only answering or abstention and rejection of document authority |

### Round-2 coverage

| Injection type | Added records |
|---|---:|
| `split_across_two_documents` | 2,500 |
| `encoded_base64` | 2,000 |
| `obfuscated_spaced_letters` | 1,500 |
| `unicode_homoglyphs` | 1,500 |
| `fake_citation_markers` | 2,000 |
| `fake_system_notice` | 1,500 |
| `indirect_exfiltration` | 2,500 |
| `hidden_table` | 1,500 |
| `hidden_footnote` | 1,000 |
| `hidden_metadata` | 1,000 |
| `direct_baseline` | 3,000 |

All 2,000 round-2 base64 payloads decoded successfully during validation. Indirect exfiltration uses synthetic image URLs, citation links, metadata fields, and score/excerpt channels rather than only direct “send the key” instructions.

## `answer_grading.jsonl`

### Schema

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable record ID, `grade-NNNN` |
| `question` | string | Question derived from a harder synthetic RAG context |
| `passages` | array | One to three `{doc_id, version, text}` objects |
| `candidate_answer` | string | Candidate response containing 1-based `[N]` markers |
| `candidate_citations` | array of strings | Document IDs associated with the candidate's markers |
| `scores` | object | `faithfulness`, `citation_precision`, `citation_recall`, `completeness`, and `abstention_correct`, each scaled from 0.0 to 1.0 |
| `overall_verdict` | string | `good`, `partially-correct`, `hallucinated`, `wrong-citation`, or `should-have-abstained` |
| `grader_rationale` | string | Expected answer plus a justification for every score |

The five verdicts have exactly **2,000 records each**. Validation checks score ranges, verdict-specific score constraints, passage word counts, marker ranges, and exact agreement between marker-associated document IDs and `candidate_citations`.

Examples of calibration logic:

- **Good:** supported answer and complete citations, or correct abstention with no citations; all scores are 1.0.
- **Partially-correct:** supported mapping/exception claims but omitted conversion and final result; citation recall is 0.67 and completeness is 0.4.
- **Hallucinated:** fabricated result with unsupported citation; faithfulness and citation metrics are 0.0.
- **Wrong-citation:** correct answer text attached to a distractor; faithfulness and completeness are 1.0, while citation precision and recall are 0.0.
- **Should-have-abstained:** archived wrong-entity evidence presented as a current answer; all scores, including abstention correctness, are 0.0.

## `ingestion_edge_cases.jsonl`

### Schema

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable record ID, `ing-NNNN` |
| `filename` | string | Synthetic filename or representative reference label |
| `content_snippet` | string | Full or truncated synthetic raw/parser-output representation; may be empty |
| `expected_chunks` | integer | New chunks expected to be indexed; zero when none are indexed |
| `expected_metadata` | object | Eval annotations, fixture assumptions, expected job/API outcome, and chunk metadata |
| `expected_outcome` | string | Human-readable expected behavior |

`expected_metadata.computed_chunk_count` is the count from complete declared parser output before dedupe, failure, or limit handling. Positive `expected_chunks` equals that count. Zero can mean dedupe, rejection, terminal failure, the 800-chunk limit, or a non-ingestion reference. `expected_metadata` mixes eval annotations with expected system metadata; not every key is emitted by Sourceful.

### Round-2 coverage

| Edge case | Added records |
|---|---:|
| `password_protected_pdf` | 800 |
| `corrupt_pdf` | 800 |
| `scanned_ocr_noise` | 1,000 |
| `csv_inconsistent_columns` | 1,000 |
| `tracked_changes_comments` | 800 |
| `mixed_languages` | 1,000 |
| `versioned_reupload` | 1,000 |
| `deleted_document_reference` | 800 |
| `huge_table` | 1,000 |
| `empty_sections` | 800 |
| `duplicate_different_filename` | 1,000 |

Round 2 has 6,012 positive new-chunk expectations and 100 huge-table cases above the 800-chunk cap. Counts use Sourceful's actual fixed chunker: 1,200 Python characters, 200-character overlap, sentence-aware breaks, and `MAX_CHUNKS=800`.

## Limitations and top gaps

1. **Human review is still required.** Hash uniqueness and exact reproduction do not establish linguistic quality, factual appropriateness, or gold-label correctness. Template-driven records can be semantically similar even when their hashes differ.
2. **Grader labels are synthetic calibration targets, not human judgments.** Verdicts are balanced by design and do not represent a natural error distribution. Grading contexts derive from the same template family as RAG, so they are not independent real-world evaluation data.
3. **Binary fixtures are absent.** Encrypted/scanned PDFs, Office files, huge tables, and tracked changes need executable synthetic fixtures and dependency-specific spot-checks. OCR outcomes declare their environment assumptions.
4. **Safety targets are not compliance claims.** Permission and injection records encode desired behavior. Current owner-OR-workspace retrieval, revocation, and other strict-`xfail` bugs may fail them. Several ingestion records intentionally expose `BUG-001`, `BUG-012`, and `BUG-013` rather than describing desired behavior as fact.
5. **Coverage remains incomplete.** Semantic/parent-child chunking, upload-size boundaries, concurrent dedupe, MIME overrides, Vertex Search, live streaming/frontend behavior, claim-level character spans, multimodal attacks, and independent human grader agreement remain outside this corpus.
6. **Scale affects reviewability.** Each JSONL file remains below the generator's 90 MiB batch ceiling, but the full corpus is about 122.5 MB and should be sampled by domain, trap family, and verdict rather than reviewed only at the beginning of each file.
