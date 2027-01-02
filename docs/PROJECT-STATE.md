# CleanDocs AI - project state (read this first)

[Back to the handbook index](README.md)

Last updated: 2027-01-02. Owner: Rajat. Repo: https://github.com/roy777rajat/docindex (local `E:\dev\docindex`).

## 0. Resume here (new session: read this section, then section 6)
**State on 2027-01-01, end of day.** Everything up to phase 11A is live and checked on real files. Nothing is half-deployed.

| Part | Live version | Checked how |
|---|---|---|
| AWS stacks `cleandocs-core`, `cleandocs-orchestration` | core updated 2027-01-01 (owner-index), orchestration 2026-11-22 | both healthy, queues and DLQ empty |
| Render, 16 services | enrichment 0.3.1 and graph 0.3.1 on `56a3783`; embedding 0.2.0 on `efd914c`; the other 13 on `73c25fa` (they do not use the later changes) | all live |
| Neo4j Aura Free | 7 documents, 7 chunks, 5 organisations, 3 people | every stored value read, only register people by name |
| Family register | loaded in DynamoDB (`FAMILY#REGISTER`), source `secrets/family.json` on Rajat's PC only | 3 people, no assets yet |
| Test data | 2 ZIPs with 5 PDFs (certificate, marksheet, cheque, employment letter, family insurance cards) | all COMPLETED, right type, right person per page |

**Next actions, in this order** (details in section 6): change the service secret (small items), then B. phase 11B + 11C, C. phase 11D + 11E, D. query-api.

**How a change goes live:** Claude edits and tests in its own workspace -> saves to `E:\dev\docindex` -> Rajat reviews, commits, pushes -> Claude deploys the changed
Render services after Rajat says so. Render builds from GitHub, so a deploy before the push ships the old code.

**What Claude can use:** AWS (admin user), GitHub, Neo4j and Render connectors, and file read/write in the project folder. The Linux shell on the PC did not
start (needs up to 17 GB free disk), so Claude runs the tests in its own workspace on a clone of this public repo.

**Secrets Claude never needs in chat:** `SERVICE_AUTH_SECRET` (Rajat's password manager and Render), `secrets/neo4j.env`, `secrets/family.json`.

Purpose of this file: one place that tells a new reader (or a new Claude session) what exists, how it fits together, what was
decided, what is unfinished and what to improve. Companion docs are listed at the end.

## 1. What CleanDocs AI is
A personal, low-cost document ingestion and indexing platform. You upload a PDF, image, Word, Excel, text file or a ZIP of those.
It validates, converts, cleans, OCRs (scans), classifies, labels with a small LLM, splits into chunks and indexes them into an
Amazon Bedrock Knowledge Base (vectors in S3 Vectors) with citation metadata. **There is no chatbot / search API yet** (planned:
`query-api`). Everything is built to be searched later by meaning AND by metadata (owner, type, tags, date, filename...).

## 2. Architecture in one page
```
you (curl/Postman) --> upload-service (Render) --> S3 raw/ + DynamoDB registry --> Step Functions "cleandocs-ingestion"
   ingestion workflow: validation(root) -> archive (ZIP only) -> manifest -> wait until all files settle
                       -> vector-indexing (Bedrock sync job) -> reconciliation (evidence report)
   per-file workflow "cleandocs-file" (one file at a time through a DynamoDB gate; dispatcher Lambda every 5 min):
     validation -> normalization -> cleaning -> duplicate -> extraction (OCR/Textract) -> metadata -> enrichment (LLM, soft)
     -> chunking -> embedding (writes kb-source/ chunk + sidecar) -> [entity-extraction -> graph (Neo4j): optional, never fail a file]
```
- **16 FastAPI services** on Render Free (Docker, Frankfurt), one per stage, each `https://cleandocs-<name>-service.onrender.com`.
  Called only by Step Functions (and by you with the bearer secret). No Swagger pages anywhere (disabled on purpose).
- **Neo4j Aura Free** (outside AWS): document graph, written by graph-service, rebuilt from S3 at any time.
- **AWS (eu-west-1)**: S3 bucket, SQS file queue + DLQ, DynamoDB `cleandocs-registry` and `document-ingest-trail`, Step Functions x2,
  dispatcher Lambda + EventBridge schedule, EventBridge Connection (adds the bearer header), Bedrock Knowledge Base, S3 Vectors
  bucket + index, 3 IAM users (tiers), roles, log groups. Textract (OCR) and Bedrock models are called by services.
- **Auth**: every call except `/health/*` needs `Authorization: Bearer <SERVICE_AUTH_SECRET>` (same value in Render env group
  `cleandocs-auth` and in the orchestration stack parameter). Services fail closed (503) if the secret is not configured.
- **Least privilege**: three AWS keys (IAM users) - `ingest` (upload, archive), `processing` (most stages, Textract, Bedrock invoke),
  `indexing` (vector-indexing, reconciliation). Render has only these keys, never your admin credentials.

## 3. The 16 services
| # | Service | Job |
|---|---|---|
| 1 | upload | Receive file (`owner`, `label`, `Idempotency-Key`), hash, store original, register, start the workflow |
| 2 | validation | Magic-byte/type/size/page checks (never trusts the extension) |
| 3 | archive | Unzip safely (zip-bomb, count, depth limits); children inherit the ZIP's owner |
| 4 | manifest | List files of an ingestion, status roll-up (`GET /api/v1/ingestions/{id}`) |
| 5 | normalization | PDF/DOCX/XLSX/CSV/TXT/image -> page/block JSON; flags scanned pages needing OCR |
| 6 | cleaning | Text clean-up (whitespace, hyphenation, control chars) |
| 7 | duplicate | Exact duplicate by SHA-256 (policy SKIP/LINK/REPROCESS) |
| 8 | extraction | Keep text-layer pages; OCR scanned pages with Textract (few pages per call, monthly cap); saves average OCR confidence |
| 9 | metadata | Rules: title, doc type guess, language hint, dates, keywords |
| 10 | enrichment | One Amazon Nova Micro call: doc type and subtype (closed lists of `ontology.py`), tags, description, title, language, date, PII flag, organisations, people, whom it is about (soft stage) |
| 11 | chunking | Layout-aware chunks (headings, tables by rows with header repeated, paragraph split, overlap) |
| 12 | embedding | Validates chunks, writes `kb-source/<doc>/<chunk>.txt` + `.metadata.json` sidecar (Bedrock creates the embeddings) |
| 13 | vector-indexing | Starts/polls the Bedrock ingestion job for the ingestion |
| 14 | reconciliation | Evidence-based final status per document/ingestion (S3 objects, KB status, sidecar owner match) |
| 15 | entity-extraction | Optional regex entity candidates (never blocks) |
| 16 | graph | Links documents through family members and organisations in Neo4j; `POST /api/v1/graph/expand` for the later RAG search |

## 4. Data and metadata
- **S3 layout** (bucket `cleandocs-<account>-eu-west-1`): `raw/documents/<doc>/original/<file>` (immutable originals),
  `processed/documents/<doc>/<stage>/...` (every stage output, incl. `extraction/raw/textract_p*.json`, `metadata/enrichment.json`,
  `chunks/chunks.json`, `manifests/chunks.json`), `kb-source/<doc>/` (what Bedrock indexes), `tmp/`, `deploy/` (workflow packages).
- **Registry rows**: `DOC#<id>/META`, `INGEST#<ing>/META`, `INGEST#<ing>/DOC#<id>` (membership), `CHECKSUM#<sha>/CLAIM` (duplicate claim),
  `IDEMP#<key>/CLAIM` (idempotency), `GATE#GLOBAL/LOCK`, `FAMILY#REGISTER/META` (people and assets; kept by delete-all), `BUDGET#<yyyy-mm>/COUNTERS` (Textract pages, enrichment docs).
- **Trail** (`document-ingest-trail`): one STARTED and one COMPLETED row per service call per document (append-only audit).
- **Chunk metadata (sidecar, max 1,500 bytes)**: `document_id, chunk_id, chunk_index, filename, ingestion_id, doc_type, owner,
  file_kind, language, uploaded_at (epoch s), ocr_confidence, ocr_low_confidence, doc_date, tags[], has_pii, parent_document_id,
  archive_entry_path, page_start, page_end, sheet, section, doc_subtype, about[] (person codes), year`. Details: `docs/citations.md`.
- **Owner model**: `owner` records who uploaded a file. It is **not** an access rule: the family shares one login and sees everything (decided 2027-01-01).

## 5. What is DONE (all in Git; automated tests run on mocked AWS)
| Phase | Result |
|---|---|
| 0-1 | Architecture, shared library (config, errors, audit, registry, pipeline, auth) |
| 2 | AWS core stack `cleandocs-core` deployed; KB smoke test passed |
| 3-6 | Ingestion, processing, chunking/embedding/indexing services, graph skeleton |
| 7 | Orchestration stack `cleandocs-orchestration` (gate, dispatcher, 2 state machines) deployed |
| 8 | Reconciliation (evidence-based statuses) |
| 9 | Render Blueprint, deploy scripts, runbook; 15 services deployed and verified end to end (smoke test, 3-PDF ZIP COMPLETED) |
| 10A | `owner` at upload (ZIP children inherit); richer chunk metadata; reconciliation checks `sidecar_owner_matches_registry`, `sidecar_attributes_present` |
| 10B | enrichment-service (Nova Micro `eu.amazon.nova-micro-v1:0`), soft stage before chunking, monthly cap 1,000 docs, tags/doc_date/has_pii in chunks |
| 10-extra | OCR confidence + `ocr_low_confidence` (<80) saved; admin tools (`cleandocs.ps1`: list, delete one, delete all), `warm-up.ps1`, `show-config.ps1`, `teardown-account.ps1` |
| Verified live | After 10A/10B deploy: 2-file ZIP with `owner=bob` COMPLETED, reconciliation OK, Enrichment step ran |
| 10C | `owner-index` on the registry (deployed 2027-01-01, old rows backfilled); `cleandocs.ps1 list -Owner bob` |
| 10E | Neo4j document graph in graph-service (2027-01-01); `graph-status`, `graph-rebuild`; deletes clean Neo4j first. Organisation names match in any word order and when OCR splits them. See `docs/graph.md` |
| 11A | Family ontology (2027-01-01): 18 document types with subtypes, family register, person matching, people (code + name) in Neo4j, organisation kinds and short names, one shared login. See `docs/ontology.md` |
| Verified live (2027-01-01) | 5 of 5 test files COMPLETED and in the graph. Types all right, one subtype wrong (`policy` instead of `member_card`). Insurance PDF: each page linked to the right person. Doctor, HR and ID data stayed out of Neo4j. `graph/expand` itself not yet called live |

## 6. TO-DO, in order

### A. Operations console (before query-api; temporary)
**Status 2027-01-02: in Git (`3ddef96`) and in use on the PC.** Upload, live view and restart were used on live AWS. Not tried live yet: pause, terminate, delete from the page.
Start: `.\scripts\console.ps1`. Guide: `docs/console.md`. Code: `scripts/console/`, plus `document_view()` in `shared/cleandocs_shared/graph_store.py`. No Render deploy needed.
Still to do: try pause, terminate and delete once.

A page that runs **only on Rajat's PC** (it uses the admin AWS login and can delete everything, so it is never put on the internet).
| # | Requirement |
|---|---|
| A1 | Upload one file, several files or a ZIP (allowed extensions only) |
| A2 | Readiness before a run: all 16 Render services, every AWS part, Neo4j. Wakes sleeping services |
| A3 | Live progress of every step, per file and overall: waiting, waking, running, completed, skipped, failed, retried, paused, stopped, restarted, terminated |
| A4 | Every stage is a circle. Click it: what is happening now, and the result when it is done |
| A5 | Controls: pause and resume the pipeline, stop a file, terminate a run, restart failed files |
| A6 | Delete several documents or everything, everywhere: S3, vectors, Neo4j, tables |
| A7 | The 5 most recent ingestions at the top |
| A8 | Databricks-like fonts and layout, not a default template |

Do not poll Render in the background: 16 services share 750 free hours a month, and every health check keeps them awake.

### A2. Approvals and email (live since 2027-01-02)
**Status: Deployed 2027-01-02. Live test with one bad scan (33% confidence): asked by email, declined from the email link, restarted in the console, asked again, approved, COMPLETED.** Not tried live yet: a failed step, no answer in time. Guide: `docs/approvals.md`.
- New Lambda `cleandocs-review` (`workers/review/`), HTTP API `cleandocs-review` (one path, throttled) for the links, rules in `shared/cleandocs_shared/review.py`, new states in `workflows/asl.py`.
- Three switches, all off by default, stored in `cleandocs-registry` (`SETTINGS#NOTIFY`), changed in the console under Approvals. No Render deploy needed.
- Email goes through SES, not SNS: SNS can only send plain text. The SES account is in the sandbox, so every address must be confirmed once.
- To do: test a file without any text (the question after a failed step).
- Limit: the other files of a ZIP are indexed only after every question of that ZIP is answered.

### B. Phase 11B + 11C: facts from education and medical documents, with table reading
- Needs from Rajat: 2-3 marksheets or certificates and 2-3 medical reports (at least one scan or photo), and a yes to the higher Textract price per page.
- Claude first looks up the current Textract table price and shows an estimate. Nothing is switched on before the yes.
- Compare Nova Micro with Nova Lite on the samples (wrong subtype and a misspelt name were seen with Micro).
- Output `processed/documents/<id>/facts.json`: each value with page and chunk. Marks, test values and diagnoses never go to Neo4j.

### C. Phase 11D + 11E
- 11D: forms for invoice, tax, property, vehicle, insurance, employment, resume; assets and reference numbers (hashed) in the graph; `ISSUED_BY`, `STUDIED_AT`, `WORKED_AT`.
- 11E: graph search by person, organisation, kind, asset; whole-document fallback; rank rare organisations higher; limit results per document.

### D. query-api (RAG chatbot), on hold until A to C are done
One shared family login (long password + second factor + automatic sign-out). Vector search first with metadata filters (`about`, `doc_type`, `doc_subtype`, `year`), graph only for
questions about people, organisations or several documents, then re-rank, answer with citations. No medical advice: show value, printed range and source page.
Test on 2027-01-01: plain vector search already found both university papers, but ranked the cheque 4th for "which bank do I use"; the `doc_type` filter fixes that.

### Small items
| Item | Notes |
|---|---|
| Insurance test file | its chunk metadata lacks person P3 until it is uploaded again (the graph is right) |
| Account id and KB id | still visible in `render.yaml`, `build_render_yaml.py`, `cleandocs-core.yaml`; make the repo private if possible |
| `scripts/deploy-render.ps1` | never run against Render; Claude deploys through the Render connector |
| `SERVICE_AUTH_SECRET` | it was pasted in a chat on 2027-01-02: change it in Render (`cleandocs-auth`), redeploy the 16 services, then run `deploy-orchestration.ps1` with the new value |
| AWS connector | `aws-api-mcp-server` is being retired; move to the AWS MCP Server at some point |

### Decisions log
| Date | Decision |
|---|---|
| 2026-11-22 | Nova Micro for labels; description not added to chunk text; no separate deletion IAM user |
| 2027-01-01 | No deletion service: deleting is an admin task under Rajat's own AWS user; originals in `raw/` stay protected from all services |
| 2027-01-01 | Neo4j holds family members by code **and** name. Nobody else's name, no numbers, dates of birth, amounts, marks, results or text |
| 2027-01-01 | Family-wide access with one login. `owner` is only "who uploaded" |
| 2027-01-01 | Only people on the register are linked. Unclear subject: link nobody, list it in `family-review` |
| 2027-01-01 | Console before query-api |
| 2027-01-02 | A failed or badly read file may wait for a person (email or console). No answer in time counts as declined. Nobody is asked about the optional steps (labels, entities, graph); the report names them |

## 7. Known limitations and ENHANCEMENTS (decided "not now", revisit with the query-api)
1. **Scanned tables**: OCR returns flat lines. Textract table analysis (AnalyzeDocument TABLES) would keep rows/cells (e.g. grade cards,
   bank statements). Costs more per page; needs a higher `TEXTRACT_MONTHLY_PAGE_CAP`.
2. **Row-aware chunking for scanned tables** once (1) exists.
3. **Watermarks**: repeated background words (e.g. "Utech" ~40 times on one certificate) pollute text. Cheap fix: drop short lines that repeat >=5 times per page.
4. **Parent-child retrieval** (small chunks to match, parent section as context): option A switch the KB to hierarchical chunking (full re-index), option B keep our chunks and store section text in S3 for the chatbot.
5. **Handwriting**: plain text detection only; untested - test with a real sample.
6. **Images inside Word/PDF**: not OCR'd. 7. **Formats**: `.pptx`, `.html`, `.md` not accepted; old `.doc` recognised but not processed.
8. **OCR confidence** hides local damage (a grade card scored 96 with two damaged rows).
9. Organisations are read from the first 6,000 characters only; family members from the whole text. 10. Replay tool stops at INDEX_READY. 11. Metadata-service language/doc-type rules are weak for Hindi (enrichment helps).
12. Sidecar size (1,500 B) and S3 Vectors 2 KB filterable limit not tested at the maximum against real S3 Vectors.
13. `has_pii` from the LLM is unreliable (a certificate with a name was marked false): never use it to protect data. 14. Neo4j Aura Free pauses after 3 idle days and is deleted after about 30 days paused; `graph-rebuild -Apply -Fresh` restores it from S3.

## 8. Operating facts (this deployment)
| Thing | Value (account <ACCOUNT_ID>, eu-west-1) |
|---|---|
| Bucket | `cleandocs-<ACCOUNT_ID>-eu-west-1` |
| Tables | `cleandocs-registry`, `document-ingest-trail` |
| Knowledge Base / data source | `<KB_ID>` / `<DS_ID>` (always readable with `.\scripts\show-config.ps1`) |
| Vector bucket / index | `cleandocs-vectors-<ACCOUNT_ID>` / `cleandocs-index` (Titan v2, 1024-dim, cosine) |
| State machines | `cleandocs-ingestion`, `cleandocs-file`; Lambda `cleandocs-dispatcher` |
| Stacks | `cleandocs-core`, `cleandocs-orchestration` |
| Render | Blueprint `cleandocs`; env groups `cleandocs-auth`, `cleandocs-aws-ingest|processing|indexing`, `cleandocs-neo4j` (graph-service only), `cleandocs-config` |
| Costs to watch | Textract (cap 300 pages/month), Bedrock embeddings + Nova Micro (cap 1,000 docs/month), S3 Vectors, Step Functions, Secrets Manager (EventBridge connection), CloudWatch logs |

The repo is public: it shows the account id, bucket, KB id and admin user name, but **no secrets**. Make it private if you can.

## 9. Working agreement (how Claude and Rajat work)
Plan is reviewed with Rajat before a phase is applied; approval between phases; no surprise AWS spend; ask for any value Claude cannot find.
Windows + PowerShell + VS Code + `uv`; Claude saves files to `E:\dev\docindex`; Rajat pushes to Git (Claude pushes only when asked).
Deletes are always previewed first. Before deleting test files, their backup copies are checked by SHA-256. Simple English, short steps, one thing to do at a time.

**Which service to deploy after a change**
| Changed | Deploy |
|---|---|
| `people.py`, `ontology.py` | enrichment, graph |
| `graph_privacy.py`, `graph_store.py` | graph |
| `registry.py`, `config.py`, `pipeline.py`, `utils.py` and the other shared files | all 16 |
| one `services/<name>-service/` | that service |
| `cleandocs-core.yaml` | `deploy-infra.ps1` (Rajat) |
| `workflows/`, `workers/`, `review.py` | `deploy-orchestration.ps1` (Rajat, needs the service secret) |

**Commands used most:** `cleandocs.ps1` with `list`, `delete <id> -DryRun`, `delete <id>`, `graph-status`, `graph-rebuild -Apply`, `family-check`, `family-load`, `family-review`; `warm-up.ps1`.

## 10. Where to look next
Open [README.md](README.md) (the handbook index). It links: (a) operator handbook, (b) delete assets from the AWS account, (c) new AWS account setup,
(d) delete documents, (e) deploy to Render and push to Git, plus the reference docs.
