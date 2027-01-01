"""What may leave AWS for the Neo4j graph. Everything here fails closed: when in doubt, the value stays out.

Allowed in the graph: opaque ids (document, chunk, ingestion), a keyed hash of the uploader, doc type, subtype, year and language,
file kind, page numbers, organisations that pass `safe_organization`, and the code, name and role of people on the family register.
Never in the graph: anybody else's name, emails, phone numbers, ID / account / policy numbers, dates of birth, addresses, amounts, marks,
test results, filenames, titles, descriptions, tags, snippets or any document text.
"""
from __future__ import annotations

import hashlib
import hmac
import re

from pydantic import BaseModel, ConfigDict, Field

from .ontology import ABOUT_ROLES, DOC_TYPES as TYPES, FAMILY_ROLES, ORG_ALIASES, ORG_KINDS, SUBTYPES, organization_kind

# A name needs one of these words (or must be a known organisation) to count as an organisation. Words that usually follow the
# proprietor's own name (Traders, Clinic, Stores, Enterprises, Associates, Sons, Chambers) are left out on purpose.
ORG_WORDS = frozenset("""ltd limited inc llc llp plc corp corporation bank insurance assurance university college school institute
hospital ministry department authority board council commission corporation government municipality airlines airways railways
technologies telecom mutual securities exchange tpa laboratory laboratories diagnostics healthcare polytechnic vidyalaya academy municipal
panchayat embassy consulate registrar electricity""".split())
# Well-known names without such a word. Extend with the setting GRAPH_KNOWN_ORGS (names separated by ;).
KNOWN_ORGS = frozenset({"infosys", "tcs", "wipro", "tata consultancy services", "lic", "sbi", "hdfc", "icici", "uidai", "epfo", "nsdl",
                        "tata aig", "bajaj allianz", "star health", "amazon", "google", "microsoft", "flipkart"})
_LEGAL = {"pvt", "private", "ltd", "limited", "inc", "llc", "llp", "plc", "corp", "corporation", "co", "company"}
_FILLER = {"the", "of", "and", "for", "a", "an", "in"}
_TITLED = re.compile(r"\b(?:Dr|Mr|Mrs|Ms|Shri|Smt|Prof)\.?\s+([A-Z][\w'-]+(?:[ \t]+[A-Z][\w'-]+){0,3})")
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


def _tokens(s: str) -> list[str]:
    return [t.lower() for t in _WORD.findall(s)]


def titled_people(text: str) -> list[str]:
    """Names introduced by a title (Mr, Dr, Smt ...), as a second source besides the LLM's list."""
    return [m.group(1) for m in _TITLED.finditer(text)]


def organization_norm(name: str) -> str:
    """Grouping key: lower case, no punctuation, no legal suffix. 'HDFC Bank Ltd.' and 'HDFC BANK LIMITED' are the same."""
    toks = [t for t in _tokens(name) if t != "the"]
    while len(toks) > 1 and toks[-1] in _LEGAL:
        toks.pop()
    return " ".join(toks)


def organization_key(name: str) -> str:
    """Word order does not matter: 'University of Technology, West Bengal' = 'West Bengal University of Technology'.
    Short names count as the full name: 'TCS' = 'Tata Consultancy Services Ltd'."""
    norm = organization_norm(name)
    if norm in ORG_ALIASES:
        norm = organization_norm(ORG_ALIASES[norm][0])
    return " ".join(sorted({t for t in norm.split() if t not in _FILLER}))


def organization_display(name: str) -> str:
    norm = organization_norm(name)
    return ORG_ALIASES[norm][0] if norm in ORG_ALIASES else name


def kind_of(name: str) -> str:
    return organization_kind(organization_norm(name), _tokens(name))


def organization_in_text(name: str, text: str) -> str | None:
    """'phrase' when the name occurs as written, 'words' when a longer name was split up by OCR (3+ distinct words, all there)."""
    words = [re.escape(w) for w in name.split()]
    if re.search(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", text, re.I):
        return "phrase"
    key = {t for t in _tokens(name) if t not in _FILLER | _LEGAL}
    return "words" if len(key) >= 3 and key <= set(_tokens(text)) else None


def safe_organization(name: str, people: list[str], owner: str, known: frozenset[str] = frozenset()) -> tuple[str, str] | None:
    """(display name, grouping key) when the name is clearly an organisation and contains no part of a person's name; else None."""
    name = re.sub(r"\s+", " ", str(name)).strip(" .,;:-")
    if not 2 <= len(name) <= 80 or re.search(r"\d{3,}|[@/\\:#]", name):
        return None
    toks, norm = _tokens(name), organization_norm(name)
    if not norm:
        return None
    if norm in KNOWN_ORGS or norm in known or norm in ORG_ALIASES:
        return name, organization_key(name) or norm
    if not set(toks) & ORG_WORDS:
        return None
    if not [t for t in toks if t not in ORG_WORDS | _LEGAL | _FILLER]:   # "The Bank", "Insurance Company Ltd"
        return None
    personal = {t for p in people for t in _tokens(p) if len(t) > 1 and t not in _FILLER}
    if owner.upper() != "ADMIN":
        personal |= {t for t in _tokens(owner) if len(t) > 2}
    if personal & set(toks):
        return None
    return name, organization_key(name)


def owner_key(owner: str, hash_key: str) -> str:
    """Keyed hash of the owner label. Without the key nobody can turn it back into (or guess) the label."""
    if len(hash_key) < 32:
        raise ValueError("GRAPH_HASH_KEY must be at least 32 characters")
    return hmac.new(hash_key.encode(), f"owner|{owner}".encode(), hashlib.sha256).hexdigest()[:32]


# ---- the only shapes the store accepts; unknown fields are refused ----
ID = r"^[A-Za-z0-9_-]{1,80}$"
DOC_TYPES = "|".join(TYPES)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GraphChunk(_Strict):
    chunk_key: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}/[A-Za-z0-9_-]{1,80}$")
    chunk_id: str = Field(pattern=ID)
    index: int = Field(ge=0)
    page_start: int | None = None
    page_end: int | None = None


class GraphOrg(_Strict):
    org_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    name: str = Field(max_length=80, pattern=r"^[^@/\\:#]+$")
    norm: str = Field(max_length=80)
    kind: str = Field(pattern=f"^(?:{'|'.join(ORG_KINDS)})$")
    chunk_keys: list[str] = Field(min_length=1)


class GraphPerson(_Strict):
    """Built from the family register only, never from text found in a document."""

    code: str = Field(pattern=r"^P[1-9]\d{0,2}$")
    name: str = Field(max_length=80, pattern=r"^[^\d@/\\:#]+$")
    role: str = Field(pattern=f"^(?:{'|'.join(FAMILY_ROLES)})$")
    about_role: str | None = Field(default=None, pattern=f"^(?:holder|{'|'.join(sorted(set(ABOUT_ROLES.values())))})$")
    chunk_keys: list[str]


class GraphDocument(_Strict):
    document_id: str = Field(pattern=ID)
    ingestion_id: str = Field(pattern=ID)
    parent_document_id: str | None = Field(default=None, pattern=ID)
    owner_key: str = Field(pattern=r"^[0-9a-f]{32}$")
    doc_type: str = Field(pattern=f"^(?:{DOC_TYPES})$")
    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}$")
    file_kind: str | None = Field(default=None, pattern=r"^[a-z]{2,10}$")
    chunks: list[GraphChunk]
    organizations: list[GraphOrg]
    people: list[GraphPerson] = Field(default_factory=list)
    doc_subtype: str | None = Field(default=None, pattern=f"^(?:{'|'.join(sorted(SUBTYPES))})$")
    year: int | None = Field(default=None, ge=1900, le=2100)
