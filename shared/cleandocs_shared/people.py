"""Family register and person matching. Only people on the register ever become Person nodes; nobody is added automatically."""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .ontology import ASSET_KINDS, FAMILY_ROLES

_TITLES = {"mr", "mrs", "ms", "miss", "dr", "shri", "sri", "smt", "prof", "kumari", "master", "late"}


def name_tokens(text: str) -> list[str]:
    """Words made of letters, lower case, titles removed. Combining marks stay with their letter, so Hindi and Bengali names work.
    ';', ':', ',' and '|' become a break, so two neighbouring names in a list are never read as one."""
    out, cur = [], ""
    for ch in unicodedata.normalize("NFC", text) + " ":
        if unicodedata.category(ch)[0] in "LM":
            cur += ch.lower()
            continue
        if cur:
            if cur not in _TITLES:
                out.append(cur)
            cur = ""
        if ch in ",;:|" and out and out[-1] != "|":
            out.append("|")
    return out


def _spelling(s: str) -> tuple[str, ...]:
    return tuple(t for t in name_tokens(s) if t != "|")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Member(_Strict):
    code: str = Field(pattern=r"^P[1-9]\d{0,2}$")
    name: str = Field(min_length=3, max_length=80, pattern=r"^[^\d@/\\:#]+$")
    role: str = Field(pattern=f"^(?:{'|'.join(FAMILY_ROLES)})$")
    also_written: list[str] = Field(default_factory=list, max_length=20)

    def spellings(self) -> set[tuple[str, ...]]:
        return {t for t in map(_spelling, [self.name, *self.also_written]) if t}


class Asset(_Strict):
    code: str = Field(pattern=r"^A[1-9]\d{0,2}$")
    kind: str = Field(pattern=f"^(?:{'|'.join(ASSET_KINDS)})$")
    label: str = Field(min_length=1, max_length=60)
    recognise_by: list[str] = Field(default_factory=list, max_length=20)


class FamilyRegister(_Strict):
    people: list[Member] = Field(default_factory=list, max_length=50)
    assets: list[Asset] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _unambiguous(self) -> "FamilyRegister":
        codes = [x.code for x in [*self.people, *self.assets]]
        if len(codes) != len(set(codes)):
            raise ValueError("a code is used twice")
        seen: dict[tuple[str, ...], str] = {}
        for m in self.people:
            if len(_spelling(m.name)) < 2:
                raise ValueError(f"{m.code}: give first and last name")
            for s in m.spellings():
                if len(s) < 2:
                    raise ValueError(f"{m.code}: 'also_written' needs at least two words; first names are handled automatically")
                if seen.setdefault(s, m.code) != m.code:
                    raise ValueError(f"{m.code} and {seen[s]} share the same spelling, so it cannot tell them apart")
        return self


@dataclass
class PeopleFound:
    mentions: dict[str, list[int]] = field(default_factory=dict)   # code -> positions in `texts`
    about: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)             # names the document is about that are not on the register


def _contains(tokens: list[str], s: tuple[str, ...]) -> bool:
    n = len(s)
    return any(tuple(tokens[i:i + n]) == s for i in range(len(tokens) - n + 1))


def _misspelt(name: str, register: FamilyRegister, hits: dict[str, set[int]], tok: list[list[str]]) -> str | None:
    """The model sometimes copies a name with a wrong letter. Accept that only when the name as the model wrote it is nowhere in the
    text, and exactly one family member whose correct name IS in the text is almost the same."""
    words = _spelling(name)
    if len(words) < 2 or any(set(words) <= set(t) for t in tok):
        return None
    near = {m.code for m in register.people if m.code in hits and any(
        len(s) == len(words) and all(SequenceMatcher(None, a, b).ratio() >= 0.75 for a, b in zip(s, words)) for s in m.spellings())}
    return near.pop() if len(near) == 1 else None


def find_people(register: FamilyRegister, texts: list[str], named: list[str] | None = None, subjects: list[str] | None = None) -> PeopleFound:
    """`named` and `subjects` are the model's lists (everyone / whom the document is about). They only help to find register
    entries whose words really occur in the text; they never add a person."""
    tok = [name_tokens(t) for t in texts]
    by_set = {frozenset(s): m.code for m in register.people for s in m.spellings()}
    hits: dict[str, set[int]] = {}
    for m in register.people:
        for s in m.spellings():
            for i, t in enumerate(tok):
                if _contains(t, s):
                    hits.setdefault(m.code, set()).add(i)
    # forms print surname and first name in separate boxes: trust the model's full name when all its words are on that page
    for n in [*(named or []), *(subjects or [])]:
        words = frozenset(_spelling(n))
        if code := by_set.get(words):
            for i, t in enumerate(tok):
                if words <= set(t):
                    hits.setdefault(code, set()).add(i)
    # a first name alone counts only when that person's full name is in the document and nobody else shares the word
    for m in register.people:
        first = _spelling(m.name)[0]
        if m.code in hits and len(first) > 2 and not any(first in s for o in register.people if o is not m for s in o.spellings()):
            hits[m.code] |= {i for i, t in enumerate(tok) if first in t}
    wanted = [(n, by_set.get(frozenset(_spelling(n))) or _misspelt(n, register, hits, tok)) for n in subjects or []]
    about = {c for _n, c in wanted if c in hits}
    if not subjects and len(hits) == 1:
        about = set(hits)
    order = [m.code for m in register.people]
    return PeopleFound({c: sorted(hits[c]) for c in order if c in hits}, [c for c in order if c in about], [n for n, c in wanted if c is None])
