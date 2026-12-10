"""Shared person-name equivalence for imports and reviewed duplicate discovery."""

import unicodedata
import uuid
from collections import defaultdict
from itertools import chain, combinations

from nameparser import Parser
from sqlalchemy import func, or_
from sqlalchemy.orm import Mapped
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import Session, col, select

from backend.models import (
    Person,
    ProductionMembership,
    ProductionText,
    TextContribution,
    normalize_person_name,
)
from backend.search_normalization import fold_search

_PARSER = Parser()
_MATCHER = _PARSER.matching()
_DASHES = "-\u2010\u2011\u2012\u2013\u2014\u2015"


def person_name_key(name: str) -> str:
    """Ignore case, accents, hyphens and whitespace, preserving other name distinctions."""
    return "".join(
        char
        for char in unicodedata.normalize("NFKD", normalize_person_name(name).casefold())
        if not unicodedata.combining(char) and not char.isspace() and char not in _DASHES
    )


def names_match(left: str, right: str, *, allow_initials: bool = False) -> bool:
    """Match spelling variants; optionally allow omitted or expanded middle initials."""
    if person_name_key(left) == person_name_key(right):
        return True
    if not allow_initials:
        return False
    first, second = _PARSER.parse(left), _PARSER.parse(right)
    if not first.given or not first.family or not second.given or not second.family:
        return False
    for field in ("given", "family", "suffix", "nickname", "maiden"):
        a, b = getattr(first, field), getattr(second, field)
        if bool(a) != bool(b) or (a and person_name_key(a) != person_name_key(b)):
            return False
    a, b = first.middle.split(), second.middle.split()
    if not a or not b:
        return all(len(token.rstrip(".")) == 1 for token in a + b)
    return len(a) == len(b) and _MATCHER.check(left, right).consistent


def person_matches(person: Person, name: str, *, allow_initials: bool = False) -> bool:
    """Compare primary and secondary names using the same rules."""
    return any(
        names_match(known, name, allow_initials=allow_initials) for known in [person.name, *(person.alt_names or [])]
    )


def person_name_filter(session: Session, name: str) -> ColumnElement[bool]:
    """Build a broad SQL pool; Python equivalence rejects search-fold-only similarities."""
    needle = fold_search(
        "".join(char for char in normalize_person_name(name) if not char.isspace() and char not in _DASHES)
    )

    def compact(column: ColumnElement | Mapped) -> ColumnElement:
        compacted = column
        for char in (*_DASHES, " ", "\t", "\n", "\r"):
            compacted = func.replace(compacted, char, "")
        return func.search_fold(compacted)

    aliases = (
        func.json_array_elements_text(col(Person.alt_names)).table_valued("value").render_derived()
        if session.get_bind().dialect.name == "postgresql"
        else func.json_each(col(Person.alt_names)).table_valued("value")
    )
    return or_(
        compact(col(Person.name)) == needle,
        select(1).select_from(aliases).where(compact(aliases.c.value) == needle).exists(),
    )


def find_people_by_name(session: Session, name: str) -> list[Person]:
    """Find all equivalent primary/secondary names without a lossy candidate limit."""
    return [
        person
        for person in session.exec(select(Person).where(person_name_filter(session, name)).order_by(col(Person.id)))
        if person_matches(person, name)
    ]


def person_production_ids(session: Session, person_id: uuid.UUID) -> set[uuid.UUID]:
    """Include both cast credits and authors of a production's text."""
    cast = set(
        session.exec(select(ProductionMembership.production_id).where(ProductionMembership.person_id == person_id))
    )
    texts = set(
        session.exec(
            select(ProductionText.production_id)
            .join(TextContribution, col(TextContribution.text_id) == col(ProductionText.text_id))
            .where(TextContribution.person_id == person_id)
        )
    )
    return cast | texts


def _initial_person_pairs(
    session: Session, people: list[Person], roots: dict[uuid.UUID, uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    initial_keys: dict[uuid.UUID, set[tuple[str, str]]] = defaultdict(set)
    for person in people:
        for name in [person.name, *(person.alt_names or [])]:
            parsed = _PARSER.parse(name)
            if parsed.given and parsed.family:
                initial_keys[person.id].add((person_name_key(parsed.given), person_name_key(parsed.family)))
    by_production: dict[tuple[uuid.UUID, tuple[str, str]], set[uuid.UUID]] = defaultdict(set)
    credits = chain(
        session.exec(select(ProductionMembership.production_id, ProductionMembership.person_id)),
        session.exec(
            select(ProductionText.production_id, TextContribution.person_id).join(
                TextContribution, col(TextContribution.text_id) == col(ProductionText.text_id)
            )
        ),
    )
    for production_id, person_id in credits:
        for key in initial_keys.get(person_id, ()):
            by_production[production_id, key].add(person_id)
    by_id = {person.id: person for person in people}
    pairs: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for identities in by_production.values():
        for left, right in combinations(sorted(identities), 2):
            a, b = roots[left], roots[right]
            if a != b and any(
                person_matches(by_id[left], name, allow_initials=True)
                for name in [by_id[right].name, *(by_id[right].alt_names or [])]
            ):
                pairs[a].add(b)
                pairs[b].add(a)
    return pairs


def duplicate_person_groups(session: Session, people: list[Person]) -> list[set[uuid.UUID]]:
    """Group spelling variants, then add only unambiguous same-production initial pairs."""
    parents = {person.id: person.id for person in people}

    def root(identity: uuid.UUID) -> uuid.UUID:
        while parents[identity] != identity:
            parents[identity] = parents[parents[identity]]
            identity = parents[identity]
        return identity

    def union(left: uuid.UUID, right: uuid.UUID) -> None:
        parents[root(right)] = root(left)

    by_name: dict[str, uuid.UUID] = {}
    for person in people:
        for name in [person.name, *(person.alt_names or [])]:
            key = person_name_key(name)
            previous = by_name.setdefault(key, person.id)
            union(previous, person.id)
    pairs = _initial_person_pairs(session, people, {identity: root(identity) for identity in parents})
    for left, matches in pairs.items():
        if len(matches) == 1:
            right = next(iter(matches))
            if pairs[right] == {left}:
                union(left, right)
    groups: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for identity in parents:
        groups[root(identity)].add(identity)
    return [group for group in groups.values() if len(group) > 1]
