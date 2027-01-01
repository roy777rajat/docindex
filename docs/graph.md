# Document graph in Neo4j (phase 10E)

[Back to the handbook index](README.md)

Links documents that name the same organisation or family member, so a later RAG search can follow a hit into related documents.
S3 and DynamoDB stay the source of truth. The graph can be emptied and rebuilt at any time. Vocabulary and rules: [ontology.md](ontology.md).

## What is stored
```
(:Document)-[:EXTRACTED_FROM]->(:Document)     file -> the ZIP it came from
(:Document)-[:ABOUT {role}]->(:Person)         whom the document concerns (student, patient, holder ...)
(:Chunk)-[:PART_OF]->(:Document)
(:Chunk)-[:MENTIONS]->(:Person)                family member named on that page
(:Chunk)-[:MENTIONS]->(:Organization)          organisation named in that text
```
| Node | Properties |
|---|---|
| Document | document id, ingestion id, uploader **hash**, doc type, subtype, year, language, file kind |
| Chunk | chunk id, position, page numbers, document id |
| Person | code, name, family role: **only people on the family register** |
| Organization | name, kind (bank, hospital, school ...), grouping key. Word order, legal suffixes and known short names (`TCS`) do not matter |

## What is never stored
Names of anybody who is not on the register, emails, phone numbers, ID / account / policy numbers, dates of birth, addresses, amounts, marks,
test results, filenames, titles, descriptions, tags or document text. Rules: `shared/cleandocs_shared/graph_privacy.py` (one place, fails closed).

An organisation name is sent only if **all** of these hold:
1. the enrichment model listed it as an organisation **and** returned a usable list of people to check against (both lists stay in S3);
2. it contains a clear organisation word (Ltd, Bank, Insurance, University, Department ...) or is on the known list;
3. it shares no word with any person found in the document, nor with the uploader label;
4. it has no long number, `@` or URL, and really occurs in a chunk (as written, or, for names of three or more words, all words in the same chunk, because OCR can split a name).

Names like "Sharma Traders" or "Gupta Clinic" are left out on purpose: they are usually a person's name.
Limits: a company registered under a person's name ("Asha Example Ltd") passes if the model did not list that person. Only the first 6,000
characters of a document are read for organisations (family members are searched in the whole text).
Add names that are refused but safe with the setting `GRAPH_KNOWN_ORGS` (`Zerodha;Tata Motors`).

## Set up (once)
1. Create `secrets\neo4j.env` (git-ignored). Values are in the file Aura gave you when the database was created:
```
NEO4J_URI=neo4j+s://<id>.databases.neo4j.io
NEO4J_USERNAME=<username from the Aura file>
NEO4J_PASSWORD=<password>
NEO4J_DATABASE=<database from the Aura file, usually neo4j or the instance id>
GRAPH_HASH_KEY=<python -c "import secrets; print(secrets.token_urlsafe(32))">
```
2. Render -> Environment Groups -> create `cleandocs-neo4j`, "Add from .env", paste the same file. Do this **before** the Blueprint sync.
3. Keep `secrets\neo4j.env` on your PC (the delete and rebuild commands read it) and save `GRAPH_HASH_KEY` in your password manager.

## Roll out phases 10C and 10E
```powershell
.\scripts\deploy-infra.ps1                                                                   # adds owner-index to the registry table
uv run --python 3.12 --with "boto3>=1.40" --with "neo4j>=5.20,<6" python scripts\backfill_owner_index.py          # dry run
uv run --python 3.12 --with "boto3>=1.40" --with "neo4j>=5.20,<6" python scripts\backfill_owner_index.py --apply
.\scripts\cleandocs.ps1 list -Owner bob                                                      # proves the index works
git add -A ; git commit -m "Phase 10C/10E: owner index, Neo4j document graph" ; git push
```
Then Render: Blueprint -> Manual Sync, and deploy **all 16** services (`shared/` changed). The workflows are unchanged, so
`deploy-orchestration.ps1` is not needed. Documents uploaded before this need to be deleted and uploaded again to get organisation links.

## Commands
```powershell
.\scripts\cleandocs.ps1 graph-status                  # counts in Neo4j and in the registry
.\scripts\cleandocs.ps1 graph-rebuild                 # dry run
.\scripts\cleandocs.ps1 graph-rebuild -Apply          # write every document again from S3 (no model calls)
.\scripts\cleandocs.ps1 graph-rebuild -Apply -Fresh   # empty the graph first
```
`delete` and `delete-all` clean Neo4j first and stop before deleting anything if Neo4j cannot be reached. Only your admin user can run them:
originals under `raw/` stay protected from all services.

**Aura Free pauses after 3 idle days and is deleted after about 30 days paused.** Resume it in the Aura console. A document processed while it is
paused still completes; its `graph_status` is `FAILED` until you run `graph-rebuild -Apply`. After a deleted database: create a new one,
update both copies of the settings, run `graph-rebuild -Apply -Fresh`.

## For the later RAG search
`POST /api/v1/graph/expand` on graph-service, with the bearer secret:
```json
{"seeds": [{"document_id": "doc_x", "chunk_id": "c0001-ab12cd34"}], "limit": 10}
```
Returns chunks of **other** documents that mention the same organisations, most shared first. There is no owner filter: the whole family sees every
document, so the caller must have logged in first. Read the text of the returned chunks from `kb-source/<document_id>/<chunk_id>.txt`.

`graph_status`: `COMPLETED` (written), `FAILED` (Neo4j not reachable or misconfigured), `NOT_CONFIGURED` (no Neo4j settings), `NOT_IMPLEMENTED` (processed before 10E).
