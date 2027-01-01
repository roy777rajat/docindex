"""graph-service: links documents through the organisations and family members they name, in Neo4j (docs/graph.md, docs/ontology.md).

- POST /api/v1/process (optional workflow branch): reads the chunks, the enrichment result and the family register, keeps only what
  graph_privacy allows, and replaces this document's part of the graph. It never fails a document.
- POST /api/v1/graph/expand: for a later RAG search. Give it the chunks a vector search found and get chunks of other documents
  that mention the same organisations. The family shares all documents, so there is no owner filter: the caller must have logged in.
- Not configured (no NEO4J_URI): the stage is SKIPPED and graph_status is NOT_CONFIGURED.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable

from fastapi import Depends, FastAPI
from pydantic import BaseModel, ConfigDict, Field

from cleandocs_shared import utils
from cleandocs_shared.exceptions import PermanentBusinessFailure, ValidationFailure
from cleandocs_shared.graph_privacy import (DOC_TYPES, ID, GraphChunk, GraphDocument, GraphOrg, GraphPerson, kind_of,
                                            organization_display, organization_in_text, organization_norm, owner_key,
                                            safe_organization, titled_people)
from cleandocs_shared.graph_store import GraphStore
from cleandocs_shared.ontology import about_role, valid_subtype
from cleandocs_shared.people import FamilyRegister, find_people
from cleandocs_shared.models import ExecutionStatus, GraphStatus, ProcessRequest, ProcessResponse
from cleandocs_shared.pipeline import StageDeps, load_document, read_object, require_input, stage_key


def configured(deps: StageDeps) -> bool:
    return bool(deps.settings.neo4j_uri and deps.settings.neo4j_password.get_secret_value())


def store_of(deps: StageDeps) -> GraphStore:
    if deps.graph is None:
        s = deps.settings
        deps.graph = GraphStore.open(s.neo4j_uri, s.neo4j_username, s.neo4j_password.get_secret_value(), s.neo4j_database)
    return deps.graph


def _owner_key(deps: StageDeps, owner: str) -> str:
    try:
        return owner_key(owner, deps.settings.graph_hash_key.get_secret_value())
    except ValueError as exc:
        raise ValidationFailure(str(exc), code="GRAPH_HASH_KEY_MISSING") from exc


def build(deps: StageDeps, doc: dict[str, Any], chunks: list[dict[str, Any]], enrichment: dict[str, Any] | None,
          register: FamilyRegister | None = None) -> tuple[GraphDocument, dict[str, Any]]:
    """Everything that goes to Neo4j is decided here. Returns (graph document, numbers for the audit trail)."""
    did, owner, e = doc["document_id"], utils.doc_owner(doc), enrichment or {}
    okey = _owner_key(deps, owner)
    known = frozenset(organization_norm(x) for x in deps.settings.graph_known_orgs.split(";") if x.strip())
    # without the people list we cannot check a name against it, so no organisation is sent at all
    screened = isinstance(e.get("people"), list)
    candidates = e.get("organizations") or [] if screened else []
    people = list(e.get("people") or []) + [p for c in chunks for p in titled_people(c["text"])]
    found: dict[str, GraphOrg] = {}
    withheld = not_found = 0
    for cand in candidates:
        ok = safe_organization(cand, people, owner, known)
        if not ok:
            withheld += 1
            continue
        name, norm = ok
        hits = [(f"{did}/{c['chunk_id']}", organization_in_text(name, c["text"])) for c in chunks]   # must really occur in the text
        keys = [k for k, how in hits if how == "phrase"] or [k for k, how in hits if how]
        if not keys:
            not_found += 1
            continue
        if norm in found:
            found[norm].chunk_keys = sorted(set(found[norm].chunk_keys) | set(keys))
        else:
            found[norm] = GraphOrg(org_id=hashlib.sha256(f"org|{norm}".encode()).hexdigest()[:32], name=organization_display(name), norm=norm,
                                   kind=kind_of(name), chunk_keys=keys)
    dt, lang, kind = doc.get("doc_type"), doc.get("language"), doc.get("file_kind")
    dtype = dt if dt in DOC_TYPES.split("|") else "other"
    register = register or FamilyRegister()
    who = find_people(register, [c["text"] for c in chunks], e.get("people"), e.get("subjects"))
    family = [GraphPerson(code=m.code, name=m.name, role=m.role, about_role=about_role(dtype) if m.code in who.about else None,
                          chunk_keys=[f"{did}/{chunks[i]['chunk_id']}" for i in who.mentions[m.code]])
              for m in register.people if m.code in who.mentions]
    year = str(doc.get("doc_date") or "")[:4]
    gdoc = GraphDocument(
        document_id=did, ingestion_id=doc["ingestion_id"], parent_document_id=doc.get("parent_document_id"), owner_key=okey,
        doc_type=dtype, doc_subtype=valid_subtype(dtype, doc.get("doc_subtype")),
        year=int(year) if year.isdigit() and 1900 <= int(year) <= 2100 else None, people=family,
        language=lang if isinstance(lang, str) and re.fullmatch(r"[a-z]{2,3}", lang) else None,
        file_kind=kind if isinstance(kind, str) and re.fullmatch(r"[a-z]{2,10}", kind) else None,
        chunks=[GraphChunk(chunk_key=f"{did}/{c['chunk_id']}", chunk_id=c["chunk_id"], index=c["index"],
                           page_start=c.get("page_start"), page_end=c.get("page_end")) for c in chunks],
        organizations=list(found.values()),
    )
    numbers = {"chunks": len(chunks), "organizations": len(found), "organizations_withheld": withheld, "organizations_not_found": not_found,
               "privacy_screened": int(screened), "people": len(family), "about": len(who.about)}
    return gdoc, numbers


def run(deps: StageDeps, req: ProcessRequest) -> ProcessResponse:
    doc, ctx = load_document(deps, req.context)
    reg = deps.registry
    if not configured(deps):
        with deps.audit.execution(ctx) as rec:
            rec.skip("Neo4j is not configured")
            reg.update_document(ctx.document_id, graph_status=GraphStatus.NOT_CONFIGURED.value)
            return ProcessResponse(service_execution_id=rec.service_execution_id, status=ExecutionStatus.SKIPPED,
                                   skipped_reason=rec.skipped_reason, result={"graph_status": GraphStatus.NOT_CONFIGURED.value})
    try:
        with deps.audit.execution(ctx) as rec:
            _raw, env = require_input(deps, stage_key(ctx.document_id, "chunks", "chunks.json"), "chunks")
            enr = read_object(deps, stage_key(ctx.document_id, "metadata", "enrichment.json"))
            gdoc, numbers = build(deps, doc, env["data"]["chunks"], json.loads(enr)["data"] if enr else None, reg.get_family())
            try:
                store_of(deps).upsert(gdoc)
            except Exception as exc:  # noqa: BLE001
                # Not retryable on purpose: a paused Aura instance would otherwise hold the one-file gate for minutes.
                # `graph_admin.py rebuild` fills the gap later. Only the error type is kept, never its text.
                raise PermanentBusinessFailure(f"Neo4j write failed ({type(exc).__name__})", code="GRAPH_UNAVAILABLE") from exc
            reg.update_document(ctx.document_id, graph_status=GraphStatus.COMPLETED.value, graph_organization_count=numbers["organizations"])
            for k, v in numbers.items():
                rec.add_metric(k, v)
            return ProcessResponse(service_execution_id=rec.service_execution_id, status=ExecutionStatus.COMPLETED, metrics=numbers,
                                   result={"graph_status": GraphStatus.COMPLETED.value, **numbers})
    except Exception:
        reg.update_document(ctx.document_id, graph_status=GraphStatus.FAILED.value)   # the document itself is not touched
        raise


class Seed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str = Field(pattern=ID)
    chunk_id: str = Field(pattern=ID)


class ExpandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seeds: list[Seed] = Field(min_length=1, max_length=50)
    limit: int = Field(default=10, ge=1, le=50)


def add_routes(app: FastAPI, deps: StageDeps, auth: Callable[..., None]) -> None:
    @app.post("/api/v1/graph/expand", dependencies=[Depends(auth)])
    def expand(body: ExpandRequest) -> dict[str, Any]:
        if not configured(deps):
            return {"graph_status": GraphStatus.NOT_CONFIGURED.value, "related": []}
        try:
            rows = store_of(deps).expand([f"{s.document_id}/{s.chunk_id}" for s in body.seeds], body.limit)
        except Exception as exc:  # noqa: BLE001
            raise PermanentBusinessFailure(f"Neo4j read failed ({type(exc).__name__})", code="GRAPH_UNAVAILABLE") from exc
        return {"graph_status": "OK", "related": rows}
