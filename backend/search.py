"""Shared public search grammar and filters for catalogs and unified search."""

import re
import shlex
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, case, false, func, or_
from sqlalchemy.orm import Mapped
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, select
from sqlmodel.sql.expression import SelectOfScalar

from backend.models import (
    Organization,
    OrganizationName,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    Text,
    TextContribution,
    TextTitle,
)
from backend.search_normalization import configure_search, contains_search, fold_search  # ruff: ignore[unused-import]
from backend.taxonomy import VOCABULARY, facet_filters

type SearchModel = type[Organization | Production | Person | Text]
MODELS: dict[str, SearchModel] = {
    "organization": Organization,
    "production": Production,
    "person": Person,
    "text": Text,
}
FIELDS = {
    "theatre": "theatre",
    "theater": "theatre",
    "city": "city",
    "ort": "city",
    "country": "country",
    "land": "country",
    "tag": "tag",
    "schlagwort": "tag",
    "genre": "genre",
    "gattung": "genre",
    "language": "language",
    "sprache": "language",
    "kind": "kind",
}


class SearchError(ValueError):
    """Malformed public query; suitable for a user-facing validation message."""


@dataclass(frozen=True)
class SearchQuery:
    """Free terms are ANDed; explicit fields map to existing catalog predicates."""

    terms: tuple[str, ...]
    fields: tuple[tuple[str, str], ...]


def parse_search(query: str) -> SearchQuery:
    """Parse AND terms, quoted phrases and field=value; reject unsupported syntax."""
    if len(query) > 500:
        raise SearchError("Die Suche darf maximal 500 Zeichen enthalten.")
    lexer = shlex.shlex(query, posix=True, punctuation_chars="&")
    lexer.whitespace_split = True
    lexer.commenters = ""
    terms, fields = [], []
    try:
        words = list(lexer)
    except ValueError as error:
        raise SearchError("Anführungszeichen in der Suche bitte schließen.") from error
    for word in words:
        if word == "&":
            continue
        if "=" not in word:
            if not fold_search(word).strip():
                raise SearchError("Ein Suchbegriff enthält keine durchsuchbaren Zeichen.")
            terms.append(word)
            continue
        fields.append(_parse_field(word))
    if len(terms) + len(fields) > 12:
        raise SearchError("Die Suche darf maximal 12 Begriffe oder Filter enthalten.")
    if query.strip() and not (terms or fields):
        raise SearchError("Mindestens einen Suchbegriff oder Filter eingeben.")
    return SearchQuery(tuple(terms), tuple(fields))


def _parse_field(word: str) -> tuple[str, str]:
    key, value = word.split("=", 1)
    value = value.strip()
    if key.lower() not in FIELDS or not value:
        raise SearchError(f"Unbekannter oder leerer Suchfilter: {key}")
    key = FIELDS[key.lower()]
    if key == "kind" and value not in MODELS:
        raise SearchError("kind: organization, production, person oder text verwenden.")
    if key == "tag":
        _tag_codes(value)
    return key, value


def _tag_codes(value: str) -> list[str]:
    codes = [
        code
        for code, label, _, aliases in VOCABULARY
        if value.casefold() in {code.casefold(), label.casefold(), *(alias.casefold() for alias in aliases)}
    ]
    if not codes:
        raise SearchError(f"Unbekanntes Schlagwort: {value}")
    return codes


def catalog_search_params(kind: str, query: str) -> dict[str, list[str]]:
    """Translate supported structured terms to existing URL-bound catalog widgets."""
    parsed = parse_search(query)
    remaining = [shlex.quote(term) for term in parsed.terms]
    params: dict[str, list[str]] = {}
    for key, value in parsed.fields:
        if key == "kind" and MODELS[value] is MODELS[kind]:
            continue
        if key == "theatre" and kind == "production" and "organization_id" not in params:
            params["organization_id"] = [value]
        elif key == "tag" and kind == "production":
            codes = _tag_codes(value)
            facets = {code.split(".", 1)[0] for code in codes}
            if len(facets) == 1 and f"tag_{next(iter(facets))}" not in params:
                params[f"tag_{next(iter(facets))}"] = codes
            else:
                remaining.append(f"{key}={shlex.quote(value)}")
        elif (
            key in {"genre", "language"}
            and kind == "text"
            and ("languages" if key == "language" else key) not in params
        ):
            params["languages" if key == "language" else key] = [value]
        else:
            remaining.append(f"{key}={shlex.quote(value)}")
    if remaining:
        params["q"] = [" ".join(remaining)]
    if kind == "production":
        params["exclude_planned"] = ["false"]
    return params


def _theatre_filter(model: SearchModel, field: str, value: str) -> ColumnElement[bool]:
    column = {
        "theatre": Organization.name,
        "city": Organization.address_locality,
        "country": Organization.address_country,
    }[field]
    condition = contains_search(col(column), value)
    if field == "theatre":
        condition = or_(
            condition,
            col(Organization.id).in_(
                select(OrganizationName.organization_id).where(contains_search(col(OrganizationName.name), value))
            ),
        )
    theatres = select(Organization.id).where(condition)
    if model is Organization:
        return col(Organization.id).in_(theatres)
    productions = select(Production.id).where(col(Production.organization_id).in_(theatres))
    return _production_filter(model, productions)


def _production_filter(model: SearchModel, productions: SelectOfScalar) -> ColumnElement[bool]:
    if model is Production:
        return col(Production.id).in_(productions)
    if model is Organization:
        return col(Organization.id).in_(select(Production.organization_id).where(col(Production.id).in_(productions)))
    if model is Text:
        return col(Text.id).in_(
            select(ProductionText.text_id).where(col(ProductionText.production_id).in_(productions))
        )
    return col(Person.id).in_(
        select(ProductionMembership.person_id).where(col(ProductionMembership.production_id).in_(productions))
    )


def _term_filter(model: SearchModel, term: str) -> ColumnElement[bool]:
    label = col(getattr(model, "title" if model is Text else "name"))
    matches = [contains_search(label, term, fuzzy=True)]
    if model is Text:
        return col(Text.id).in_(
            select(Text.id)
            .where(matches[0])
            .union(
                select(TextTitle.text_id).where(contains_search(col(TextTitle.title), term, fuzzy=True)),
                select(TextContribution.text_id)
                .join(Person, col(Person.id) == col(TextContribution.person_id))
                .where(contains_search(col(Person.name), term, fuzzy=True)),
            )
        )
    if model is Organization:
        matches.extend(
            contains_search(col(column), term)
            for column in (Organization.address_locality, Organization.address_country)
        )
        matches.append(
            col(Organization.id).in_(
                select(OrganizationName.organization_id).where(
                    contains_search(col(OrganizationName.name), term, fuzzy=True)
                )
            )
        )
    if model is Production:
        theatres = select(Organization.id).where(
            or_(
                *(
                    contains_search(col(column), term)
                    for column in (Organization.name, Organization.address_locality, Organization.address_country)
                ),
                col(Organization.id).in_(
                    select(OrganizationName.organization_id).where(
                        contains_search(col(OrganizationName.name), term, fuzzy=True)
                    )
                ),
            )
        )
        return col(Production.id).in_(
            select(Production.id)
            .where(matches[0])
            .union(select(Production.id).where(col(Production.organization_id).in_(theatres)))
        )
    return or_(*matches)


def public_search_filters(model: SearchModel, query: str) -> list[ColumnElement[bool]]:
    """Apply public search without changing conservative import/reconciliation matching."""
    try:
        identity = UUID(query.strip())
    except ValueError:
        pass
    else:
        return [col(model.id) == identity]
    parsed = parse_search(query)
    conditions = [_term_filter(model, term) for term in parsed.terms]
    for key, value in parsed.fields:
        if key == "kind":
            conditions.append(col(model.id).is_not(None) if MODELS[value] is model else false())
        elif key in {"theatre", "city", "country"}:
            conditions.append(_theatre_filter(model, key, value))
        elif key == "tag":
            codes = _tag_codes(value)
            tagged = select(Production.id).where(*facet_filters({"search": codes}))
            conditions.append(_production_filter(model, tagged))
        else:
            conditions.append(_text_filter(model, key, value))
    return conditions


def _text_filter(model: SearchModel, key: str, value: str) -> ColumnElement[bool]:
    if key == "language":
        from backend.entity_management import json_field_filter  # ruff: ignore[import-outside-top-level]

        predicate = json_field_filter(Text, "languages", [value])
    else:
        predicate = col(Text.genre) == value
    texts = select(Text.id).where(predicate)
    if model is Text:
        return col(Text.id).in_(texts)
    if model is Production:
        return col(Production.id).in_(
            select(ProductionText.production_id).where(col(ProductionText.text_id).in_(texts))
        )
    if model is Organization:
        return col(Organization.id).in_(
            select(Production.organization_id)
            .join(ProductionText, col(ProductionText.production_id) == col(Production.id))
            .where(col(ProductionText.text_id).in_(texts))
        )
    return col(Person.id).in_(select(TextContribution.person_id).where(col(TextContribution.text_id).in_(texts)))


def public_search_rank(label: ColumnElement | Mapped, query: str) -> ColumnElement[int]:
    """Prefer exact labels and whole words over substring and typo candidates."""
    terms = [fold_search(term) for term in parse_search(query).terms]
    folded = func.search_fold(label)
    return case(
        (folded == " ".join(terms), 0),
        (and_(True, *(folded.regexp_match(r"(^|\W)" + re.escape(term) + r"(\W|$)") for term in terms)), 1),
        (and_(True, *(folded.contains(term, autoescape=True) for term in terms)), 2),
        else_=3,
    )
