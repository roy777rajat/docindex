"""Neo4j access for the document graph. The `neo4j` driver is imported only when a store is opened.

(:Document)-[:EXTRACTED_FROM]->(:Document)      file -> the ZIP it came from
(:Chunk)-[:PART_OF]->(:Document)
(:Chunk)-[:MENTIONS]->(:Organization|:Person)   one node per organisation or family member, shared by all documents
(:Document)-[:ABOUT {role}]->(:Person)          whom the document concerns
S3 stays the source of truth: the graph can be dropped and rebuilt at any time (scripts/graph_admin.py rebuild).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

CONSTRAINTS = [
    "CREATE CONSTRAINT cleandocs_document IF NOT EXISTS FOR (d:Document) REQUIRE d.document_id IS UNIQUE",
    "CREATE CONSTRAINT cleandocs_chunk IF NOT EXISTS FOR (c:Chunk) REQUIRE c.chunk_key IS UNIQUE",
    "CREATE CONSTRAINT cleandocs_org IF NOT EXISTS FOR (o:Organization) REQUIRE o.org_id IS UNIQUE",
    "CREATE CONSTRAINT cleandocs_person IF NOT EXISTS FOR (p:Person) REQUIRE p.code IS UNIQUE",
    "CREATE INDEX cleandocs_org_norm IF NOT EXISTS FOR (o:Organization) ON (o.norm)",
]
UPSERT_DOCUMENT = """
MERGE (d:Document {document_id: $document_id})
SET d.owner_key = $owner_key, d.ingestion_id = $ingestion_id, d.doc_type = $doc_type, d.language = $language, d.file_kind = $file_kind,
    d.doc_subtype = $doc_subtype, d.year = $year
"""
CLEAR_CHUNKS = "MATCH (c:Chunk)-[:PART_OF]->(:Document {document_id: $document_id}) DETACH DELETE c"
CLEAR_ABOUT = "MATCH (:Document {document_id: $document_id})-[r:ABOUT]->() DELETE r"
LINK_PARENT = """
MATCH (d:Document {document_id: $document_id})
MERGE (p:Document {document_id: $parent_document_id})
ON CREATE SET p.owner_key = $owner_key, p.ingestion_id = $ingestion_id, p.doc_type = 'other', p.file_kind = 'zip'
MERGE (d)-[:EXTRACTED_FROM]->(p)
"""
ADD_CHUNKS = """
MATCH (d:Document {document_id: $document_id})
UNWIND $chunks AS row
CREATE (c:Chunk {chunk_key: row.chunk_key, chunk_id: row.chunk_id, document_id: $document_id,
                 index: row.index, page_start: row.page_start, page_end: row.page_end})
CREATE (c)-[:PART_OF]->(d)
"""
ADD_ORGS = """
UNWIND $organizations AS row
MERGE (o:Organization {org_id: row.org_id})
ON CREATE SET o.name = row.name, o.norm = row.norm
SET o.kind = row.kind
WITH o, row
UNWIND row.chunk_keys AS key
MATCH (c:Chunk {chunk_key: key})
MERGE (c)-[:MENTIONS]->(o)
"""
ADD_PEOPLE = """
UNWIND $people AS row
MERGE (p:Person {code: row.code})
SET p.name = row.name, p.role = row.role
WITH p, row
CALL (p, row) {
  UNWIND row.chunk_keys AS key
  MATCH (c:Chunk {chunk_key: key})
  MERGE (c)-[:MENTIONS]->(p)
}
WITH p, row WHERE row.about_role IS NOT NULL
MATCH (d:Document {document_id: $document_id})
MERGE (d)-[a:ABOUT]->(p)
SET a.role = row.about_role
"""
DROP_ORPHANS = "MATCH (n:Organization|Person) WHERE NOT (n)<-[:MENTIONS|ABOUT]-() DELETE n"
DELETE_DOCUMENTS = """
MATCH (d:Document) WHERE d.document_id IN $ids
OPTIONAL MATCH (c:Chunk)-[:PART_OF]->(d)
DETACH DELETE c, d
"""
COUNTS = """
RETURN COUNT { MATCH (:Document) } AS documents, COUNT { MATCH (:Chunk) } AS chunks, COUNT { MATCH (:Organization) } AS organizations,
       COUNT { MATCH (:Person) } AS people
"""
# From the chunks a vector search found, to chunks of OTHER documents that mention the same organisations.
EXPAND = """
MATCH (s:Chunk) WHERE s.chunk_key IN $seeds
MATCH (s)-[:MENTIONS]->(o:Organization)<-[:MENTIONS]-(c:Chunk)
WHERE NOT c.document_id IN $seed_documents
MATCH (c)-[:PART_OF]->(d:Document)
WITH c, d, collect(DISTINCT o.name) AS shared
RETURN c.document_id AS document_id, c.chunk_id AS chunk_id, c.page_start AS page_start, c.page_end AS page_end,
       d.doc_type AS doc_type, shared AS shared_organizations
ORDER BY size(shared) DESC, document_id, c.index
LIMIT $limit
"""


class GraphStore:
    def __init__(self, driver: Any, database: str = "neo4j") -> None:
        self._driver, self._db, self._ready = driver, database, False

    @classmethod
    def open(cls, uri: str, username: str, password: str, database: str = "neo4j") -> "GraphStore":
        from neo4j import GraphDatabase

        # short limits: the workflow call is cut off at 60 s and a paused Aura instance does not resolve at all
        return cls(GraphDatabase.driver(uri, auth=(username, password), connection_timeout=10, connection_acquisition_timeout=15,
                                        max_transaction_retry_time=10, max_connection_pool_size=2), database)

    def close(self) -> None:
        self._driver.close()

    def verify(self) -> None:
        self._driver.verify_connectivity()

    def _ensure_schema(self, session: Any) -> None:
        if not self._ready:
            for stmt in CONSTRAINTS:
                session.run(stmt).consume()
            self._ready = True

    def upsert(self, doc: Any) -> None:
        """Replace one document's part of the graph in a single transaction (safe to repeat). Takes a GraphDocument only."""
        from .graph_privacy import GraphDocument

        if not isinstance(doc, GraphDocument):
            raise TypeError("the graph accepts GraphDocument objects only")
        p = doc.model_dump()

        def work(tx: Any) -> None:
            steps = [UPSERT_DOCUMENT, CLEAR_CHUNKS, CLEAR_ABOUT] + ([LINK_PARENT] if p["parent_document_id"] else []) + [ADD_CHUNKS, ADD_ORGS, ADD_PEOPLE, DROP_ORPHANS]
            for q in steps:
                tx.run(q, **p).consume()

        with self._driver.session(database=self._db) as s:
            self._ensure_schema(s)
            s.execute_write(work)

    def delete_documents(self, ids: list[str]) -> None:
        def work(tx: Any) -> None:
            tx.run(DELETE_DOCUMENTS, ids=ids).consume()
            tx.run(DROP_ORPHANS).consume()

        with self._driver.session(database=self._db) as s:
            s.execute_write(work)

    def delete_all(self, batch: int = 5000) -> None:
        """Only the labels this project writes; anything else in the database is left alone."""
        with self._driver.session(database=self._db) as s:
            for label in ("Chunk", "Organization", "Person", "Document"):
                while s.execute_write(lambda tx: tx.run(
                        f"MATCH (n:{label}) WITH n LIMIT $batch DETACH DELETE n RETURN count(*) AS n", batch=batch).single()["n"]):
                    pass

    def counts(self) -> dict[str, int]:
        with self._driver.session(database=self._db) as s:
            return dict(s.execute_read(lambda tx: tx.run(COUNTS).single().data()))

    def document_view(self, document_id: str) -> dict[str, Any]:
        """What the graph holds about one document, for the operations console."""
        q = """MATCH (d:Document {document_id: $id})
        RETURN [(d)-[a:ABOUT]->(p:Person) | p.name + ' (' + a.role + ')'] AS about,
               COLLECT { MATCH (d)<-[:PART_OF]-(:Chunk)-[:MENTIONS]->(o:Organization) RETURN DISTINCT o.name + ' (' + o.kind + ')' } AS organisations,
               COLLECT { MATCH (d)<-[:PART_OF]-(:Chunk)-[:MENTIONS]->(p:Person) RETURN DISTINCT p.name } AS people_named,
               COUNT { MATCH (d)<-[:PART_OF]-(:Chunk) } AS chunks"""
        with self._driver.session(database=self._db) as s:
            r = s.execute_read(lambda tx: tx.run(q, id=document_id).single())
            return dict(r.data()) if r else {}

    def expand(self, seeds: list[str], limit: int) -> list[dict[str, Any]]:
        args = {"seeds": seeds, "seed_documents": sorted({k.split("/")[0] for k in seeds}), "limit": limit}
        with self._driver.session(database=self._db) as s:
            return s.execute_read(lambda tx: [r.data() for r in tx.run(EXPAND, **args)])


def load_admin_env(root: Path) -> dict[str, str]:
    """NEO4J_* and GRAPH_HASH_KEY for the PC scripts: environment first, then the git-ignored secrets/neo4j.env."""
    names = ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD", "NEO4J_DATABASE", "GRAPH_HASH_KEY")
    out: dict[str, str] = {}
    f = root / "secrets" / "neo4j.env"
    if f.exists():
        for line in f.read_text(encoding="utf-8-sig").splitlines():
            k, sep, v = line.strip().partition("=")
            if sep and k.strip() in names:
                out[k.strip()] = v.strip().strip('"')
    out.update({n: os.environ[n] for n in names if os.environ.get(n)})
    return out


def open_admin_store(root: Path) -> GraphStore | None:
    """None when Neo4j is not set up on this PC."""
    e = load_admin_env(root)
    if not (e.get("NEO4J_URI") and e.get("NEO4J_PASSWORD")):
        return None
    store = GraphStore.open(e["NEO4J_URI"], e.get("NEO4J_USERNAME", "neo4j"), e["NEO4J_PASSWORD"], e.get("NEO4J_DATABASE", "neo4j"))
    store.verify()
    return store
