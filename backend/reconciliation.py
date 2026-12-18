"""Review-first reconciliation. Proposals never create or change domain entities."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import unicodedata
import uuid
from collections.abc import Collection, Sequence
from contextlib import nullcontext
from difflib import SequenceMatcher
from itertools import batched
from operator import itemgetter
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import Boolean, Integer, String, Uuid, and_, cast, func, literal, or_, tuple_, union_all, values
from sqlalchemy import case as sql_case
from sqlalchemy import column as sql_column
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import CTE
from sqlmodel import Session, SQLModel, col, select
from sqlmodel.sql.expression import Select, SelectOfScalar

from backend.config import ENTITY_LABELS, ENTITY_MODELS, LINK_IDENTITY_FIELDS, canonical_role, credit_role
from backend.data_quality import QUALITY_FIELDS
from backend.date_precision import DatePrecision, date_interval, intervals_overlap, parse_date
from backend.models import (
    Award,
    EntityRedirect,
    EntitySource,
    EntityType,
    LibraryEntry,
    LibraryVisit,
    MergeUndo,
    Organization,
    OrganizationFollow,
    OrganizationName,
    OrganizationSeasonCheck,
    OrganizationVenue,
    Outing,
    Performance,
    Person,
    PlaylistItem,
    Production,
    ProductionMembership,
    ProductionText,
    ReconciliationCase,
    Source,
    SourceRecord,
    Text,
    TextContribution,
    TextLineage,
    TextTitle,
    Venue,
    normalize_character_name,
)
from backend.people import (
    duplicate_person_groups,
    names_match,
    person_matches,
    person_name_filter,
    person_production_ids,
)
from backend.search_normalization import configure_search, contains_search, fold_search, manual_search
from backend.taxonomy import prepare_production_merge
from backend.text_identity import duplicate_text_groups, text_title_key, text_title_keys
from backend.user_management import get_session
from backend.writes import (  # ruff: ignore[unused-import] -- compatibility exports
    EntityWriter,
    SourceObservation,
    audit_event,
    entity_snapshot,
    record_source,
    resolve_id,
    revalidate,
)

type Entity = Organization | Person | Production | Text | Award
EMPTY = (None, "", [], {})
LOG = logging.getLogger(__name__)
MENTION_OPERATION = "description_mention"
TEXT_BLOCK_LIMIT = 80
TEXT_CANDIDATE_LIMIT = 400


def normalize(value: str) -> str:
    """Normalize names without deleting non-Latin letters or significant words."""
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.sub(r"[^\w\s]", " ", value).split())


def canonical_url(value: str) -> str:
    """Remove fragments and normalize scheme/host; preserve meaningful URL queries."""
    parts = urlsplit(value.strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(f"Invalid source URL: {value!r}")
    return urlunsplit(("https", parts.netloc.casefold(), parts.path.rstrip("/"), parts.query, ""))


def stable_digest(value: object) -> str:
    """Hash JSON-compatible values independent of key order."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def union_values(left: list, right: list) -> list:
    """Combine lists in order without duplicates, including unhashable items."""
    return list({stable_digest(value): value for value in [*left, *right]}.values())


def _kind(value: EntityType | str) -> EntityType:
    return EntityType(value)


def _get(session: Session, kind: EntityType, entity_id: uuid.UUID | str) -> Entity:
    entity = session.get(ENTITY_MODELS[kind], resolve_id(session, kind, entity_id), with_for_update=True)
    if entity is None:
        raise ValueError(f"{kind}: record no longer exists")
    return entity


def _entity_search_statement(
    session: Session,
    kind: EntityType,
    query: str,
    *,
    limit: int | None,
    offset: int,
    filters: Sequence[ColumnElement[bool]] = (),
) -> SelectOfScalar[Entity]:
    model = ENTITY_MODELS[kind]
    label = getattr(model, "title" if kind == EntityType.TEXT else "name")
    stmt = select(model).where(*filters)
    if query.strip():
        query = query.strip()
        configure_search(session, query)
        try:
            entity_id = uuid.UUID(query)
        except ValueError:
            fields = (
                (col(Organization.address_locality), col(Organization.address_country))
                if kind == EntityType.ORGANIZATION
                else ()
            )
            match, rank = manual_search(
                model,
                label,
                query,
                fields=fields,
                aliases=col(TextTitle.title)
                if kind == EntityType.TEXT
                else col(OrganizationName.name)
                if kind == EntityType.ORGANIZATION
                else None,
                alias_id=col(TextTitle.text_id)
                if kind == EntityType.TEXT
                else col(OrganizationName.organization_id)
                if kind == EntityType.ORGANIZATION
                else None,
                filters=filters,
            )
            return stmt.where(match).order_by(rank, label, col(model.id)).offset(offset).limit(limit)
        else:
            stmt = stmt.where(model.id == resolve_id(session, kind, entity_id))
    return stmt.order_by(label, col(model.id)).offset(offset).limit(limit)


def search_entities(kind: EntityType | str, query: str = "", *, limit: int = 50, offset: int = 0) -> list[dict]:
    """Search by name/title or UUID, returning IDs to disambiguate namesakes."""
    with get_session() as session:
        stmt = _entity_search_statement(session, _kind(kind), query, limit=limit, offset=offset)
        return [entity_snapshot(row) for row in session.exec(stmt).all()]


def count_people_for_merge(query: str, filters: Sequence[ColumnElement[bool]] = ()) -> int:
    """Count all matching people using the same filter as the paged table."""
    with get_session() as session:
        stmt = _entity_search_statement(session, EntityType.PERSON, query, limit=None, offset=0, filters=filters)
        return session.exec(select(func.count()).select_from(stmt.order_by(None).offset(None).subquery())).one()


def search_people_for_merge(
    query: str = "", *, limit: int | None = 100, offset: int = 0, filters: Sequence[ColumnElement[bool]] = ()
) -> list[dict]:
    """Fetch people and production/theatre context in two queries; None loads all people."""
    with get_session() as session:
        stmt = _entity_search_statement(session, EntityType.PERSON, query, limit=limit, offset=offset, filters=filters)
        people = [entity_snapshot(row) for row in session.exec(stmt).all()]
        if not people:
            return []
        by_id = {uuid.UUID(person["id"]): person for person in people}
        for person in people:
            person["productions"] = []
        page = stmt.with_only_columns(col(Person.id)).cte("people_page")
        involvement = (
            select(ProductionMembership.person_id, ProductionMembership.production_id)
            .join(page, page.c.id == col(ProductionMembership.person_id))
            .union(
                select(TextContribution.person_id, ProductionText.production_id)
                .join(ProductionText, col(ProductionText.text_id) == col(TextContribution.text_id))
                .join(page, page.c.id == col(TextContribution.person_id))
            )
            .subquery()
        )
        credits = session.exec(
            select(involvement.c.person_id, Production.name, Organization.name, Organization.address_locality)
            .join(Production, col(Production.id) == involvement.c.production_id)
            .outerjoin(Organization, col(Organization.id) == col(Production.organization_id))
            .distinct()
            .order_by(Production.name, Organization.name, col(Organization.address_locality))
        ).all()
        for person_id, production, theatre, city in credits:
            location = f"{theatre} ({city})" if theatre and city else theatre or "Theater nicht hinterlegt"
            by_id[person_id]["productions"].append(f"{production} · {location}")
    return people


def _source_matches(session: Session, kind: EntityType, source_id: uuid.UUID, context: dict) -> set[uuid.UUID]:
    keys = []
    if context.get("external_id"):
        keys.append(EntitySource.external_id == context["external_id"])
    if context.get("external_url"):
        url = context["external_url"]
        keys.append(col(EntitySource.external_url).in_([url, url + "/"]))
    matches = set()
    if keys:
        matches.update(
            session.exec(
                select(EntitySource.entity_id).where(
                    EntitySource.source_id == source_id, EntitySource.entity_type == kind, or_(*keys)
                )
            ).all()
        )
    record_filters = []
    if context.get("record_key"):
        record_filters.append(SourceRecord.record_key == context["record_key"])
    if context.get("external_id"):
        record_filters.append(SourceRecord.external_id == context["external_id"])
    if context.get("external_url"):
        record_filters.append(SourceRecord.external_url == context["external_url"])
    if record_filters:
        matches.update(
            session.exec(
                select(SourceRecord.entity_id).where(
                    SourceRecord.source_id == source_id,
                    SourceRecord.entity_type == kind,
                    or_(*record_filters),
                )
            ).all()
        )
    return {resolve_id(session, kind, value) for value in matches}


def _person_names(session: Session, production_id: uuid.UUID, role: str | None) -> set[str]:
    rows = session.exec(
        select(Person.name, ProductionMembership.role_name)
        .join(ProductionMembership, col(ProductionMembership.person_id) == col(Person.id))
        .where(ProductionMembership.production_id == production_id)
    ).all()
    return {normalize(name) for name, raw_role in rows if canonical_role(raw_role) == role}


def _authors(session: Session, text_id: uuid.UUID) -> set[str]:
    rows = session.exec(
        select(Person.name, TextContribution.role)
        .join(TextContribution, col(TextContribution.person_id) == col(Person.id))
        .where(TextContribution.text_id == text_id)
    ).all()
    return {normalize(name) for name, role in rows if canonical_role(role) == "author"}


def _candidate_evidence(
    session: Session,
    row: Entity,
    incoming: dict,
    context: dict,
    related_names: dict[uuid.UUID, dict[str | None, set[str]]] | None = None,
    related_title_keys: dict[uuid.UUID, set[str]] | None = None,
) -> tuple[list[str], list[str], bool]:
    evidence, conflicts = [], []
    strong = False
    title = incoming.get("title" if isinstance(row, Text) else "name", "")
    exact = normalize(title) == normalize(getattr(row, "title" if isinstance(row, Text) else "name"))
    if exact:
        evidence.append("Exakter normalisierter Titel/Name")
    if isinstance(row, Production):
        extra, conflicts, strong = _production_evidence(session, row, incoming, context, exact, related_names)
        evidence.extend(extra)
    elif isinstance(row, Text):
        keys = (related_title_keys or {}).get(row.id, {text_title_key(row.title)})
        if not exact and text_title_key(title) in keys:
            evidence.append("Exakter normalisierter Titel in Aliastiteln")
            exact = True
        authors = {normalize(name) for name in context.get("authors", [])}
        existing_authors = (
            _authors(session, row.id) if related_names is None else related_names.get(row.id, {}).get("author", set())
        )
        if authors and existing_authors:
            if authors == existing_authors:
                evidence.append("Gleiche Autoren")
                strong = exact
            else:
                conflicts.append("Abweichende Autoren")
    elif isinstance(row, Person):
        conflicts.extend(
            f"Abweichend: {field}"
            for field in ("born", "died")
            if incoming.get(field)
            and getattr(row, field)
            and not _dates_overlap(
                incoming[field],
                incoming.get(f"{field}_precision"),
                getattr(row, field),
                getattr(row, f"{field}_precision"),
            )
        )
    elif isinstance(row, Organization):
        conflicts.extend(
            f"Abweichend: {field}"
            for field in ("address_locality", "address_country")
            if incoming.get(field)
            and getattr(row, field)
            and normalize(incoming[field]) != normalize(getattr(row, field))
        )
        if (
            incoming.get("url")
            and row.url
            and urlsplit(incoming["url"]).netloc.casefold() == urlsplit(row.url).netloc.casefold()
        ):
            evidence.append("Gleiche Website")
            strong = exact
    return evidence, conflicts, strong


def _production_evidence(
    session: Session,
    row: Production,
    incoming: dict,
    context: dict,
    exact: bool,
    related_names: dict[uuid.UUID, dict[str | None, set[str]]] | None = None,
) -> tuple[list[str], list[str], bool]:
    evidence, conflicts = [], []
    organization_id = incoming.get("organization_id")
    same_org = bool(organization_id and str(row.organization_id) == str(organization_id))
    if same_org:
        evidence.append("Gleiche Organisation")
    elif organization_id and row.organization_id:
        conflicts.append("Andere Organisation")
    directors = {normalize(n) for n in context.get("directors", [])}
    existing_directors = (
        _person_names(session, row.id, "director")
        if related_names is None
        else related_names.get(row.id, {}).get("director", set())
    )
    same_directors = bool(directors and existing_directors and directors == existing_directors)
    if same_directors:
        evidence.append("Gleiche Regie")
    elif directors and existing_directors:
        conflicts.append("Abweichende Regie")
    for role, names in context.get("personnel", {}).items():
        canonical = canonical_role(role)
        existing = (
            _person_names(session, row.id, canonical)
            if related_names is None
            else related_names.get(row.id, {}).get(canonical, set())
        )
        overlap = {normalize(n) for n in names} & existing
        if overlap:
            evidence.append(f"{role}: {', '.join(sorted(overlap))}")
    _premiere_evidence(row, incoming, evidence, conflicts)
    return evidence, conflicts, exact and same_org and same_directors


def _premiere_evidence(row: Production, incoming: dict, evidence: list[str], conflicts: list[str]) -> None:
    premiere = incoming.get("premiere")
    if premiere and row.premiere:
        if _dates_overlap(premiere, incoming.get("premiere_precision"), row.premiere, row.premiere_precision):
            evidence.append("Gleiche Premiere")
        else:
            conflicts.append("Abweichende Premiere")


def _dates_overlap(left: object, left_precision: object, right: object, right_precision: object) -> bool:
    left_date, left_inferred = parse_date(left)
    right_date, right_inferred = parse_date(right)
    return intervals_overlap(
        date_interval(left_date, DatePrecision(left_precision or left_inferred)),
        date_interval(right_date, DatePrecision(right_precision or right_inferred)),
    )


def _candidate_name_filters(session: Session, kind: EntityType, title: str) -> list[ColumnElement[bool]]:
    model = ENTITY_MODELS[kind]
    label = getattr(model, "title" if kind == EntityType.TEXT else "name")
    tokens = sorted(normalize(title).split(), key=len, reverse=True)[:3]
    filters = [
        contains_search(label, token) if kind == EntityType.PERSON else label.icontains(token, autoescape=True)
        for token in tokens
    ]
    if kind == EntityType.PERSON:
        filters.append(person_name_filter(session, title))
    elif kind == EntityType.ORGANIZATION:
        filters.extend(
            col(Organization.id).in_(
                select(OrganizationName.organization_id).where(contains_search(col(OrganizationName.name), token))
            )
            for token in tokens
        )
    return filters


def _candidate_name_similarity(
    session: Session,
    row: Entity,
    title: str,
    context: dict,
    related_title_keys: dict[uuid.UUID, set[str]] | None = None,
) -> tuple[float, str | None]:
    name = getattr(row, "title" if isinstance(row, Text) else "name")
    similarity = SequenceMatcher(None, normalize(title), normalize(name)).ratio()
    if isinstance(row, Text) and text_title_key(title) in (related_title_keys or {}).get(row.id, set()):
        similarity = 1.0
    if isinstance(row, Person):
        if person_matches(row, title):
            return 1.0, "Gleicher Name ohne Akzente, Bindestriche und Leerzeichen oder bekannter Zweitname"
        if (
            context.get("production_ids")
            and person_matches(row, title, allow_initials=True)
            and set(context["production_ids"]) & person_production_ids(session, row.id)
        ):
            return max(similarity, 0.95), "Passende mittlere Initialen in derselben Produktion"
    return similarity, None


def _limited_text_block(statement: SelectOfScalar[Text], record_index: int, priority: int, block: str) -> Select:
    limited = (
        statement.with_only_columns(
            literal(record_index).label("record_index"),
            col(Text.id).label("candidate_id"),
            literal(priority).label("block_priority"),
            literal(block).label("block_name"),
        )
        .distinct()
        .order_by(col(Text.id))
        .limit(TEXT_BLOCK_LIMIT)
        .subquery()
    )
    return select(
        limited.c.record_index,
        limited.c.candidate_id,
        limited.c.block_priority,
        limited.c.block_name,
    )


def _matching_author_ids(session: Session, contexts: Sequence[dict]) -> list[set[uuid.UUID]]:
    requested = [
        {normalize(name) for name in context.get("authors", []) if name and name.strip()} for context in contexts
    ]
    needles = set().union(*requested)
    if not needles:
        return [set() for _ in contexts]
    rows = session.exec(select(Person.id, Person.name).where(func.lower(col(Person.name)).in_(needles))).all()
    by_normalized: dict[str, set[uuid.UUID]] = {}
    for person_id, name in rows:
        by_normalized.setdefault(normalize(name), set()).add(person_id)
    return [set().union(*(by_normalized.get(name, set()) for name in names)) for names in requested]


def _text_candidate_statement(
    records: Sequence[dict],
    contexts: Sequence[dict],
    author_ids: Sequence[set[uuid.UUID]],
    *,
    fuzzy: bool = False,
) -> Select[Text, int]:
    """Generate bounded, independently ranked title/alias/author/token blocks."""
    branches = []
    for index, (record, _context) in enumerate(zip(records, contexts, strict=True)):
        title = record.get("title", "")
        if not title:
            raise ValueError("A name/title is required for matching")
        normalized_title = normalize(title)
        alias_match = col(TextTitle.normalized) == normalized_title
        exact_title = col(Text.title) == title
        title_tokens = sorted(normalize(title).split(), key=len, reverse=True)[:4]
        primary_token_matches = [col(Text.title).icontains(token, autoescape=True) for token in title_tokens]
        alias_token_matches = [col(TextTitle.title).icontains(token, autoescape=True) for token in title_tokens]
        branches.extend(
            [
                _limited_text_block(select(Text).where(exact_title), index, 0, "primary_exact"),
                _limited_text_block(
                    select(Text).join(TextTitle, col(TextTitle.text_id) == col(Text.id)).where(alias_match),
                    index,
                    0,
                    "normalized_alias",
                ),
            ]
        )
        if author_ids[index]:
            author_match = col(TextContribution.person_id).in_(author_ids[index])
            base = select(Text).join(TextContribution, col(TextContribution.text_id) == col(Text.id))
            branches.append(
                _limited_text_block(
                    base.join(TextTitle, col(TextTitle.text_id) == col(Text.id)).where(author_match, alias_match),
                    index,
                    0,
                    "author_title",
                )
            )
            branches.extend(
                _limited_text_block(base.where(author_match, token_match), index, 1, "author_token")
                for token_match in primary_token_matches[:1]
            )
        branches.extend(
            _limited_text_block(select(Text).where(token_match), index, 2, "primary_token")
            for token_match in primary_token_matches
        )
        branches.extend(
            _limited_text_block(
                select(Text).join(TextTitle, col(TextTitle.text_id) == col(Text.id)).where(token_match),
                index,
                3,
                "alias_token",
            )
            for token_match in alias_token_matches
        )
        if fuzzy:
            branches.extend(
                _limited_text_block(
                    select(Text).where(contains_search(col(Text.title), token, fuzzy=True)),
                    index,
                    4,
                    "fuzzy_primary",
                )
                for token in title_tokens
            )
    blocks = union_all(*branches).subquery("text_candidate_blocks")
    return (
        select(Text, blocks.c.record_index)
        .join(blocks, col(Text.id) == blocks.c.candidate_id)
        .order_by(blocks.c.record_index, blocks.c.block_priority, col(Text.title), col(Text.id))
    )


def _candidates(  # ruff: ignore[complex-structure]
    session: Session,
    kind: EntityType,
    incoming: dict,
    context: dict,
    source_id: uuid.UUID | None,
    *,
    candidate_rows: Sequence[Entity] | None = None,
    related_names: dict[uuid.UUID, dict[str | None, set[str]]] | None = None,
    related_title_keys: dict[uuid.UUID, set[str]] | None = None,
    manual_discovery: bool = False,
) -> list[dict]:
    model = ENTITY_MODELS[kind]
    label = getattr(model, "title" if kind == EntityType.TEXT else "name")
    title = incoming.get("title" if kind == EntityType.TEXT else "name", "")
    if not title:
        raise ValueError("A name/title is required for matching")
    linked = _source_matches(session, kind, source_id, context) if source_id else set()
    rows: list[Entity]
    if candidate_rows is None:
        if kind == EntityType.TEXT:
            author_ids = _matching_author_ids(session, [context])
            rows_by_id = {
                row.id: row
                for row, _index in session.exec(
                    _text_candidate_statement(
                        [incoming],
                        [context],
                        author_ids,
                        fuzzy=manual_discovery and session.get_bind().dialect.name == "postgresql",
                    )
                ).all()
            }
            text_rows: list[Entity] = []
            text_rows.extend(list(rows_by_id.values())[:TEXT_CANDIDATE_LIMIT])
            rows = text_rows
        else:
            stmt = select(model)
            # Query a bounded candidate pool. Missing organization must never enable automatic production matching.
            organization_id = incoming.get("organization_id")
            if kind == EntityType.PRODUCTION and organization_id:
                stmt = stmt.where(Production.organization_id == uuid.UUID(str(organization_id)))
            names = [title, *context.get("organization_names", [])] if kind == EntityType.ORGANIZATION else [title]
            filters = [item for name in names for item in _candidate_name_filters(session, kind, name)]
            ordering = []
            if kind == EntityType.ORGANIZATION:
                folded = [fold_search(name) for name in names]
                exact_aliases = select(OrganizationName.organization_id).where(
                    func.search_fold(col(OrganizationName.name)).in_(folded)
                )
                ordering.append(
                    sql_case(
                        (
                            or_(
                                func.search_fold(col(Organization.name)).in_(folded),
                                col(Organization.id).in_(exact_aliases),
                            ),
                            0,
                        ),
                        else_=1,
                    )
                )
            if manual_discovery and session.get_bind().dialect.name == "postgresql":
                if filters:
                    ordering.append(sql_case((or_(*filters), 0), else_=1))
                filters.extend(
                    contains_search(label, token, fuzzy=True)
                    for token in sorted(normalize(title).split(), key=len, reverse=True)[:3]
                )
            if linked:
                filters.append(col(model.id).in_(linked))
            if filters:
                stmt = stmt.where(or_(*filters))
            rows = list(session.exec(stmt.order_by(*ordering, label, col(model.id)).limit(200)).all())
        # Source identities must not disappear behind the name-search limit or organization filter.
        known_ids = {row.id for row in rows}
        rows.extend(_get(session, kind, identity) for identity in linked - known_ids)
    else:
        rows = list(candidate_rows)
    if kind == EntityType.TEXT and related_names is None:
        related_names = _discovery_related_names(session, kind, {row.id for row in rows})
    if kind == EntityType.TEXT and related_title_keys is None:
        related_title_keys = text_title_keys(session, [row for row in rows if isinstance(row, Text)])
    organization_names: dict[uuid.UUID, list[str]] = {}
    if kind == EntityType.ORGANIZATION and rows:
        for org_id, name in session.exec(
            select(OrganizationName.organization_id, OrganizationName.name).where(
                col(OrganizationName.organization_id).in_([row.id for row in rows])
            )
        ):
            organization_names.setdefault(org_id, []).append(name)
    results: list[dict[str, Any]] = []
    for row in rows:
        name = getattr(row, "title" if kind == EntityType.TEXT else "name")
        similarity, name_evidence = _candidate_name_similarity(session, row, title, context, related_title_keys)
        if isinstance(row, Organization):
            for incoming_name in [title, *context.get("organization_names", [])]:
                for candidate_name in [row.name, *organization_names.get(row.id, [])]:
                    score = SequenceMatcher(None, normalize(incoming_name), normalize(candidate_name)).ratio()
                    if score > similarity:
                        similarity = score
                        name_evidence = f"Weiterer Name: {incoming_name} ↔ {candidate_name}"
        if similarity < 0.55 and row.id not in linked:
            continue
        evidence, conflicts, strong = _candidate_evidence(
            session, row, incoming, context, related_names, related_title_keys
        )
        if name_evidence:
            evidence.append(name_evidence)
        if row.id in linked:
            evidence.append("Bereits verknüpfte Quellidentität")
        recommendation = (
            "linked" if row.id in linked and not conflicts else "strong" if strong and not conflicts else "review"
        )
        score_components = {
            "title_similarity": round(similarity * 50, 2),
            "exact_title": 20.0
            if "Exakter normalisierter Titel/Name" in evidence
            or "Exakter normalisierter Titel in Aliastiteln" in evidence
            else 0.0,
            "author_match": 20.0 if "Gleiche Autoren" in evidence else 0.0,
            "supporting_evidence": float(
                5
                * sum(
                    item
                    not in {
                        "Exakter normalisierter Titel/Name",
                        "Exakter normalisierter Titel in Aliastiteln",
                        "Gleiche Autoren",
                    }
                    for item in evidence
                )
            ),
            "source_identity": 30.0 if row.id in linked else 0.0,
            "hard_conflict_penalty": -100.0 * len(conflicts),
        }
        score = round(max(0.0, min(100.0, sum(score_components.values()))), 2)
        results.append(
            {
                "id": str(row.id),
                "label": name,
                "similarity": round(similarity, 4),
                "evidence": evidence,
                "conflicts": conflicts,
                "hard_conflicts": list(conflicts),
                "score": score,
                "score_components": score_components,
                "recommendation": recommendation,
                "record": entity_snapshot(row),
            }
        )
    results.sort(key=lambda c: (c["score"], c["recommendation"] != "review"), reverse=True)
    for index, candidate in enumerate(results):
        next_score = results[index + 1]["score"] if index + 1 < len(results) else 0.0
        candidate["rank"] = index + 1
        candidate["margin"] = round(candidate["score"] - next_score, 2)
        candidate["confidence_band"] = (
            "high"
            if candidate["score"] >= 85 and not candidate["hard_conflicts"]
            else "medium"
            if candidate["score"] >= 55 and not candidate["hard_conflicts"]
            else "low"
        )
        candidate["safe_to_confirm"] = candidate["confidence_band"] == "high" and (
            candidate["recommendation"] == "linked"
            or (candidate["recommendation"] == "strong" and candidate["rank"] == 1 and candidate["margin"] >= 10)
        )
    return results


def find_candidates(
    kind: EntityType | str, incoming: dict, *, context: dict | None = None, source_id: uuid.UUID | None = None
) -> list[dict]:
    """Explain possible matches; even strong recommendations require approval."""
    with get_session() as session:
        return _candidates(session, _kind(kind), incoming, context or {}, source_id)


def find_candidates_in_session(
    session: Session,
    kind: EntityType | str,
    incoming: dict,
    *,
    context: dict | None = None,
    candidate_rows: Sequence[Entity] | None = None,
) -> list[dict]:
    """Reuse candidate matching inside an import's transaction."""
    return _candidates(session, _kind(kind), incoming, context or {}, None, candidate_rows=candidate_rows)


def queue_credit(
    session: Session,
    entity: Text | Production,
    name: str,
    role: str,
    *,
    candidate_ids: list[uuid.UUID] | None = None,
) -> ReconciliationCase:
    """Queue one ambiguous credit without attaching an arbitrary person."""
    kind = EntityType.TEXT if isinstance(entity, Text) else EntityType.PRODUCTION
    key = stable_digest(["credit", kind, str(entity.id), normalize(name), role])
    case = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
    if case is None:
        candidates = (
            [str(person_id) for person_id in candidate_ids]
            if candidate_ids is not None
            else [
                str(person_id)
                for person_id, stored_name in session.exec(select(Person.id, Person.name))
                if normalize(stored_name) == normalize(name)
            ]
        )
        case = ReconciliationCase(
            key=key,
            entity_type=EntityType.PERSON,
            operation="credit",
            incoming={"name": name, "type": [role]},
            context={
                "candidate_ids": candidates,
                "credit_target": {"entity_type": kind.value, "entity_id": str(entity.id), "role": role},
            },
            reason=f"Mehrdeutige Person: {name} · {role} · {entity.title if isinstance(entity, Text) else entity.name}",
        )
        session.add(case)
        session.flush()
    return case


def _split_credit_case(session: Session, case: ReconciliationCase, actor_id: str) -> None:
    if case.target_id is None:
        raise ValueError("Credit target is missing")
    entity = _get(session, case.entity_type, case.target_id)
    if not isinstance(entity, (Text, Production)):
        raise TypeError("Credit target must be a text or production")
    # Legacy lists accumulated names across a whole import; only this record's own credits are evidence.
    own = {
        (normalize(name), role)
        for role in ("author", "translator", "adapter")
        for name in case.incoming.get(f"{role}s", [])
    }
    for name, role in dict.fromkeys(map(tuple, case.context.get("ambiguous_credits", []))):
        if (normalize(name), role) in own:
            queue_credit(session, entity, name, role)
    case.status, case.actor_id = "rejected", actor_id
    case.decision_note = "Durch einzelne Personen-Prüffälle ersetzt; noch keine Credits übernommen."
    case.decided_at = dt.datetime.now(dt.UTC)
    session.add(case)


def split_credit_case(case_id: uuid.UUID | str, *, revision: str, actor_id: str) -> None:
    """Replace a legacy aggregate with individually decidable person credits."""
    with get_session() as session:
        case = session.get(ReconciliationCase, uuid.UUID(str(case_id)), with_for_update=True)
        if case is None or case.status != "pending" or case.operation != "ambiguous_credits":
            raise ValueError("Pending ambiguous credit case required")
        if _preview(session, case, None)["revision"] != revision:
            raise ValueError("Data changed since preview. Refresh and review again.")
        _split_credit_case(session, case, actor_id)
        session.commit()


def split_all_credit_cases(*, actor_id: str) -> int:
    """Split every legacy aggregate at once; attaches no person, so no per-case preview is needed."""
    with get_session() as session:
        cases = session.exec(
            select(ReconciliationCase)
            .where(ReconciliationCase.operation == "ambiguous_credits", ReconciliationCase.status == "pending")
            .with_for_update()
        ).all()
        for case in cases:
            _split_credit_case(session, case, actor_id)
        session.commit()
        return len(cases)


def validate_payload(kind: EntityType, payload: dict, *, complete: bool = False) -> dict:
    """Validate entity fields and return their JSON-compatible representation."""
    model = ENTITY_MODELS[kind]
    protected = QUALITY_FIELDS.intersection(model.model_fields)
    unknown = set(payload) - (set(model.model_fields) - {"id"} - protected)
    if unknown:
        raise ValueError(f"Unknown or protected fields: {', '.join(sorted(unknown))}")
    label = "title" if kind == EntityType.TEXT else "name"
    if (complete or label in payload) and not str(payload.get(label) or "").strip():
        raise ValueError("A non-empty name/title is required")
    # Validation must also run on updates; SQLAlchemy attribute assignment does not validate values.
    data = model.model_validate(
        payload if complete else {"title" if kind == EntityType.TEXT else "name": "validation", **payload}
    )
    clean = data.model_dump(mode="json")
    fields = set(payload)
    for field in getattr(model, "date_fields", ()):
        if field in fields:
            fields.add(f"{field}_precision")
    return {field: clean[field] for field in fields}


def propose_record(
    kind: EntityType | str,
    incoming: dict,
    *,
    source_id: uuid.UUID,
    external_id: str | None = None,
    external_url: str | None = None,
    record_key: str | None = None,
    context: dict | None = None,
    captured_at: dt.datetime | None = None,
    actor_id: str | None = None,
    reason: str = "Quellimport",
    session: Session | None = None,
) -> ReconciliationCase:
    """Queue an idempotent source proposal without creating people, texts or productions.

    Context may contain directors, personnel, authors, dependencies and credits.
    Dependencies reference other approved cases, never implicitly create entities.
    """
    kind = _kind(kind)
    incoming = validate_payload(kind, incoming, complete=True)
    external_url = canonical_url(external_url) if external_url else None
    record_key = record_key or (f"id:{external_id}" if external_id else external_url)
    if not record_key:
        raise ValueError("A stable source ID, URL or record_key is required")
    if captured_at and captured_at.tzinfo is None:
        raise ValueError("captured_at must include a timezone")
    if captured_at:
        captured_at = captured_at.astimezone(dt.UTC)
    context = {**(context or {}), "external_id": external_id, "external_url": external_url, "record_key": record_key}
    key = stable_digest([kind, str(source_id), record_key, incoming, context, captured_at])
    owns_session = session is None
    with get_session() if owns_session else nullcontext(session) as session:
        if session is None:
            raise TypeError("An active reconciliation session is required")
        if session.get(Source, source_id) is None:
            raise ValueError("Source not found")
        existing = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
        if existing:
            return existing
        case = ReconciliationCase(
            key=key,
            entity_type=kind,
            operation="import",
            source_id=source_id,
            record_key=record_key,
            incoming=incoming,
            context=context,
            reason=reason,
            captured_at=captured_at,
            actor_id=actor_id,
        )
        session.add(case)
        if owns_session:
            session.commit()
        else:
            session.flush()
        session.refresh(case)
        return case


def queue_duplicate(
    kind: EntityType | str,
    target_id: uuid.UUID | str,
    duplicate_id: uuid.UUID | str,
    *,
    reason: str,
    actor_id: str | None = None,
    session: Session | None = None,
    candidate: dict | None = None,
) -> ReconciliationCase:
    """Submit an existing duplicate pair manually or programmatically for review."""
    kind = _kind(kind)
    if not reason.strip():
        raise ValueError("A review reason is required")
    owns_session = session is None
    with get_session() if owns_session else nullcontext(session) as session:
        if session is None:
            raise TypeError("An active reconciliation session is required")
        target, duplicate = _get(session, kind, target_id), _get(session, kind, duplicate_id)
        if target.id == duplicate.id:
            raise ValueError("Select two different records")
        key = stable_digest(["duplicate", kind, sorted([str(target.id), str(duplicate.id)])])
        existing = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
        if existing:
            return existing
        case = ReconciliationCase(
            key=key,
            entity_type=kind,
            operation="merge",
            target_id=target.id,
            duplicate_id=duplicate.id,
            reason=reason.strip(),
            actor_id=actor_id,
            context={"candidate_match": candidate} if candidate is not None else {},
            incoming={
                "title" if kind == EntityType.TEXT else "name": getattr(
                    duplicate, "title" if kind == EntityType.TEXT else "name"
                )
            },
        )
        session.add(case)
        if owns_session:
            session.commit()
        else:
            session.flush()
        session.refresh(case)
        return case


def _discovery_inputs(kind: EntityType, records: list[dict]) -> CTE:
    columns = [
        sql_column("record_index", Integer),
        sql_column("has_tokens", Boolean),
        sql_column("token_1", String),
        sql_column("token_2", String),
        sql_column("token_3", String),
        sql_column("organization_id", Uuid(as_uuid=True)),
    ]
    rows = []
    for index, record in enumerate(records):
        title = record.get("title" if kind == EntityType.TEXT else "name", "")
        if not title:
            raise ValueError("A name/title is required for matching")
        tokens = sorted(normalize(title).split(), key=len, reverse=True)[:3]
        tokens = [token.replace("/", "//").replace("%", "/%").replace("_", "/_") for token in tokens]
        organization_id = record.get("organization_id") if kind == EntityType.PRODUCTION else None
        row = (
            index,
            bool(tokens),
            *(tokens + [None] * (3 - len(tokens))),
            uuid.UUID(str(organization_id)) if organization_id else None,
        )
        rows.append(row)
    return values(*columns, name="discovery_inputs").data(rows).cte("discovery_inputs")


def _discovery_related_names(
    session: Session, kind: EntityType, entity_ids: set[uuid.UUID]
) -> dict[uuid.UUID, dict[str | None, set[str]]] | None:
    if kind not in {EntityType.PRODUCTION, EntityType.TEXT}:
        return None
    entity_id, person_id, role = (
        (ProductionMembership.production_id, ProductionMembership.person_id, ProductionMembership.role_name)
        if kind == EntityType.PRODUCTION
        else (TextContribution.text_id, TextContribution.person_id, TextContribution.role)
    )
    names: dict[uuid.UUID, dict[str | None, set[str]]] = {}
    for batch in batched(entity_ids, 500, strict=False):
        rows = session.exec(
            select(entity_id, Person.name, role)
            .join(Person, col(Person.id) == col(person_id))
            .where(col(entity_id).in_(batch))
        ).all()
        for record_id, name, raw_role in rows:
            names.setdefault(record_id, {}).setdefault(canonical_role(raw_role), set()).add(normalize(name))
    return names


def _postgres_candidate_statement(kind: EntityType, records: list[dict]) -> Select[Entity, int]:
    model = ENTITY_MODELS[kind]
    label = getattr(model, "title" if kind == EntityType.TEXT else "name")
    branches = []
    for index, record in enumerate(records):
        title = record.get("title" if kind == EntityType.TEXT else "name", "")
        if not title:
            raise ValueError("A name/title is required for matching")
        stmt = select(literal(index).label("record_index"), col(model.id).label("candidate_id"))
        organization_id = record.get("organization_id")
        if kind == EntityType.PRODUCTION and organization_id:
            stmt = stmt.where(col(Production.organization_id) == uuid.UUID(str(organization_id)))
        tokens = sorted(normalize(title).split(), key=len, reverse=True)[:3]
        filters = [contains_search(label, token, fuzzy=True) for token in tokens]
        exact = [contains_search(label, token) for token in tokens]
        if filters:
            stmt = stmt.where(or_(*filters))
        ordering = [sql_case((or_(*exact), 0), else_=1)] if exact else []
        branches.append(stmt.order_by(*ordering, label, col(model.id)).limit(200))
    candidates = union_all(*branches).subquery("candidate_pools")
    return (
        select(model, candidates.c.record_index)
        .join(candidates, col(model.id) == candidates.c.candidate_id)
        .order_by(candidates.c.record_index, label, col(model.id))
    )


def _sqlite_candidate_statement(kind: EntityType, records: list[dict]) -> Select[Entity, int]:
    model = ENTITY_MODELS[kind]
    label = getattr(model, "title" if kind == EntityType.TEXT else "name")
    record_inputs = _discovery_inputs(kind, records)
    matches = or_(
        ~record_inputs.c.has_tokens,
        *(label.icontains(record_inputs.c[f"token_{index}"], escape="/") for index in range(1, 4)),
    )
    if kind == EntityType.PRODUCTION:
        matches = and_(
            matches,
            or_(
                record_inputs.c.organization_id.is_(None),
                col(Production.organization_id) == record_inputs.c.organization_id,
            ),
        )
    ranked = (
        select(
            record_inputs.c.record_index,
            col(model.id).label("candidate_id"),
            func.row_number()
            .over(partition_by=record_inputs.c.record_index, order_by=(label, col(model.id)))
            .label("candidate_rank"),
        )
        .select_from(record_inputs.join(model, matches))
        .subquery()
    )
    return (
        select(model, ranked.c.record_index)
        .join(ranked, col(model.id) == ranked.c.candidate_id)
        .where(ranked.c.candidate_rank <= 200)
        .order_by(ranked.c.record_index, ranked.c.candidate_rank)
    )


def _batch_duplicate_candidates(
    session: Session, kind: EntityType, records: list[dict]
) -> tuple[
    dict[int, list[Entity]],
    dict[uuid.UUID, dict[str | None, set[str]]] | None,
    dict[uuid.UUID, set[str]] | None,
]:
    record_ids = {uuid.UUID(record["id"]) for record in records}
    seed_names = _discovery_related_names(session, kind, record_ids)
    if kind == EntityType.TEXT:
        contexts = [
            {"authors": sorted((seed_names or {}).get(uuid.UUID(record["id"]), {}).get("author", set()))}
            for record in records
        ]
        stmt = _text_candidate_statement(
            records,
            contexts,
            _matching_author_ids(session, contexts),
            fuzzy=session.get_bind().dialect.name == "postgresql",
        )
    else:
        stmt = (
            _postgres_candidate_statement(kind, records)
            if session.get_bind().dialect.name == "postgresql"
            else _sqlite_candidate_statement(kind, records)
        )
    candidate_rows = {index: [] for index in range(len(records))}
    candidate_entities = session.exec(stmt).all()
    for candidate, index in candidate_entities:
        if all(row.id != candidate.id for row in candidate_rows[index]):
            candidate_rows[index].append(candidate)
    name_field = "title" if kind == EntityType.TEXT else "name"
    all_candidates = list({candidate.id: candidate for rows in candidate_rows.values() for candidate in rows}.values())
    related_titles = (
        text_title_keys(session, [candidate for candidate in all_candidates if isinstance(candidate, Text)])
        if kind == EntityType.TEXT
        else None
    )
    for index, record in enumerate(records):
        title = record.get(name_field, "")
        candidate_rows[index] = [
            candidate
            for candidate in candidate_rows[index]
            if (
                SequenceMatcher(None, normalize(title), normalize(getattr(candidate, name_field))).ratio() >= 0.55
                or (
                    kind == EntityType.TEXT and text_title_key(title) in (related_titles or {}).get(candidate.id, set())
                )
            )
        ]
    candidate_ids = {candidate.id for rows in candidate_rows.values() for candidate in rows}
    candidate_names = _discovery_related_names(session, kind, candidate_ids)
    related_names = {**(seed_names or {}), **(candidate_names or {})}
    return candidate_rows, related_names or None, related_titles


def _duplicate_context(
    session: Session,
    kind: EntityType,
    record_id: uuid.UUID,
    related_names: dict[uuid.UUID, dict[str | None, set[str]]] | None,
) -> dict:
    if kind == EntityType.PRODUCTION:
        return {"directors": sorted((related_names or {}).get(record_id, {}).get("director", set()))}
    if kind == EntityType.TEXT:
        return {
            "authors": sorted(
                _authors(session, record_id)
                if related_names is None
                else related_names.get(record_id, {}).get("author", set())
            )
        }
    if kind == EntityType.PERSON:
        return {"production_ids": person_production_ids(session, record_id)}
    if kind == EntityType.ORGANIZATION:
        return {
            "organization_names": list(
                session.exec(select(OrganizationName.name).where(OrganizationName.organization_id == record_id))
            )
        }
    return {}


def discover_duplicates(kind: EntityType | str, query: str = "", *, limit: int = 50) -> list[dict]:
    """Return bounded, explained duplicate candidates without submitting or merging them."""
    kind = _kind(kind)
    results, seen = [], set()
    with get_session() as session:
        configure_search(session, query or "discovery")
        records = [
            entity_snapshot(row)
            for row in session.exec(_entity_search_statement(session, kind, query, limit=limit, offset=0)).all()
        ]
        batch_size = 5 if kind in {EntityType.PRODUCTION, EntityType.TEXT} else 1
        for start in range(0, len(records), batch_size):
            batch = records[start : start + batch_size]
            if kind in {EntityType.PRODUCTION, EntityType.TEXT}:
                candidate_rows, related_names, related_titles = _batch_duplicate_candidates(session, kind, batch)
            else:
                candidate_rows, related_names, related_titles = {}, None, None
            for index, record in enumerate(batch):
                record_id = uuid.UUID(record["id"])
                context = _duplicate_context(session, kind, record_id, related_names)
                for candidate in _candidates(
                    session,
                    kind,
                    record,
                    context,
                    None,
                    candidate_rows=candidate_rows.get(index),
                    related_names=related_names,
                    related_title_keys=related_titles,
                    manual_discovery=True,
                ):
                    if candidate["id"] == record["id"]:
                        continue
                    pair = tuple(sorted([record["id"], candidate["id"]]))
                    if pair in seen:
                        continue
                    seen.add(pair)
                    results.append({"left": record, "right": candidate})
                    if len(results) >= limit:
                        return results
    return results


def list_cases(
    *,
    status: str = "pending",
    kind: EntityType | str | None = None,
    query: str = "",
    limit: int = 200,
    offset: int = 0,
    exclude_operations: Collection[str] = (),
    exclude_source_ids: Collection[uuid.UUID] = (),
) -> list[dict]:
    """List persistent review cases, including decisions for audit and follow-up."""
    with get_session() as session:
        stmt = select(ReconciliationCase).where(
            ReconciliationCase.status == status, ReconciliationCase.operation != MENTION_OPERATION
        )
        if exclude_operations:
            stmt = stmt.where(col(ReconciliationCase.operation).not_in(list(exclude_operations)))
        if exclude_source_ids:
            stmt = stmt.where(
                or_(
                    col(ReconciliationCase.source_id).is_(None),
                    col(ReconciliationCase.source_id).not_in(list(exclude_source_ids)),
                )
            )
        if kind:
            stmt = stmt.where(ReconciliationCase.entity_type == _kind(kind))
        if query.strip():
            try:
                identity = uuid.UUID(query.strip())
            except ValueError:
                stmt = stmt.where(
                    or_(
                        col(ReconciliationCase.reason).icontains(query.strip(), autoescape=True),
                        cast(col(ReconciliationCase.incoming), String).icontains(query.strip(), autoescape=True),
                    )
                )
            else:
                stmt = stmt.where(ReconciliationCase.id == identity)
        return [
            entity_snapshot(case)
            for case in session.exec(
                stmt.order_by(col(ReconciliationCase.created_at), col(ReconciliationCase.id))
                .offset(offset)
                .limit(limit)
            ).all()
        ]


def _blocked_case_details(session: Session, blocked_ids: Collection[str]) -> list[dict]:
    identifiers, messages = set(), []
    for value in blocked_ids:
        try:
            identifiers.add(uuid.UUID(value))
        except ValueError:
            messages.append(
                {
                    "case_id": None,
                    "entity_type": None,
                    "label": value,
                    "message": value,
                }
            )
    if not identifiers:
        return messages
    cases = {
        str(case.id): case
        for case in session.exec(select(ReconciliationCase).where(col(ReconciliationCase.id).in_(identifiers))).all()
    }
    details = []
    for identifier in sorted(identifiers):
        raw_id = str(identifier)
        case = cases.get(raw_id)
        if case is None:
            details.append(
                {
                    "case_id": raw_id,
                    "entity_type": None,
                    "label": "Unbekannter Prüffall",
                    "message": "Zugehöriger Prüffall wurde gelöscht oder fehlt.",
                }
            )
            continue
        label = case.incoming.get("name") or case.incoming.get("title") or case.reason
        state = {
            "pending": "wartet auf Prüfung",
            "processing": "wird gerade verarbeitet",
            "rejected": "wurde abgelehnt",
            "approved": "ist geprüft, hat aber kein Ziel",
        }.get(case.status, "ist nicht abgeschlossen")
        details.append(
            {
                "case_id": raw_id,
                "entity_type": case.entity_type.value,
                "label": label,
                "message": f"{ENTITY_LABELS.get(case.entity_type.value, case.entity_type.value)} „{label}“ {state}.",
            }
        )
    return [*details, *messages]


def list_mergeable_cases(
    *,
    kind: EntityType | str,
    status: str = "pending",
    query: str = "",
    limit: int = 200,
) -> list[dict]:
    """Return the first approved/reviewable cases whose preview has no blockers."""
    if status != "pending":
        return list_cases(status=status, kind=kind, query=query, limit=limit)
    with get_session() as session:
        stmt = select(ReconciliationCase).where(
            ReconciliationCase.status == status,
            ReconciliationCase.entity_type == _kind(kind),
            ReconciliationCase.operation != MENTION_OPERATION,
            ReconciliationCase.operation != "easy_edit",
        )
        if query.strip():
            try:
                identity = uuid.UUID(query.strip())
            except ValueError:
                stmt = stmt.where(
                    or_(
                        col(ReconciliationCase.reason).icontains(query.strip(), autoescape=True),
                        cast(col(ReconciliationCase.incoming), String).icontains(query.strip(), autoescape=True),
                    )
                )
            else:
                stmt = stmt.where(ReconciliationCase.id == identity)
        cases = session.exec(stmt.order_by(col(ReconciliationCase.created_at), col(ReconciliationCase.id))).all()
        result = []
        for case in cases:
            _, blocked = _dependencies(session, case)
            if blocked:
                continue
            if not _preview(session, case, None)["blocked"]:
                result.append(entity_snapshot(case))
                if len(result) == limit:
                    break
        return result


def count_cases(*, status: str = "pending", kind: EntityType | str | None = None) -> dict[str, int]:
    """Count every review operation in SQL, without loading queue payloads."""
    with get_session() as session:
        stmt = select(ReconciliationCase.entity_type, func.count()).where(
            ReconciliationCase.status == status, ReconciliationCase.operation != MENTION_OPERATION
        )
        if kind is not None:
            stmt = stmt.where(ReconciliationCase.entity_type == _kind(kind))
        return {
            _kind(entity_type).value: count
            for entity_type, count in session.exec(stmt.group_by(ReconciliationCase.entity_type))
        }


def _dependencies(session: Session, case: ReconciliationCase) -> tuple[dict, list[str]]:
    incoming, blocked = dict(case.incoming), []
    for dep in case.context.get("dependencies", []):
        related = session.get(ReconciliationCase, uuid.UUID(dep["case_id"]))
        if related is None or related.status != "approved" or related.target_id is None:
            blocked.append(dep["case_id"])
            continue
        if dep.get("field"):
            field = dep["field"]
            if case.entity_type == EntityType.PRODUCTION and field == "text_id":
                if related.entity_type != EntityType.TEXT:
                    raise ValueError("Dependency type does not match the target field")
                continue
            mapper = sa_inspect(ENTITY_MODELS[case.entity_type], raiseerr=True)
            foreign_key = next(iter(mapper.columns[field].foreign_keys), None)
            if foreign_key is None or foreign_key.column.table.name != ENTITY_MODELS[related.entity_type].__tablename__:
                raise ValueError("Dependency type does not match the target field")
            incoming[field] = str(resolve_id(session, related.entity_type, related.target_id))
    for credit in case.context.get("credits", []):
        related = session.get(ReconciliationCase, uuid.UUID(credit["case_id"]))
        if related is None or related.entity_type != EntityType.PERSON or related.status != "approved":
            blocked.append(credit["case_id"])
    return incoming, sorted(set(blocked))


def _references(session: Session, kind: EntityType, entity_id: uuid.UUID) -> list[tuple[type, str, list]]:
    target_table = sa_inspect(ENTITY_MODELS[kind], raiseerr=True).local_table
    refs = []
    # Inspect all registered domain FKs, including nominations, memberships and text lineage.
    for mapper in sa_inspect(Organization, raiseerr=True).registry.mappers:
        model = mapper.class_
        if model in (LibraryEntry, OrganizationFollow, Outing):  # private; moved by merge_target, never snapshotted
            continue
        for column in mapper.columns:
            if any(fk.column.table is target_table for fk in column.foreign_keys):
                rows = session.exec(select(model).where(getattr(model, column.key) == entity_id)).all()
                refs.append((model, column.key, list(rows)))
    return refs


def _state(session: Session, kind: EntityType, entity: Entity) -> dict:
    refs = {
        f"{model.__tablename__}.{field}": sorted((entity_snapshot(row) for row in rows), key=itemgetter("id"))
        for model, field, rows in _references(session, kind, entity.id)
    }
    sources = session.exec(
        select(EntitySource).where(EntitySource.entity_type == kind, EntitySource.entity_id == entity.id)
    ).all()
    mappings = session.exec(
        select(SourceRecord).where(SourceRecord.entity_type == kind, SourceRecord.entity_id == entity.id)
    ).all()
    return {
        "record": entity_snapshot(entity),
        "references": refs,
        "sources": sorted((entity_snapshot(row) for row in sources), key=itemgetter("id")),
        "source_records": sorted((entity_snapshot(row) for row in mappings), key=itemgetter("id")),
    }


def _library_merge_state(session: Session, kind: EntityType, entity_ids: set[uuid.UUID]) -> dict:
    if kind not in {EntityType.TEXT, EntityType.PRODUCTION}:
        return {}
    column = LibraryEntry.text_id if kind == EntityType.TEXT else LibraryEntry.production_id
    entries = list(session.exec(select(LibraryEntry).where(col(column).in_(entity_ids))).all())
    entry_ids = {entry.id for entry in entries}
    visits = (
        session.exec(select(LibraryVisit).where(col(LibraryVisit.entry_id).in_(entry_ids))).all() if entry_ids else []
    )
    items = (
        session.exec(select(PlaylistItem).where(col(PlaylistItem.entry_id).in_(entry_ids))).all() if entry_ids else []
    )
    return {
        "entries": sorted((entity_snapshot(row) for row in entries), key=itemgetter("id")),
        "visits": sorted((entity_snapshot(row) for row in visits), key=itemgetter("id")),
        "items": sorted((entity_snapshot(row) for row in items), key=itemgetter("id")),
    }


def _merge_undo_state(
    session: Session,
    kind: EntityType,
    states: Sequence[dict],
) -> dict:
    ids = {uuid.UUID(state["record"]["id"]) for state in states}
    redirects = session.exec(
        select(EntityRedirect).where(
            EntityRedirect.entity_type == kind,
            or_(col(EntityRedirect.old_id).in_(ids), col(EntityRedirect.target_id).in_(ids)),
        )
    ).all()
    return {
        "records": states,
        "redirects": sorted((entity_snapshot(row) for row in redirects), key=itemgetter("id")),
        "library": _library_merge_state(session, kind, ids),
    }


def _current_merge_undo_state(session: Session, kind: EntityType, entity_ids: Sequence[str]) -> dict:
    ids = {uuid.UUID(value) for value in entity_ids}
    model = ENTITY_MODELS[kind]
    records = [
        _state(session, kind, entity) for entity in session.exec(select(model).where(col(model.id).in_(ids))).all()
    ]
    records.sort(key=lambda state: state["record"]["id"])
    return _merge_undo_state(session, kind, records)


def _record_merge_undo(
    session: Session,
    kind: EntityType,
    states: Sequence[dict],
    case_ids: Collection[uuid.UUID],
    actor_id: str | None,
) -> MergeUndo:
    before = _merge_undo_state(session, kind, states)
    ids = [state["record"]["id"] for state in states]
    session.flush()
    event = MergeUndo(
        entity_type=kind,
        target_id=uuid.UUID(states[0]["record"]["id"]),
        entity_ids=ids,
        case_ids=[str(value) for value in case_ids],
        before=before,
        after_revision="",
        actor_id=actor_id,
    )
    session.add(event)
    session.flush()
    return event


def _finish_merge_undo(
    session: Session,
    event: MergeUndo,
) -> None:
    after = _current_merge_undo_state(session, event.entity_type, event.entity_ids)
    event.after_revision = stable_digest(after)
    session.add(event)
    session.flush()


def latest_merge_undo(
    kind: EntityType | str,
    target_id: uuid.UUID | str,
) -> dict | None:
    """Return latest not-undone merge token for immediate UI recovery."""
    with get_session() as session:
        event = session.exec(
            select(MergeUndo)
            .where(
                MergeUndo.entity_type == _kind(kind),
                MergeUndo.target_id == uuid.UUID(str(target_id)),
                col(MergeUndo.undone_at).is_(None),
            )
            .order_by(col(MergeUndo.created_at).desc(), col(MergeUndo.id).desc())
            .limit(1)
        ).first()
        if event is None:
            return None
        unchanged = (
            stable_digest(_current_merge_undo_state(session, event.entity_type, event.entity_ids))
            == event.after_revision
        )
        return {
            "id": str(event.id),
            "entity_type": event.entity_type.value,
            "target_id": str(event.target_id),
            "entity_ids": event.entity_ids,
            "created_at": event.created_at.isoformat(),
            "can_undo": unchanged,
        }


def _models_by_table() -> dict[str, type[SQLModel]]:
    return {
        mapper.class_.__tablename__: mapper.class_
        for mapper in sa_inspect(Organization, raiseerr=True).registry.mappers
        if hasattr(mapper.class_, "__tablename__")
    }


def _restore_model_rows(
    writes: EntityWriter,
    model: type[SQLModel],
    current: Sequence[SQLModel],
    snapshots: Sequence[dict],
    *,
    delete_extras: bool = True,
) -> None:
    expected = {str(snapshot["id"]): snapshot for snapshot in snapshots}
    by_id = {str(row.model_dump()["id"]): row for row in current}
    if delete_extras:
        for row_id, row in by_id.items():
            if row_id not in expected:
                writes.record(row, "delete")
                writes.session.delete(row)
        writes.session.flush()
    for row_id, snapshot in expected.items():
        if row := by_id.get(row_id):
            validated = model.model_validate(snapshot)
            writes.track(row)
            for field in model.model_fields:
                setattr(row, field, getattr(validated, field))
            writes.session.add(row)
        else:
            writes.create(model, snapshot)
    writes.session.flush()


def _current_reference_rows(
    session: Session,
    kind: EntityType,
    entity_ids: Collection[uuid.UUID],
) -> dict[str, dict[str, SQLModel]]:
    result: dict[str, dict[str, SQLModel]] = {}
    for entity_id in entity_ids:
        for model, _, rows in _references(session, kind, entity_id):
            bucket = result.setdefault(model.__tablename__, {})
            bucket.update({str(row.model_dump()["id"]): row for row in rows})
    return result


def _undo_case_states(session: Session, case_ids: Collection[str], actor_id: str) -> None:
    for raw_id in case_ids:
        case = session.get(ReconciliationCase, uuid.UUID(raw_id), with_for_update=True)
        if case is None or case.status != "approved":
            continue
        case.status = "rejected"
        case.actor_id = actor_id
        case.decided_at = dt.datetime.now(dt.UTC)
        case.decision_note = "Zusammenführung rückgängig gemacht."
        session.add(case)


def undo_merge_in_session(
    session: Session,
    undo_id: uuid.UUID | str,
    *,
    actor_id: str,
) -> uuid.UUID:
    """Restore one exact merge graph, rejecting any intervening edit."""
    event = session.get(MergeUndo, uuid.UUID(str(undo_id)), with_for_update=True)
    if event is None:
        raise ValueError("Merge undo token does not exist")
    if event.undone_at is not None:
        raise ValueError("This merge has already been undone")
    if stable_digest(_current_merge_undo_state(session, event.entity_type, event.entity_ids)) != event.after_revision:
        raise ValueError("Merge data changed after the merge. Review and correct the records manually.")
    if not actor_id.strip():
        raise ValueError("An actor is required to undo a merge")
    ids = {uuid.UUID(value) for value in event.entity_ids}
    model = ENTITY_MODELS[event.entity_type]
    writes = EntityWriter(session, actor_id)
    before = event.before

    entity_states = before["records"]
    current_entities = session.exec(select(model).where(col(model.id).in_(ids)).with_for_update()).all()
    _restore_model_rows(writes, model, current_entities, [state["record"] for state in entity_states])

    models = _models_by_table()
    original_refs: dict[str, dict[str, dict]] = {}
    for state in entity_states:
        for reference, snapshots in state["references"].items():
            table, _ = reference.split(".", 1)
            original_refs.setdefault(table, {}).update({str(snapshot["id"]): snapshot for snapshot in snapshots})
    current_refs = _current_reference_rows(session, event.entity_type, ids)
    for table, snapshots in original_refs.items():
        _restore_model_rows(
            writes,
            models[table],
            list(current_refs.get(table, {}).values()),
            list(snapshots.values()),
        )
    for table, current in current_refs.items():
        if table not in original_refs:
            _restore_model_rows(writes, models[table], list(current.values()), [])

    current_sources = session.exec(
        select(EntitySource).where(
            EntitySource.entity_type == event.entity_type,
            col(EntitySource.entity_id).in_(ids),
        )
    ).all()
    original_sources = [source for state in entity_states for source in state["sources"]]
    _restore_model_rows(writes, EntitySource, current_sources, original_sources)
    current_source_records = session.exec(
        select(SourceRecord).where(
            SourceRecord.entity_type == event.entity_type,
            col(SourceRecord.entity_id).in_(ids),
        )
    ).all()
    original_source_records = [record for state in entity_states for record in state["source_records"]]
    _restore_model_rows(writes, SourceRecord, current_source_records, original_source_records)

    current_redirects = session.exec(
        select(EntityRedirect).where(
            EntityRedirect.entity_type == event.entity_type,
            or_(col(EntityRedirect.old_id).in_(ids), col(EntityRedirect.target_id).in_(ids)),
        )
    ).all()
    _restore_model_rows(writes, EntityRedirect, current_redirects, before["redirects"])

    library = before.get("library") or {}
    current_library = _library_merge_state(session, event.entity_type, ids)
    current_visits = list(
        session.exec(
            select(LibraryVisit).where(
                col(LibraryVisit.id).in_([uuid.UUID(row["id"]) for row in current_library.get("visits", [])])
            )
        ).all()
    )
    current_items = list(
        session.exec(
            select(PlaylistItem).where(
                col(PlaylistItem.id).in_([uuid.UUID(row["id"]) for row in current_library.get("items", [])])
            )
        ).all()
    )
    _restore_model_rows(writes, LibraryVisit, current_visits, [])
    _restore_model_rows(writes, PlaylistItem, current_items, [])
    current_entries = [
        entry
        for row in current_library.get("entries", [])
        if (entry := session.get(LibraryEntry, uuid.UUID(str(row["id"])))) is not None
    ]
    _restore_model_rows(writes, LibraryEntry, current_entries, library.get("entries", []))

    # Child rows deleted with merged private entries are restored only after their entries.
    _restore_model_rows(writes, LibraryVisit, [], library.get("visits", []), delete_extras=False)
    _restore_model_rows(writes, PlaylistItem, [], library.get("items", []), delete_extras=False)

    _undo_case_states(session, event.case_ids, actor_id)
    event.undone_at = dt.datetime.now(dt.UTC)
    event.undone_by = actor_id
    session.add(event)
    writes.finish()
    return event.target_id


def undo_merge(undo_id: uuid.UUID | str, *, actor_id: str) -> uuid.UUID:
    """Undo one unchanged merge atomically."""
    with get_session() as session:
        target_id = undo_merge_in_session(session, undo_id, actor_id=actor_id)
        session.commit()
        return target_id


def _is_quick_text_merge(preview: dict) -> bool:
    case = preview["case"]
    if case["entity_type"] != EntityType.TEXT.value or case["operation"] != "merge" or preview["blocked"]:
        return False
    if preview.get("assessment_conflicts") or any(
        field.get("conflict", field.get("current") != field.get("incoming")) for field in preview["fields"]
    ):
        return False
    left = preview["target_state"]["record"]
    right = preview["duplicate_state"]["record"]
    if normalize(left.get("title", "")) != normalize(right.get("title", "")):
        return False
    authors = set(preview.get("text_credits", {}).get("author", []))
    duplicate_authors = set(preview.get("duplicate_text_credits", {}).get("author", []))
    return bool(authors) and authors == duplicate_authors


def quick_text_merge_cases(*, limit: int = 30) -> list[dict]:
    """Find a bounded, homogeneous set of exact-title and exact-author text merges."""
    if limit < 1 or limit > 100:
        raise ValueError("Quick merge limit must be between 1 and 100")
    with get_session() as session:
        result = []
        used_ids: set[uuid.UUID] = set()
        cursor: tuple[dt.datetime, uuid.UUID] | None = None
        scanned = 0
        while len(result) < limit and scanned < 2_000:
            filters: list[ColumnElement[bool]] = [
                col(ReconciliationCase.status) == "pending",
                col(ReconciliationCase.entity_type) == EntityType.TEXT,
                col(ReconciliationCase.operation) == "merge",
            ]
            if cursor is not None:
                filters.append(tuple_(ReconciliationCase.created_at, ReconciliationCase.id) > cursor)
            cases = session.exec(
                select(ReconciliationCase)
                .where(*filters)
                .order_by(col(ReconciliationCase.created_at), col(ReconciliationCase.id))
                .limit(100)
            ).all()
            if not cases:
                break
            scanned += len(cases)
            cursor = (cases[-1].created_at, cases[-1].id)
            for case in cases:
                preview = _preview(session, case, None)
                pair = {
                    uuid.UUID(preview["target_id"]),
                    uuid.UUID(preview["duplicate_state"]["record"]["id"]),
                }
                if _is_quick_text_merge(preview) and pair.isdisjoint(used_ids):
                    result.append(
                        {
                            "id": str(case.id),
                            "revision": preview["revision"],
                            "target_id": preview["target_id"],
                            "duplicate_id": preview["duplicate_state"]["record"]["id"],
                            "title": preview["current"]["title"],
                            "authors": preview["text_credits"].get("author", []),
                        }
                    )
                    used_ids.update(pair)
                    if len(result) == limit:
                        break
        return result


def approve_quick_text_merges(
    plans: Sequence[dict],
    *,
    actor_id: str,
) -> list[str]:
    """Apply bounded preflighted exact text merges in one transaction."""
    if not plans or len(plans) > 100:
        raise ValueError("Select between 1 and 100 quick merges")
    with get_session() as session:
        tokens = []
        for plan in plans:
            case = session.get(ReconciliationCase, uuid.UUID(str(plan["id"])), with_for_update=True)
            if case is None or case.status != "pending":
                raise ValueError("A quick-merge case is missing or already decided")
            preview = _preview(session, case, None)
            if preview["revision"] != plan["revision"] or not _is_quick_text_merge(preview):
                raise ValueError("A quick-merge case changed or no longer meets the safe criteria")
            target_id = approve_case_in_session(
                session,
                case.id,
                revision=preview["revision"],
                actor_id=actor_id,
                note="Schnellbestätigung: gleicher Titel, gleiche Autoren, keine Konflikte.",
            )
            token = latest_merge_undo_in_session(session, EntityType.TEXT, target_id)
            if token is None:
                raise ValueError("Merged case did not create an undo token")
            tokens.append(str(token.id))
        session.commit()
        return tokens


def latest_merge_undo_in_session(
    session: Session,
    kind: EntityType | str,
    target_id: uuid.UUID | str,
) -> MergeUndo | None:
    """Session-bound variant used by atomic batch operations."""
    return session.exec(
        select(MergeUndo)
        .where(
            MergeUndo.entity_type == _kind(kind),
            MergeUndo.target_id == uuid.UUID(str(target_id)),
            col(MergeUndo.undone_at).is_(None),
        )
        .order_by(col(MergeUndo.created_at).desc(), col(MergeUndo.id).desc())
        .limit(1)
    ).first()


def undo_merge_batch(undo_ids: Sequence[uuid.UUID | str], *, actor_id: str) -> list[uuid.UUID]:
    """Undo a whole quick-confirm batch; any stale member aborts all members."""
    if not undo_ids or len(undo_ids) > 100:
        raise ValueError("Select between 1 and 100 merge undo tokens")
    with get_session() as session:
        targets = [undo_merge_in_session(session, raw_id, actor_id=actor_id) for raw_id in reversed(undo_ids)]
        session.commit()
        return targets


def _matching_context(session: Session, case: ReconciliationCase) -> dict:
    context = dict(case.context)
    if case.entity_type == EntityType.TEXT:
        context.setdefault("authors", case.incoming.get("authors", []))
    personnel = {}
    for credit in context.get("credits", []):
        related = session.get(ReconciliationCase, uuid.UUID(credit["case_id"]))
        if related and related.status == "approved" and related.target_id:
            person = _get(session, EntityType.PERSON, related.target_id)
            if not isinstance(person, Person):
                raise TypeError("Credit must resolve to a person")
            personnel.setdefault(canonical_role(credit.get("role")), []).append(person.name)
    if personnel:
        context["personnel"] = personnel
        if "director" in personnel:
            context["directors"] = personnel["director"]
        if "author" in personnel:
            context["authors"] = personnel["author"]
    return context


def _preview_pair(
    session: Session,
    case: ReconciliationCase,
    target_id: uuid.UUID | str | None,
) -> tuple[Entity | None, Entity | None]:
    target_id = target_id or case.target_id
    target = _get(session, case.entity_type, target_id) if target_id else None
    duplicate_id = case.duplicate_id
    if case.operation == "merge" and target:
        if case.target_id is None or case.duplicate_id is None:
            raise ValueError("A merge requires two existing records")
        pair = {resolve_id(session, case.entity_type, identity) for identity in (case.target_id, case.duplicate_id)}
        if target.id not in pair:
            raise ValueError("Merge target must be one of the submitted pair")
        if len(pair) != 2:
            raise ValueError("These records have already been merged")
        duplicate_id = next(identity for identity in pair if identity != target.id)
    duplicate = _get(session, case.entity_type, duplicate_id) if duplicate_id else None
    if duplicate and target and duplicate.id == target.id:
        raise ValueError("These records have already been merged")
    return target, duplicate


def _source_conflicts(session: Session, case: ReconciliationCase, target: Entity | None) -> list[str]:
    if not case.source_id:
        return []
    conflicts = []
    linked = _source_matches(session, case.entity_type, case.source_id, case.context)
    if linked and (target is None or linked != {target.id}):
        conflicts.append("Quellidentität gehört zu einem anderen Datensatz; zuerst Duplikate prüfen.")
    if target:
        observations = session.exec(
            select(SourceRecord).where(
                SourceRecord.source_id == case.source_id,
                SourceRecord.entity_type == case.entity_type,
                SourceRecord.entity_id == target.id,
            )
        ).all()
        dates = [record.captured_at.replace(tzinfo=dt.UTC) for record in observations if record.captured_at]
        if dates and (not case.captured_at or case.captured_at.replace(tzinfo=dt.UTC) < max(dates)):
            conflicts.append("Älterer oder undatierter Quellstand; neueren Import nicht überschreiben.")
    return conflicts


def _credit_comparison(session: Session, case: ReconciliationCase, target: Entity | None) -> list[dict]:
    result = []
    for credit in case.context.get("credits", []):
        related = session.get(ReconciliationCase, uuid.UUID(credit["case_id"]))
        name = related.incoming.get("name", "") if related else ""
        role, character = credit_role(credit.get("role")), credit.get("character")
        status = "Person zuerst prüfen"
        if related and related.status == "approved" and related.target_id:
            person = _get(session, EntityType.PERSON, related.target_id)
            if not isinstance(person, Person):
                raise TypeError("Credit must resolve to a person")
            name, status = person.name, "Neu hinzufügen"
            if isinstance(target, (Production, Text)) and any(
                _same_credit(row, role, character) for row in _credit_rows(session, target, person.id)
            ):
                status = "Bereits vorhanden"
        result.append({"Person": name, "Funktion": role, "Figur": character, "Aktion": status})
    return result


def _review_incoming(case: ReconciliationCase, incoming: dict, duplicate: Entity | None) -> dict:
    if duplicate:
        incoming = entity_snapshot(duplicate)
        incoming.pop("id")
    else:
        incoming = {field: value for field, value in incoming.items() if field not in QUALITY_FIELDS}
    if case.operation in {"link_text", "text_lineage"}:
        incoming = {key: value for key, value in incoming.items() if key in Text.model_fields and key != "id"}
        if language := case.incoming.get("language"):
            incoming["languages"] = [language]
    return incoming


def _review_candidates(
    session: Session, case: ReconciliationCase, incoming: dict, duplicate: Entity | None
) -> list[dict]:
    candidates = (
        _candidates(session, case.entity_type, incoming, _matching_context(session, case), case.source_id)
        if not duplicate and (incoming.get("name") or incoming.get("title"))
        else []
    )
    known_ids = {row["id"] for row in candidates}
    for candidate_id in case.context.get("candidate_ids", []):
        candidate = _get(session, case.entity_type, candidate_id)
        if str(candidate.id) not in known_ids:
            candidates.append(
                {
                    "id": str(candidate.id),
                    "label": getattr(candidate, "title" if isinstance(candidate, Text) else "name"),
                    "record": entity_snapshot(candidate),
                    "similarity": SequenceMatcher(
                        None,
                        normalize(incoming.get("title") or incoming.get("name") or ""),
                        normalize(getattr(candidate, "title" if isinstance(candidate, Text) else "name")),
                    ).ratio(),
                    "evidence": ["Vorgeschlagener Datensatz"],
                    "conflicts": [],
                    "recommendation": "review",
                }
            )
            known_ids.add(str(candidate.id))
    proposed = set(case.context.get("candidate_ids", []))
    candidates.sort(key=lambda row: row["id"] not in proposed)
    if case.entity_type == EntityType.TEXT and candidates:
        from backend.texts import family_roots_many  # ruff: ignore[import-outside-top-level]

        ids = {uuid.UUID(row["id"]) for row in candidates}
        roots = family_roots_many(session, ids)
        author_ids = ids | {root.id for family in roots.values() for root in family}
        names: dict[uuid.UUID, set[str]] = {}
        for text_id, name in session.exec(
            select(TextContribution.text_id, Person.name)
            .join(Person, col(TextContribution.person_id) == col(Person.id))
            .where(col(TextContribution.text_id).in_(author_ids), TextContribution.role == "author")
        ):
            names.setdefault(text_id, set()).add(name)
        for row in candidates:
            identity = uuid.UUID(row["id"])
            row["authors"] = sorted(
                set().union(*(names.get(item, set()) for item in {identity, *(r.id for r in roots[identity])}))
            )
    return candidates


def _text_review_credits(session: Session, target: Entity | None) -> dict[str, list[str]]:
    if not isinstance(target, Text):
        return {}
    from backend.texts import family_roots  # ruff: ignore[import-outside-top-level]

    roots = {root.id for root in family_roots(session, target.id)}
    credits: dict[str, list[str]] = {}
    for text_id, role, name in session.exec(
        select(TextContribution.text_id, TextContribution.role, Person.name)
        .join(Person, col(Person.id) == col(TextContribution.person_id))
        .where(col(TextContribution.text_id).in_({target.id, *roots}))
    ):
        if role and (text_id == target.id or (role == "author" and text_id in roots)):
            credits.setdefault(role, []).append(name)
    return {role: sorted(set(names)) for role, names in credits.items()}


def _preview(session: Session, case: ReconciliationCase, target_id: uuid.UUID | str | None) -> dict:
    incoming, blocked = _dependencies(session, case)
    target, duplicate = _preview_pair(session, case, target_id)
    current = entity_snapshot(target) if target else {}
    incoming = _review_incoming(case, incoming, duplicate)
    fields = []
    date_fields = getattr(ENTITY_MODELS[case.entity_type], "date_fields", ())
    for field, value in incoming.items():
        if field in QUALITY_FIELDS:
            continue
        if field.endswith("_precision") and field.removesuffix("_precision") in date_fields:
            continue
        precision_name = f"{field}_precision" if field in date_fields else None
        same_precision = not precision_name or incoming.get(precision_name) == current.get(precision_name)
        if value in EMPTY or (current.get(field) == value and same_precision):
            continue
        old = current.get(field)
        merged = union_values(old or [], value) if isinstance(value, list) else value
        if merged == old and same_precision:
            continue
        fields.append(
            {
                "field": field,
                "current": old,
                "incoming": value,
                "value": merged,
                "selected": old in EMPTY or isinstance(value, list),
                **(
                    {"precision": incoming.get(precision_name), "current_precision": current.get(precision_name)}
                    if precision_name
                    else {}
                ),
            }
        )
    target_state = _state(session, case.entity_type, target) if target else None
    duplicate_state = _state(session, case.entity_type, duplicate) if duplicate else None
    candidates = _review_candidates(session, case, incoming, duplicate)
    credit_target = None
    if credit := case.context.get("credit_target"):
        credit_target = _get(session, _kind(credit["entity_type"]), credit["entity_id"])
    blocked.extend(_source_conflicts(session, case, target))
    credit_targets = []
    for credit in case.context.get("credits", []):
        related = session.get(ReconciliationCase, uuid.UUID(credit["case_id"]))
        if related and related.target_id:
            credit_targets.append(str(resolve_id(session, EntityType.PERSON, related.target_id)))
    assessment_conflicts = []
    assessment_state = None
    assessment_result = None
    if isinstance(target, Organization) and isinstance(duplicate, Organization):
        assessment_conflicts, assessment_result, assessment_state = _organization_quality_preview(
            session, target, duplicate, target_state, duplicate_state
        )
    state = [
        case.id,
        case.status,
        case.context,
        case.incoming,
        incoming,
        blocked,
        credit_targets,
        target_state,
        duplicate_state,
        assessment_state,
        entity_snapshot(credit_target) if credit_target else None,
        [row["record"] for row in candidates],
    ]
    return {
        "case": entity_snapshot(case),
        "current": current,
        "incoming": incoming,
        "fields": fields,
        "blocked": blocked,
        "blocked_details": _blocked_case_details(session, blocked),
        "candidates": candidates,
        "credits": _credit_comparison(session, case, target),
        "revision": stable_digest(state),
        "target_id": str(target.id) if target else None,
        "target_state": target_state,
        "duplicate_state": duplicate_state,
        "assessment_conflicts": assessment_conflicts,
        "assessment_result": assessment_result,
        "sources": _review_sources(session, case, target_state, duplicate_state, credit_target),
        "credit_target": entity_snapshot(credit_target) if credit_target else None,
        "text_credits": _text_review_credits(session, target),
        "duplicate_text_credits": _text_review_credits(session, duplicate),
    }


def _review_source_links(rows: list[dict], sources: dict[uuid.UUID, Source]) -> list[dict]:
    found: dict[uuid.UUID, dict[str, bool]] = {}
    for row in rows:
        urls = found.setdefault(uuid.UUID(str(row["source_id"])), {})
        if url := row.get("external_url") or row.get("url"):
            urls.setdefault(url, row.get("production", False))
    result: list[dict[str, str | None]] = []
    for source_id, urls in found.items():
        source = sources.get(source_id)
        name = source.name if source else "Quelle"
        if urls:
            result.extend(
                {"name": f"{name} · Produktion" if production else name, "url": url} for url, production in urls.items()
            )
        else:
            result.append({"name": name, "url": source.base_url if source else None})
    return result


def _review_sources(
    session: Session,
    case: ReconciliationCase,
    target: dict | None,
    duplicate: dict | None,
    credit_target: Entity | None,
) -> dict[str, list[dict]]:
    def state_rows(state: dict | None) -> list[dict]:
        records = (state or {}).get("source_records", [])
        rows = [*(state or {}).get("sources", []), *records]
        if case.entity_type != EntityType.TEXT:
            return rows
        direct = {row["source_id"] for row in rows if row.get("external_url")}
        # A Theapolis work observation records which production supplied it, even after text deduplication.
        prefix = "work:production:"
        keys = {
            (uuid.UUID(row["source_id"]), f"id:{row['record_key'].removeprefix(prefix)}")
            for row in records
            if row["record_key"].startswith(prefix) and row["source_id"] not in direct
        }
        if keys:
            rows.extend(
                {"source_id": str(source_id), "external_url": url, "production": True}
                for source_id, url in session.exec(
                    select(SourceRecord.source_id, SourceRecord.external_url)
                    .where(
                        SourceRecord.entity_type == EntityType.PRODUCTION,
                        tuple_(col(SourceRecord.source_id), col(SourceRecord.record_key)).in_(keys),
                        col(SourceRecord.external_url).is_not(None),
                    )
                    .order_by(col(SourceRecord.record_key))
                )
            )
        return rows

    incoming = list(case.context.get("publisher_observations", []))
    if case.source_id and not any(row.get("source_id") == str(case.source_id) for row in incoming):
        incoming.append(
            {
                "source_id": str(case.source_id),
                "external_url": case.context.get("external_url") or case.context.get("evidence_url"),
            }
        )
    if credit_target is not None:
        kind = EntityType.TEXT if isinstance(credit_target, Text) else EntityType.PRODUCTION
        incoming.extend(
            entity_snapshot(row)
            for row in session.exec(
                select(EntitySource).where(EntitySource.entity_type == kind, EntitySource.entity_id == credit_target.id)
            )
        )
    left = state_rows(target)
    right = state_rows(duplicate) if duplicate else incoming
    source_ids = {uuid.UUID(str(row["source_id"])) for row in (*left, *right)}
    sources = (
        {source.id: source for source in session.exec(select(Source).where(col(Source.id).in_(source_ids)))}
        if source_ids
        else {}
    )
    return {
        "left": _review_source_links(left, sources),
        "right": _review_source_links(right, sources),
    }


def preview_case(case_id: uuid.UUID | str, *, target_id: uuid.UUID | str | None = None) -> dict:
    """Preview field choices, dependencies and relationship changes with a stale-write token."""
    with get_session() as session:
        case = session.get(ReconciliationCase, uuid.UUID(str(case_id)))
        if case is None:
            raise ValueError("Review case not found")
        if case.operation == MENTION_OPERATION:
            _require_general_case(case)
        return _preview(session, case, target_id)


def _save_source(session: Session, case: ReconciliationCase, entity_id: uuid.UUID) -> None:
    if case.source_id is None:
        return
    if case.record_key is None:
        raise ValueError("Source record key is required")
    save_source_record(
        session,
        kind=case.entity_type,
        source_id=case.source_id,
        record_key=case.record_key,
        entity_id=entity_id,
        incoming=case.incoming,
        context=case.context,
        captured_at=case.captured_at,
    )


def save_source_record(
    session: Session,
    *,
    kind: EntityType,
    source_id: uuid.UUID,
    record_key: str,
    entity_id: uuid.UUID,
    incoming: dict,
    context: dict,
    captured_at: dt.datetime | None,
) -> None:
    """Persist an accepted source observation without requiring a review case."""
    record_source(
        session,
        SourceObservation(
            kind=kind,
            source_id=source_id,
            record_key=record_key,
            entity_id=entity_id,
            payload={"incoming": incoming, "context": context},
            captured_at=captured_at,
            external_id=context.get("external_id"),
            external_url=context.get("external_url"),
        ),
    )


def _archive_source(
    session: Session,
    source: EntitySource,
    target_id: uuid.UUID,
    duplicate_id: uuid.UUID,
    approved_ids: Collection[uuid.UUID] = (),
) -> None:
    provider = session.get(Source, source.source_id)
    scoped_person = (
        provider is not None
        and provider.name == "theapolis.de"
        and source.entity_type == EntityType.PERSON
        and bool(source.external_id)
        and source.external_id.startswith(("directors:", "creators:"))
    )
    identities = _source_matches(
        session,
        source.entity_type,
        source.source_id,
        {
            "external_id": source.external_id,
            "external_url": None if scoped_person else source.external_url,
        },
    )
    allowed = {source.entity_id, target_id, duplicate_id, *approved_ids}
    if identities - allowed:
        raise ValueError("Source identity collision with a third entity; resolve it first")
    keys = []
    if source.external_id:
        keys.append(f"id:{source.external_id}")
    if source.external_url and not scoped_person:
        keys.append(canonical_url(source.external_url))
    if not keys:
        keys.append(f"legacy:{source.id}")
    for key in keys:
        record = session.exec(
            select(SourceRecord).where(
                SourceRecord.source_id == source.source_id,
                SourceRecord.entity_type == source.entity_type,
                SourceRecord.record_key == key,
            )
        ).first()
        if record is None:
            record = SourceRecord(
                source_id=source.source_id,
                entity_type=source.entity_type,
                record_key=key,
                entity_id=target_id,
                external_id=source.external_id,
                external_url=source.external_url,
                payload={"legacy_source": entity_snapshot(source)},
                captured_at=None,
            )
        elif record.entity_id not in allowed:
            raise ValueError("Source identity collision with a third entity; resolve it first")
        archived = record.payload.get("merged_sources", [])
        snapshot = entity_snapshot(source)
        if snapshot not in archived:
            record.payload = {**record.payload, "merged_sources": [*archived, snapshot]}
        record.entity_id = target_id
        session.add(record)


_ORGANIZATION_ASSESSMENTS = {
    "general": (
        "general_verified_at",
        "general_verified_by",
        "general_verification_evidence",
    ),
    "history": (
        "history_from_season",
        "history_through_season",
        "history_verified_at",
        "history_verified_by",
        "history_verification_evidence",
    ),
    "update": ("update_scope", "update_reason", "update_flagged_at", "update_flagged_by"),
}


def _assessment_values(record: SQLModel, fields: tuple[str, ...]) -> tuple:
    return tuple(getattr(record, field) for field in fields)


def _check_values(check: OrganizationSeasonCheck) -> tuple:
    return (check.season_start_year, check.checked_at, check.checked_by, check.evidence)


def _organization_quality_conflicts(session: Session, target: Organization, duplicate: Organization) -> list[dict]:
    conflicts = []
    for block, fields in _ORGANIZATION_ASSESSMENTS.items():
        target_values = _assessment_values(target, fields)
        duplicate_values = _assessment_values(duplicate, fields)
        if (
            all(value is not None for value in target_values)
            and all(value is not None for value in duplicate_values)
            and target_values != duplicate_values
        ):
            conflicts.append(
                {
                    "key": block,
                    "field": f"assessment:{block}",
                    "sources": [str(target.id), str(duplicate.id)],
                }
            )
    target_checks = {
        row.season_start_year: row
        for row in session.exec(
            select(OrganizationSeasonCheck).where(OrganizationSeasonCheck.organization_id == target.id)
        ).all()
    }
    duplicate_checks = {
        row.season_start_year: row
        for row in session.exec(
            select(OrganizationSeasonCheck).where(OrganizationSeasonCheck.organization_id == duplicate.id)
        ).all()
    }
    for year in target_checks.keys() & duplicate_checks.keys():
        left, right = target_checks[year], duplicate_checks[year]
        if _check_values(left) != _check_values(right):
            key = f"season:{year}"
            conflicts.append({"key": key, "field": f"assessment:{key}", "sources": [str(target.id), str(duplicate.id)]})
    return conflicts


def _organization_assessment_values(
    session: Session, target: Organization, duplicate: Organization
) -> tuple[list[dict], dict]:
    conflicts = _organization_quality_conflicts(session, target, duplicate)
    conflict_keys = {item["key"] for item in conflicts}
    sources = (target, duplicate)

    def option(source: Organization, block: str) -> dict:
        record = entity_snapshot(source)
        if block.startswith("season:"):
            year = int(block.split(":", 1)[1])
            check = session.exec(
                select(OrganizationSeasonCheck).where(
                    OrganizationSeasonCheck.organization_id == source.id,
                    OrganizationSeasonCheck.season_start_year == year,
                )
            ).one()
            value = {
                "season_start_year": check.season_start_year,
                "checked_at": check.checked_at.isoformat(),
                "checked_by": check.checked_by,
                "evidence": check.evidence,
            }
        else:
            value = {field: record[field] for field in _ORGANIZATION_ASSESSMENTS[block]}
        return {"entity_id": str(source.id), "value": value}

    assessment_options = {
        conflict["key"]: [option(target, conflict["key"]), option(duplicate, conflict["key"])] for conflict in conflicts
    }
    for conflict in conflicts:
        conflict["options"] = assessment_options[conflict["key"]]
    results = {}
    for block, fields in _ORGANIZATION_ASSESSMENTS.items():
        target_values = _assessment_values(target, fields)
        duplicate_values = _assessment_values(duplicate, fields)
        results[block] = (
            {"conflict": True, "options": assessment_options[block]}
            if block in conflict_keys
            else dict(
                zip(
                    fields,
                    target_values if any(value is not None for value in target_values) else duplicate_values,
                    strict=True,
                )
            )
        )
    checks_by_year: dict[str, dict[str, object]] = {}
    for source in sources:
        checks = session.exec(
            select(OrganizationSeasonCheck).where(OrganizationSeasonCheck.organization_id == source.id)
        ).all()
        for check in checks:
            key = f"season:{check.season_start_year}"
            if key in conflict_keys:
                checks_by_year[key] = {"conflict": True, "options": assessment_options[key]}
            else:
                checks_by_year.setdefault(
                    key,
                    {
                        "season_start_year": check.season_start_year,
                        "checked_at": check.checked_at.isoformat(),
                        "checked_by": check.checked_by,
                        "evidence": check.evidence,
                    },
                )
    return conflicts, {"blocks": results, "season_checks": checks_by_year}


def _organization_quality_preview(
    session: Session,
    target: Organization,
    duplicate: Organization,
    target_state: dict | None,
    duplicate_state: dict | None,
) -> tuple[list[dict], dict, list]:
    conflicts, result = _organization_assessment_values(session, target, duplicate)
    for state, organization in ((target_state, target), (duplicate_state, duplicate)):
        if state is None:
            continue
        record = state["record"]
        for block, assessment_fields in _ORGANIZATION_ASSESSMENTS.items():
            record[f"assessment:{block}"] = (
                {field: record[field] for field in assessment_fields}
                if all(record[field] is not None for field in assessment_fields)
                else None
            )
        for check in session.exec(
            select(OrganizationSeasonCheck).where(OrganizationSeasonCheck.organization_id == organization.id)
        ).all():
            record[f"assessment:season:{check.season_start_year}"] = {
                "season_start_year": check.season_start_year,
                "checked_at": check.checked_at.isoformat(),
                "checked_by": check.checked_by,
                "evidence": check.evidence,
            }
    state = [
        {field: getattr(target, field) for fields in _ORGANIZATION_ASSESSMENTS.values() for field in fields},
        {field: getattr(duplicate, field) for fields in _ORGANIZATION_ASSESSMENTS.values() for field in fields},
        [
            entity_snapshot(row)
            for row in session.exec(
                select(OrganizationSeasonCheck)
                .where(col(OrganizationSeasonCheck.organization_id).in_([target.id, duplicate.id]))
                .order_by(
                    col(OrganizationSeasonCheck.organization_id),
                    col(OrganizationSeasonCheck.season_start_year),
                )
            ).all()
        ],
    ]
    return conflicts, result, state


def _validate_assessment_choices(
    conflicts: list[dict], choices: dict[str, str] | None
) -> tuple[set[str], dict[str, str]]:
    conflict_keys = {item["key"] for item in conflicts}
    choices = choices or {}
    if conflict_keys - choices.keys():
        raise ValueError(
            f"Choose an assessment for every conflict: {', '.join(sorted(conflict_keys - choices.keys()))}"
        )
    if choices.keys() - conflict_keys:
        raise ValueError(f"Assessment choices are not conflicting: {', '.join(sorted(choices.keys() - conflict_keys))}")
    return conflict_keys, choices


def _carry_organization_blocks(
    target: Organization,
    duplicate: Organization,
    conflicts: set[str],
    choices: dict[str, str],
) -> bool:
    changed = False
    for block, fields in _ORGANIZATION_ASSESSMENTS.items():
        target_values = _assessment_values(target, fields)
        duplicate_values = _assessment_values(duplicate, fields)
        if not any(value is not None for value in target_values) and any(
            value is not None for value in duplicate_values
        ):
            for field, value in zip(fields, duplicate_values, strict=True):
                setattr(target, field, value)
            changed = True
        if block in conflicts:
            selected = choices[block]
            if selected not in {str(target.id), str(duplicate.id)}:
                raise ValueError(f"Invalid source for assessment conflict {block}")
            if selected == str(duplicate.id):
                for field, value in zip(fields, duplicate_values, strict=True):
                    setattr(target, field, value)
                changed = True
    return changed


def _merge_organization_season_checks(
    writes: EntityWriter,
    target: Organization,
    duplicate: Organization,
    conflicts: set[str],
    choices: dict[str, str],
) -> None:
    session = writes.session
    checks = session.exec(
        select(OrganizationSeasonCheck).where(OrganizationSeasonCheck.organization_id == duplicate.id)
    ).all()
    target_check_map = {
        row.season_start_year: row
        for row in session.exec(
            select(OrganizationSeasonCheck).where(OrganizationSeasonCheck.organization_id == target.id)
        ).all()
    }
    for check in checks:
        existing = target_check_map.get(check.season_start_year)
        if existing is None:
            check.organization_id = target.id
            session.add(check)
            session.flush()
            writes.record(check, "update")
            continue
        key = f"season:{check.season_start_year}"
        selected = str(choices.get(key, target.id))
        if selected not in {str(target.id), str(duplicate.id)}:
            raise ValueError(f"Invalid source for assessment conflict {key}")
        if selected == str(duplicate.id) and key in conflicts:
            writes.record(existing, "delete")
            session.delete(existing)
            session.flush()
            check.organization_id = target.id
            session.add(check)
            session.flush()
            writes.record(check, "update")
        else:
            writes.record(check, "delete")
            session.delete(check)


def _apply_organization_assessments(
    writes: EntityWriter,
    target: Organization,
    duplicate: Organization,
    choices: dict[str, str] | None,
) -> bool:
    conflict_keys, selected = _validate_assessment_choices(
        _organization_quality_conflicts(writes.session, target, duplicate), choices
    )
    writes.track(target)
    changed = _carry_organization_blocks(target, duplicate, conflict_keys, selected)
    _merge_organization_season_checks(writes, target, duplicate, conflict_keys, selected)
    return changed


def _deduplicate_links(writes: EntityWriter, touched: set[tuple[type, uuid.UUID]]) -> None:
    session = writes.session
    for model, fields in LINK_IDENTITY_FIELDS.items():
        for touched_model, row_id in touched:
            if touched_model != model:
                continue
            row = session.get(model, row_id)
            if row is None:
                continue
            # Only inspect the affected relationship's endpoint pair, not the entire table.
            stmt = select(model)
            for field in fields[:2]:
                stmt = stmt.where(getattr(model, field) == getattr(row, field))
            matches = session.exec(stmt.order_by(col(model.id))).all()
            seen = set()
            for match in matches:
                key = tuple(
                    credit_role(getattr(match, f)) if f in {"role", "role_name"} else getattr(match, f) for f in fields
                )
                if key in seen or (isinstance(match, TextLineage) and match.source_text_id == match.derived_text_id):
                    writes.record(match, "delete")
                    session.delete(match)
                else:
                    seen.add(key)
    session.flush()


def merge_entity(
    writes: EntityWriter,
    kind: EntityType,
    target: Entity,
    duplicate_id: str,
    *,
    approved_ids: Collection[uuid.UUID] = (),
    assessment_choices: dict[str, str] | None = None,
) -> None:
    """Move an approved duplicate's graph and provenance into its survivor."""
    session = writes.session
    duplicate = _get(session, kind, duplicate_id)
    if duplicate.id == target.id:
        raise ValueError("Cannot merge an entity into itself")
    if isinstance(target, Organization) and isinstance(duplicate, Organization):
        _apply_organization_assessments(writes, target, duplicate, assessment_choices)
    _prepare_link_merge(writes, kind, target.id, duplicate.id)
    # Local import: backend.library imports texts, which imports this module.
    from backend import social  # ruff: ignore[import-outside-top-level]
    from backend.library import merge_target  # ruff: ignore[import-outside-top-level]

    merge_target(session, kind.value, duplicate.id, target.id)
    social.merge_target(session, kind.value, duplicate.id, target.id)
    touched = set()
    for model, field, rows in _references(session, kind, duplicate.id):
        for row in rows:
            setattr(row, field, target.id)
            session.add(row)
            touched.add((model, row.id))
    session.flush()
    for model, row_id in touched:
        row = session.get(model, row_id)
        if row is not None:
            writes.record(row, "update")
    _deduplicate_links(writes, touched)
    _merge_provenance(session, kind, target.id, duplicate.id, approved_ids)
    writes.record(duplicate, "delete")
    session.delete(duplicate)
    session.flush()
    if kind == EntityType.PERSON:
        _merge_author_texts(writes, target.id)


def _merge_provenance(
    session: Session,
    kind: EntityType,
    target_id: uuid.UUID,
    duplicate_id: uuid.UUID,
    approved_ids: Collection[uuid.UUID],
) -> None:
    links = session.exec(
        select(EntitySource).where(
            EntitySource.entity_type == kind,
            col(EntitySource.entity_id).in_([target_id, duplicate_id]),
        )
    ).all()
    by_source = {}
    for link in sorted(links, key=lambda row: row.entity_id != target_id):
        _archive_source(session, link, target_id, duplicate_id, approved_ids)
        if link.source_id in by_source:
            session.delete(link)
        else:
            link.entity_id = target_id
            session.add(link)
            by_source[link.source_id] = link
    for record in session.exec(
        select(SourceRecord).where(
            SourceRecord.entity_type == kind,
            SourceRecord.entity_id == duplicate_id,
        )
    ).all():
        record.entity_id = target_id
        session.add(record)
    for redirect in session.exec(
        select(EntityRedirect).where(
            EntityRedirect.entity_type == kind,
            EntityRedirect.target_id == duplicate_id,
        )
    ).all():
        redirect.target_id = target_id
        session.add(redirect)
    session.add(EntityRedirect(entity_type=kind, old_id=duplicate_id, target_id=target_id))


def _merge_author_texts(writes: EntityWriter, person_id: uuid.UUID) -> None:
    """Consolidate compatible texts whose author identities now coincide."""
    session = writes.session
    authored_ids = {
        text_id
        for text_id, role in session.exec(
            select(TextContribution.text_id, TextContribution.role).where(TextContribution.person_id == person_id)
        )
        if canonical_role(role) == "author"
    }
    texts = list(session.exec(select(Text).where(col(Text.id).in_(authored_ids))))
    for ids in duplicate_text_groups(session, texts):
        preview = _entity_merge_preview(session, EntityType.TEXT, ids, None)
        conflicts = text_merge_conflicts(preview)
        if conflicts:
            LOG.warning(
                "Texts %s still have conflicting fields after person merge %s; merge them manually: %s",
                sorted(map(str, ids)),
                person_id,
                sorted(conflicts),
            )
            continue
        _apply_entity_merge(writes, preview, choices=_text_title_choices(preview), require_choices=True, automatic=True)


def _prepare_venue_merge(writes: EntityWriter, target_id: uuid.UUID, duplicate_id: uuid.UUID) -> None:
    existing_venues = set(
        writes.session.exec(select(OrganizationVenue.venue_id).where(OrganizationVenue.organization_id == target_id))
    )
    duplicates = writes.session.exec(
        select(OrganizationVenue).where(OrganizationVenue.organization_id == duplicate_id)
    ).all()
    existing_names = set(writes.session.exec(select(Venue.name).where(Venue.organization_id == target_id)))
    duplicate_names = set(writes.session.exec(select(Venue.name).where(Venue.organization_id == duplicate_id)))
    if any(link.venue_id in existing_venues for link in duplicates) or existing_names & duplicate_names:
        raise ValueError("Gemeinsame Spielstätten vor dem Zusammenführen prüfen.")


def _prepare_performance_merge(writes: EntityWriter, target_id: uuid.UUID, duplicate_id: uuid.UUID) -> None:
    existing_dates = set(writes.session.exec(select(Performance.date).where(Performance.production_id == target_id)))
    performances = writes.session.exec(select(Performance).where(Performance.production_id == duplicate_id)).all()
    if any(performance.date in existing_dates for performance in performances):
        raise ValueError("Vorstellungen am selben Termin vor dem Zusammenführen prüfen.")
    target = writes.session.get(Production, target_id)
    if target is None:
        raise ValueError("Produktion existiert nicht.")
    dates = sorted(set(target.performance_dates) | {performance.date for performance in performances})
    if dates != target.performance_dates:
        writes.update(target, {"performance_dates": dates})


def _prepare_link_merge(writes: EntityWriter, kind: EntityType, target_id: uuid.UUID, duplicate_id: uuid.UUID) -> None:
    """Resolve uniquely keyed child rows before foreign keys move to the target."""
    from backend.models import OrganizationSeason, SeasonPerson, SeasonProduction  # ruff: ignore[import-outside-top-level]

    if kind == EntityType.ORGANIZATION:
        _prepare_venue_merge(writes, target_id, duplicate_id)
        existing_years = set(
            writes.session.exec(
                select(OrganizationSeason.season_start_year).where(OrganizationSeason.organization_id == target_id)
            )
        )
        for season in writes.session.exec(
            select(OrganizationSeason).where(OrganizationSeason.organization_id == duplicate_id)
        ).all():
            if season.season_start_year in existing_years:
                writes.record(season, "delete")
                writes.session.delete(season)
        writes.session.flush()
    for model, field, other in (
        (SeasonPerson, "organization_id", "person_id"),
        (SeasonPerson, "person_id", "organization_id"),
        (SeasonProduction, "organization_id", "production_id"),
        (SeasonProduction, "production_id", "organization_id"),
    ):
        if (kind, field) not in {
            (EntityType.ORGANIZATION, "organization_id"),
            (EntityType.PERSON, "person_id"),
            (EntityType.PRODUCTION, "production_id"),
        }:
            continue
        existing = {
            (row.season_start_year, getattr(row, other))
            for row in writes.session.exec(select(model).where(getattr(model, field) == target_id)).all()
        }
        duplicates = writes.session.exec(select(model).where(getattr(model, field) == duplicate_id)).all()
        if any((row.season_start_year, getattr(row, other)) in existing for row in duplicates):
            raise ValueError("Spielzeiteinträge überschneiden sich; bitte vor dem Zusammenführen prüfen.")
    if kind == EntityType.TEXT:
        _prepare_text_merge(writes, target_id, duplicate_id)
    elif kind == EntityType.PRODUCTION:
        _prepare_performance_merge(writes, target_id, duplicate_id)
        prepare_production_merge(writes.session, target_id, duplicate_id)
        _deduplicate_production_texts(writes, target_id, duplicate_id)


def _deduplicate_production_texts(writes: EntityWriter, target_id: uuid.UUID, duplicate_id: uuid.UUID) -> None:
    """Drop colliding ProductionText rows before FK reassignment when merging productions."""
    existing = set(
        writes.session.exec(select(ProductionText.text_id).where(ProductionText.production_id == target_id)).all()
    )
    for row in writes.session.exec(select(ProductionText).where(ProductionText.production_id == duplicate_id)).all():
        if row.text_id in existing:
            writes.record(row, "delete")
            writes.session.delete(row)
    writes.session.flush()


def _prepare_text_merge(writes: EntityWriter, target_id: uuid.UUID, duplicate_id: uuid.UUID) -> None:
    """Delete future unique-key collisions before FK updates; retain notes and titles."""
    session = writes.session
    for model, fields in (
        (TextTitle, ("text_id", "normalized")),
        (TextLineage, ("source_text_id", "derived_text_id", "relation")),
        (ProductionText, ("production_id", "text_id")),
    ):
        seen: dict[tuple, TextTitle | TextLineage | ProductionText] = {}
        rows = list(session.exec(select(model)).all())
        rows.sort(key=lambda row: duplicate_id in [getattr(row, field) for field in fields])
        for row in rows:
            values = tuple(
                target_id if getattr(row, field) == duplicate_id else getattr(row, field) for field in fields
            )
            if isinstance(row, TextLineage) and values[0] == values[1]:
                writes.record(row, "delete")
                session.delete(row)
            elif values in seen:
                survivor = seen[values]
                writes.track(survivor)
                if isinstance(row, TextLineage) and isinstance(survivor, TextLineage) and row.notes:
                    survivor.notes = "\n".join(dict.fromkeys(filter(None, (survivor.notes, row.notes))))
                if isinstance(row, TextTitle) and isinstance(survivor, TextTitle) and survivor.language is None:
                    survivor.language = row.language
                writes.record(row, "delete")
                session.delete(row)
            else:
                seen[values] = row
        session.flush()


def _merge_options(kind: EntityType, states: list[dict], field: str, *, is_date: bool) -> list[dict]:
    options = {}
    for state in states:
        value = state["record"][field]
        if value in EMPTY:
            continue
        option = {"entity_id": state["record"]["id"], "value": value}
        if kind == EntityType.PERSON:
            option["person_id"] = option["entity_id"]
        if is_date:
            option["precision"] = state["record"][f"{field}_precision"]
        options.setdefault(stable_digest([value, option.get("precision")]), option)
    values = list(options.values())
    if is_date and values:
        intervals = [date_interval(parse_date(option["value"])[0], option["precision"]) for option in values]
        if all(intervals_overlap(left, right) for left in intervals for right in intervals):
            values = [max(values, key=lambda option: list(DatePrecision).index(DatePrecision(option["precision"])))]
    return values


def _text_title_quality(title: str) -> tuple[bool, bool, bool, str, str]:
    cleaned = title.strip()
    return (
        cleaned == title,
        cleaned.istitle(),
        bool(cleaned) and cleaned[0].isupper() and not cleaned.isupper(),
        cleaned.casefold(),
        cleaned,
    )


def merge_entity_fields(kind: EntityType, states: list[dict]) -> tuple[dict, list[dict]]:
    """Combine fields with shared list, date precision, and conflict rules."""
    model = Person if kind == EntityType.PERSON else Organization if kind == EntityType.ORGANIZATION else Text
    result = dict(states[0]["record"])
    fields = []
    for field in model.model_fields:
        if field == "id" or field in {f"{name}_precision" for name in model.date_fields} or field in QUALITY_FIELDS:
            continue
        values = _merge_options(kind, states, field, is_date=field in model.date_fields)
        if not values:
            continue
        value = values[0]["value"]
        if kind == EntityType.TEXT and field == "title":
            value = max((option["value"] for option in values), key=_text_title_quality)
        if isinstance(value, list):
            value = []
            for option in values:
                value = union_values(value, option["value"])
        result[field] = value
        if field in model.date_fields:
            result[f"{field}_precision"] = values[0]["precision"]
        fields.append(
            {
                "field": field,
                "value": value,
                "options": values,
                "conflict": len(values) > 1
                and not isinstance(value, list)
                and not (
                    kind == EntityType.PERSON
                    and field == "name"
                    and all(names_match(value, option["value"]) for option in values)
                ),
            }
        )
    if kind == EntityType.PERSON:
        result["alt_names"] = [
            name
            for name in union_values(result.get("alt_names", []), [state["record"]["name"] for state in states])
            if name != result["name"]
        ]
    return result, fields


def _entity_merge_preview(
    session: Session, kind: EntityType, entity_ids: Collection[uuid.UUID | str], target_id: uuid.UUID | str | None
) -> dict:
    if kind not in {EntityType.PERSON, EntityType.TEXT, EntityType.ORGANIZATION}:
        raise ValueError("Table merging supports only people, texts and organizations")
    model = ENTITY_MODELS[kind]
    ids = [uuid.UUID(str(value)) for value in entity_ids]
    target_id = uuid.UUID(str(target_id)) if target_id is not None else min(ids, default=None)
    if len(ids) < 2 or len(set(ids)) != len(ids) or target_id not in ids:
        raise ValueError("Select at least two different records and a survivor from the selection")
    records = session.exec(select(model).where(col(model.id).in_(ids)).order_by(col(model.id)).with_for_update()).all()
    if len(records) != len(ids):
        raise ValueError("Selected records no longer exist. Refresh and review again.")
    ordered = sorted(records, key=lambda record: (record.id != target_id, record.id))
    if kind == EntityType.ORGANIZATION:
        for index, left in enumerate(ordered):
            for right in ordered[index + 1 :]:
                if (
                    isinstance(left, Organization)
                    and isinstance(right, Organization)
                    and _organization_quality_conflicts(session, left, right)
                ):
                    raise ValueError("Unterschiedliche Datenqualitätsprüfungen bitte im Datenabgleich zusammenführen.")
    states = [_state(session, kind, record) for record in ordered]
    result, fields = merge_entity_fields(kind, states)
    return {
        "kind": kind.value,
        "target_id": str(target_id),
        "records": states,
        "fields": fields,
        "result": result,
        "revision": stable_digest([kind, str(target_id), states]),
    }


def preview_entity_merge(
    kind: EntityType | str,
    entity_ids: Collection[uuid.UUID | str],
    *,
    target_id: uuid.UUID | str | None = None,
) -> dict:
    """Preview a selection, choosing a deterministic survivor when omitted."""
    with get_session() as session:
        return _entity_merge_preview(session, _kind(kind), entity_ids, target_id)


def preview_people_merge(person_ids: Collection[uuid.UUID | str], *, target_id: uuid.UUID | str) -> dict:
    """Review a whole selection without writes, including all references in the revision."""
    preview = preview_entity_merge(EntityType.PERSON, person_ids, target_id=target_id)
    return {**preview, "people": preview["records"]}


def _merge_choices(preview: dict, choices: dict[str, str] | None, *, require_choices: bool) -> dict:
    kind = _kind(preview["kind"])
    model = Person if kind == EntityType.PERSON else Organization if kind == EntityType.ORGANIZATION else Text
    result = dict(preview["result"])
    conflicts = {field["field"]: field for field in preview["fields"] if field["conflict"]}
    if require_choices and conflicts.keys() - (choices or {}).keys():
        raise ValueError("Choose a value for every conflicting field")
    for field, entity_id in (choices or {}).items():
        options = {option["entity_id"]: option for option in conflicts.get(field, {}).get("options", [])}
        if entity_id not in options:
            raise ValueError("Selected fields are not in the preview")
        result[field] = options[entity_id]["value"]
        if field in model.date_fields:
            result[f"{field}_precision"] = options[entity_id]["precision"]
    if model is Person:
        result["alt_names"] = [
            name
            for name in union_values(result["alt_names"], [state["record"]["name"] for state in preview["records"]])
            if name != result["name"]
        ]
    return result


def _apply_entity_merge(
    writes: EntityWriter,
    preview: dict,
    *,
    choices: dict[str, str] | None,
    require_choices: bool,
    automatic: bool = False,
) -> uuid.UUID:
    session, actor_id = writes.session, writes.actor_id
    kind = _kind(preview["kind"])
    undo = _record_merge_undo(session, kind, preview["records"], (), actor_id)
    result = _merge_choices(preview, choices, require_choices=require_choices)
    target = session.get(ENTITY_MODELS[kind], uuid.UUID(preview["target_id"]))
    if target is None:
        raise ValueError("Merge target no longer exists")
    if kind == EntityType.TEXT:
        from backend.texts import add_title  # ruff: ignore[import-outside-top-level]

        for state in preview["records"]:
            text = session.get(Text, uuid.UUID(state["record"]["id"]))
            if text is None:
                raise ValueError("Selected text no longer exists")
            add_title(session, text, state["record"]["title"])
    before = entity_snapshot(target)
    approved_ids = {uuid.UUID(state["record"]["id"]) for state in preview["records"]}
    aliases = session.exec(
        select(EntityRedirect.old_id).where(
            EntityRedirect.entity_type == kind,
            col(EntityRedirect.target_id).in_(approved_ids),
        )
    ).all()
    review_ids = approved_ids | set(aliases)
    related_cases = session.exec(
        select(ReconciliationCase).where(
            ReconciliationCase.entity_type == kind,
            ReconciliationCase.operation == "merge",
            ReconciliationCase.status == "pending",
            col(ReconciliationCase.target_id).in_(review_ids),
            col(ReconciliationCase.duplicate_id).in_(review_ids),
        )
    ).all()
    undo_case_ids: list[uuid.UUID] = []
    excluded = {"id"} | QUALITY_FIELDS
    if isinstance(target, Production) and "performance_dates" in result:
        linked_dates = session.exec(select(Performance.date).where(Performance.production_id == target.id))
        result["performance_dates"] = sorted(set(result["performance_dates"]) | set(linked_dates))
    writes.update(target, {field: result[field] for field in result.keys() - excluded})
    for duplicate in preview["records"][1:]:
        duplicate_id = duplicate["record"]["id"]
        key = stable_digest(["duplicate", kind, sorted([str(target.id), duplicate_id])])
        case = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
        case = case or ReconciliationCase(
            key=key,
            entity_type=kind,
            operation="merge",
            reason="Gleicher Titel und gleiche Autoren nach Personenmerge" if automatic else "Datensatzauswahl geprüft",
            incoming={field: duplicate["record"][field] for field in ("name", "title") if field in duplicate["record"]},
        )
        case.target_id = target.id
        case.duplicate_id = uuid.UUID(duplicate_id)
        case.status, case.actor_id = "approved", actor_id
        case.decided_at = dt.datetime.now(dt.UTC)
        case.decision_note = (
            "Nach Personenmerge automatisch anhand von Titel und Autoren zusammengeführt."
            if automatic
            else "Identität und Feldwerte in der Datensatzauswahl bestätigt."
        )
        case.context = {
            **case.context,
            "decision": {"before": before, "after": entity_snapshot(target), "duplicate": duplicate},
        }
        undo_case_ids.append(case.id)
        merge_entity(
            writes,
            kind,
            target,
            duplicate_id,
            approved_ids=approved_ids,
        )
        session.add(case)
    for case in related_cases:
        if case.status == "pending":
            case.status, case.actor_id = "approved", actor_id
            case.target_id = target.id
            case.decided_at = dt.datetime.now(dt.UTC)
            case.decision_note = "Durch bestätigte Datensatzauswahl zusammengeführt."
            case.context = {
                **case.context,
                "bulk_merge": {
                    "target_id": str(target.id),
                    "entity_ids": sorted(str(value) for value in approved_ids),
                    "revision": preview["revision"],
                },
            }
            session.add(case)
            undo_case_ids.append(case.id)
    undo.case_ids = [str(value) for value in dict.fromkeys(undo_case_ids)]
    session.add(undo)
    session.flush()
    _finish_merge_undo(session, undo)
    return target.id


def _execute_entity_merge(
    kind: EntityType,
    entity_ids: Collection[uuid.UUID | str],
    *,
    target_id: uuid.UUID | str,
    revision: str,
    actor_id: str,
    choices: dict[str, str] | None,
    require_choices: bool,
) -> uuid.UUID:
    with get_session() as session:
        target_id = merge_entities_in_session(
            session,
            kind,
            entity_ids,
            target_id=target_id,
            revision=revision,
            actor_id=actor_id,
            choices=choices,
            require_choices=require_choices,
        )
        session.commit()
        return target_id


def merge_entities_in_session(
    session: Session,
    kind: EntityType | str,
    entity_ids: Collection[uuid.UUID | str],
    *,
    target_id: uuid.UUID | str,
    revision: str,
    actor_id: str,
    choices: dict[str, str] | None = None,
    require_choices: bool = True,
) -> uuid.UUID:
    """Apply a reviewed selection with history, leaving commit to the caller."""
    preview = _entity_merge_preview(session, _kind(kind), entity_ids, target_id)
    if preview["revision"] != revision:
        raise ValueError("Data changed since preview. Refresh and review again.")
    writes = EntityWriter(session, actor_id)
    target_id = _apply_entity_merge(writes, preview, choices=choices, require_choices=require_choices)
    writes.finish()
    return target_id


def merge_entities(
    kind: EntityType | str,
    entity_ids: Collection[uuid.UUID | str],
    *,
    target_id: uuid.UUID | str,
    revision: str,
    actor_id: str,
    choices: dict[str, str] | None = None,
) -> uuid.UUID:
    """Merge a reviewed selection atomically, requiring explicit choices for conflicts."""
    return _execute_entity_merge(
        _kind(kind),
        entity_ids,
        target_id=target_id,
        revision=revision,
        actor_id=actor_id,
        choices=choices,
        require_choices=True,
    )


def merge_people(
    person_ids: Collection[uuid.UUID | str],
    *,
    target_id: uuid.UUID | str,
    revision: str,
    actor_id: str,
    choices: dict[str, str] | None = None,
) -> uuid.UUID:
    """Keep the existing people API's reviewed survivor defaults for unselected conflicts."""
    return _execute_entity_merge(
        EntityType.PERSON,
        person_ids,
        target_id=target_id,
        revision=revision,
        actor_id=actor_id,
        choices=choices,
        require_choices=False,
    )


def _normalize_person_rows(writes: EntityWriter, people: list[Person], *, apply: bool) -> int:
    changed = 0
    for person in people:
        validated = revalidate(person, {})
        changes = {
            "name": validated.name,
            "alt_names": [name for name in validated.alt_names if name != validated.name],
        }
        if any(getattr(person, field) != value for field, value in changes.items()):
            changed += 1
            if apply:
                writes.update(person, changes)
            else:
                for field, value in changes.items():
                    setattr(person, field, value)
    if apply:
        writes.finish()
    return changed


def _source_identity_conflicts(preview: dict) -> bool:
    external_ids: dict[str, set[str]] = {}
    for state in preview["records"]:
        for source in [*state["sources"], *state["source_records"]]:
            external_id = source.get("external_id")
            if external_id and not external_id.startswith(("directors:", "creators:")):
                external_ids.setdefault(source["source_id"], set()).add(external_id)
    return any(len(ids) > 1 for ids in external_ids.values())


def _person_merge_conflicts(preview: dict) -> set[str]:
    conflicts = {field["field"] for field in preview["fields"] if field["conflict"]} - {"name"}
    if _source_identity_conflicts(preview):
        conflicts.add("source identity")
    return conflicts


def text_merge_conflicts(preview: dict) -> set[str]:
    """Keep distinct translations, adaptations and conflicting metadata out of automatic merges."""
    conflicts = {field["field"] for field in preview["fields"] if field["conflict"]} - {"title"}
    if _source_identity_conflicts(preview):
        conflicts.add("source identity")
    for role in ("translator", "adapter"):
        credits = {
            frozenset(
                credit["person_id"]
                for credit in state["references"].get("textcontribution.text_id", [])
                if canonical_role(credit["role"]) == role
            )
            for state in preview["records"]
        }
        if len(credits) > 1:
            conflicts.add(role)
    languages = {
        frozenset(state["record"]["languages"]) for state in preview["records"] if state["record"]["languages"]
    }
    if len(languages) > 1:
        conflicts.add("languages")
    parents = {
        frozenset(
            (edge["source_text_id"], edge["relation"])
            for edge in state["references"].get("textlineage.derived_text_id", [])
        )
        for state in preview["records"]
    }
    if len(parents) > 1:
        conflicts.add("lineage")
    return conflicts


def _text_title_choices(preview: dict) -> dict[str, str]:
    for field in preview["fields"]:
        if field["field"] == "title" and field["conflict"]:
            option = next(option for option in field["options"] if option["value"] == preview["result"]["title"])
            return {"title": option["entity_id"]}
    return {}


def normalize_texts(*, apply: bool = False) -> dict:
    """Preview or atomically merge equivalent titles with identical non-empty author sets."""
    report: dict = {"merged": 0, "groups": [], "skipped": []}
    with get_session() as session, session.no_autoflush:
        texts = list(session.exec(select(Text).order_by(col(Text.id)).with_for_update()))
        for group in duplicate_text_groups(session, texts):
            preview = _entity_merge_preview(session, EntityType.TEXT, group, min(group))
            entry = {
                "target_id": preview["target_id"],
                "titles": [state["record"]["title"] for state in preview["records"]],
            }
            conflicts = text_merge_conflicts(preview)
            if conflicts:
                report["skipped"].append({**entry, "conflicts": sorted(conflicts)})
                continue
            report["groups"].append(entry)
            if apply:
                merge_entities_in_session(
                    session,
                    EntityType.TEXT,
                    group,
                    target_id=preview["target_id"],
                    revision=preview["revision"],
                    actor_id="maintenance:normalize-texts",
                    choices=_text_title_choices(preview),
                )
            report["merged"] += len(group) - 1
        if apply:
            session.commit()
        else:
            session.rollback()
    return report


def _delete_credit_placeholder(writes: EntityWriter, person: Person) -> None:
    session = writes.session
    for model, field, rows in _references(session, EntityType.PERSON, person.id):
        nullable = sa_inspect(model).columns[field].nullable
        for row in rows:
            if nullable:
                writes.track(row)
                setattr(row, field, None)
            else:
                writes.record(row, "delete")
                session.delete(row)
    statements = [
        select(EntitySource).where(EntitySource.entity_type == EntityType.PERSON, EntitySource.entity_id == person.id),
        select(SourceRecord).where(SourceRecord.entity_type == EntityType.PERSON, SourceRecord.entity_id == person.id),
        select(EntityRedirect).where(
            EntityRedirect.entity_type == EntityType.PERSON,
            or_(col(EntityRedirect.old_id) == person.id, col(EntityRedirect.target_id) == person.id),
        ),
    ]
    for statement in statements:
        for row in session.exec(statement):
            writes.record(row, "delete")
            session.delete(row)
    for case in session.exec(
        select(ReconciliationCase).where(
            ReconciliationCase.entity_type == EntityType.PERSON,
            ReconciliationCase.status == "pending",
            or_(col(ReconciliationCase.target_id) == person.id, col(ReconciliationCase.duplicate_id) == person.id),
        )
    ):
        case.status = "rejected"
        case.actor_id = writes.actor_id
        case.decided_at = dt.datetime.now(dt.UTC)
        case.decision_note = "Ungültigen Platzhalter 'Frei nach' entfernt."
        session.add(case)
    session.flush()
    writes.record(person, "delete")
    session.delete(person)


def normalize_people(*, apply: bool = False) -> dict:
    """Plan or atomically apply name cleanup and compatible person merges with audit history."""
    report: dict = {"normalized": 0, "merged": 0, "groups": [], "skipped": [], "removed": []}
    with get_session() as session, session.no_autoflush:
        people = list(session.exec(select(Person).order_by(col(Person.id)).with_for_update()))
        writes = EntityWriter(session, "maintenance:normalize-people")
        placeholders = [person for person in people if " ".join(person.name.split()).casefold() == "frei nach"]
        report["removed"] = [{"id": str(person.id), "name": person.name} for person in placeholders]
        if apply:
            for person in placeholders:
                _delete_credit_placeholder(writes, person)
        people = [person for person in people if person not in placeholders]
        report["normalized"] = _normalize_person_rows(writes, people, apply=apply)
        for group in duplicate_person_groups(session, people):
            target_id = min(group)
            preview = _entity_merge_preview(session, EntityType.PERSON, group, target_id)
            conflicts = _person_merge_conflicts(preview)
            if conflicts:
                report["skipped"].append(
                    {"names": [state["record"]["name"] for state in preview["records"]], "conflicts": sorted(conflicts)}
                )
                continue
            report["groups"].append(
                {"target_id": str(target_id), "names": [state["record"]["name"] for state in preview["records"]]}
            )
            if apply:
                merge_entities_in_session(
                    session,
                    EntityType.PERSON,
                    group,
                    target_id=target_id,
                    revision=preview["revision"],
                    actor_id="maintenance:normalize-people",
                    choices={"name": str(target_id)}
                    if any(field["field"] == "name" and field["conflict"] for field in preview["fields"])
                    else {},
                )
            report["merged"] += len(group) - 1
        if apply:
            session.commit()
        else:
            session.rollback()
    return report


def _credit_rows(
    session: Session, entity: Production | Text, person_id: uuid.UUID
) -> list[ProductionMembership] | list[TextContribution]:
    if isinstance(entity, Production):
        return list(
            session.exec(
                select(ProductionMembership).where(
                    ProductionMembership.production_id == entity.id, ProductionMembership.person_id == person_id
                )
            ).all()
        )
    return list(
        session.exec(
            select(TextContribution).where(
                TextContribution.text_id == entity.id, TextContribution.person_id == person_id
            )
        ).all()
    )


def _same_credit(row: ProductionMembership | TextContribution, role: str | None, character: str | None) -> bool:
    if isinstance(row, ProductionMembership):
        return credit_role(row.role_name) == role and row.character_name == character
    return credit_role(row.role) == role


def ensure_credit(
    session: Session,
    entity: Production | Text,
    person_id: uuid.UUID,
    role: str | None,
    character: str | None,
    actor_id: str | None,
) -> bool:
    """Add a production membership or text contribution unless an equivalent credit exists."""
    writes = EntityWriter(session, actor_id)
    changed = apply_credit(writes, entity, person_id, role, character)
    writes.finish()
    return changed


def apply_credit(
    writes: EntityWriter,
    entity: Production | Text,
    person_id: uuid.UUID,
    role: str | None,
    character: str | None,
) -> bool:
    """Apply a credit as part of a compound write command."""
    session = writes.session
    role = credit_role(role)
    if isinstance(entity, Production):
        character = normalize_character_name(character)
    rows = _credit_rows(session, entity, person_id)
    if role == "actor" and character:
        legacy = next(
            (
                row
                for row in rows
                if isinstance(row, ProductionMembership) and row.role_name == character and not row.character_name
            ),
            None,
        )
        if legacy:
            writes.track(legacy)
            legacy.role_name, legacy.character_name = "actor", character
            session.add(legacy)
            return True
    if any(_same_credit(row, role, character) for row in rows):
        return False
    row = (
        ProductionMembership(production_id=entity.id, person_id=person_id, role_name=role, character_name=character)
        if isinstance(entity, Production)
        else TextContribution(text_id=entity.id, person_id=person_id, role=role)
    )
    session.add(row)
    writes.record(row, "insert")
    return True


def _apply_production_texts(writes: EntityWriter, case: ReconciliationCase, entity: Production) -> None:
    session = writes.session
    text_ids: list[uuid.UUID] = [
        resolve_id(session, EntityType.TEXT, uuid.UUID(str(text_id))) for text_id in case.context.get("text_ids", [])
    ]
    for dep in case.context.get("dependencies", []):
        if dep.get("field") == "text_id":
            related = session.get(ReconciliationCase, uuid.UUID(dep["case_id"]))
            if related is None or related.target_id is None:
                raise ValueError("Approved text case is required")
            text_ids.append(resolve_id(session, EntityType.TEXT, related.target_id))
    if not text_ids:
        return
    existing = set(session.exec(select(ProductionText.text_id).where(ProductionText.production_id == entity.id)).all())
    for text_id in dict.fromkeys(text_ids):
        if text_id not in existing:
            link = ProductionText(production_id=entity.id, text_id=text_id)
            session.add(link)
            writes.record(link, "insert")
            existing.add(text_id)


def _apply_credits(writes: EntityWriter, case: ReconciliationCase, entity: Entity) -> None:
    session = writes.session
    if not isinstance(entity, (Production, Text)):
        if case.context.get("credits"):
            raise ValueError("Credits are supported for productions and texts only")
        return
    for credit in case.context.get("credits", []):
        person_case = session.get(ReconciliationCase, uuid.UUID(credit["case_id"]))
        if person_case is None or person_case.target_id is None:
            raise ValueError("Approved person case is required")
        person_id = resolve_id(session, EntityType.PERSON, person_case.target_id)
        apply_credit(writes, entity, person_id, credit.get("role"), credit.get("character"))
    if isinstance(entity, Production):
        _apply_production_texts(writes, case, entity)


def _selected_changes(entity: Entity, options: dict, selected: list[str]) -> dict:
    changes = {field: options[field]["value"] for field in selected}
    for field in selected:
        if field in getattr(type(entity), "date_fields", ()):
            changes[f"{field}_precision"] = options[field]["precision"]
    return changes


def _require_general_case(case: ReconciliationCase) -> None:
    if case.operation == MENTION_OPERATION:
        raise ValueError("Use the description mention inbox to resolve this case")
    if case.operation in {"easy_edit", "easy_edit_extraction"}:
        raise ValueError("Use Easy Edit to review this case")
    if case.operation == "ambiguous_credits":
        raise ValueError("Split this legacy case into individual person credits first")


def _apply_review_entity(
    writes: EntityWriter,
    case: ReconciliationCase,
    preview: dict,
    selected: list[str],
    overrides: dict,
    allow_create: bool,
) -> Entity:
    target_id = preview["target_id"]
    options = {row["field"]: row for row in preview["fields"]}
    if case.operation in {"link_text", "text_lineage"}:
        from backend.texts import resolve_text_case  # ruff: ignore[import-outside-top-level]

        entity = resolve_text_case(
            writes.session,
            case.id,
            target_id=target_id,
            actor_id=writes.actor_id or "management",
            allow_create=allow_create,
        )
    elif target_id:
        entity = _get(writes.session, case.entity_type, target_id)
    else:
        return writes.create(ENTITY_MODELS[case.entity_type], {**preview["incoming"], **overrides})
    writes.update(entity, {**_selected_changes(entity, options, selected), **overrides})
    return entity


def _apply_review_links(
    writes: EntityWriter,
    case: ReconciliationCase,
    preview: dict,
    entity: Entity,
    assessment_choices: dict[str, str] | None,
) -> None:
    if case.operation == "merge":
        merge_entity(
            writes,
            case.entity_type,
            entity,
            preview["duplicate_state"]["record"]["id"],
            assessment_choices=assessment_choices,
        )
        case.duplicate_id = uuid.UUID(preview["duplicate_state"]["record"]["id"])
    elif case.operation == "credit":
        if not isinstance(entity, Person):
            raise TypeError("A credit must resolve to a person")
        credit = case.context["credit_target"]
        credit_entity = _get(writes.session, _kind(credit["entity_type"]), credit["entity_id"])
        if not isinstance(credit_entity, (Text, Production)):
            raise TypeError("A credit requires a text or production")
        apply_credit(writes, credit_entity, entity.id, credit["role"], None)
    elif case.operation not in {"link_text", "text_lineage"}:
        _save_source(writes.session, case, entity.id)
        _apply_credits(writes, case, entity)


def add_reviewed_organization_name(
    writes: EntityWriter, organization: Organization, source_name: str, details: dict
) -> OrganizationName:
    """Keep an explicitly reviewed source name without overwriting existing evidence."""
    if set(details) - {"kind", "start_date", "end_date", "evidence"}:
        raise ValueError("Unbekannte Angaben zum weiteren Namen.")
    proposed = OrganizationName.model_validate({**details, "organization_id": organization.id, "name": source_name})
    for existing in writes.session.exec(
        select(OrganizationName).where(OrganizationName.organization_id == organization.id)
    ):
        if normalize(existing.name) == normalize(proposed.name) and all(
            getattr(existing, field) == getattr(proposed, field)
            for field in ("kind", "start_date", "start_date_precision", "end_date", "end_date_precision", "evidence")
        ):
            return existing
    return writes.create(OrganizationName, proposed.model_dump())


def _record_reviewed_organization_name(
    writes: EntityWriter,
    case: ReconciliationCase,
    entity: Entity,
    target_id: uuid.UUID | str | None,
    details: dict | None,
) -> OrganizationName | None:
    if details is None:
        return None
    if case.entity_type != EntityType.ORGANIZATION or case.operation != "import" or not target_id:
        raise ValueError("Ein weiterer Name erfordert die Zuordnung zu einem bestehenden Theater.")
    if not isinstance(entity, Organization):
        raise TypeError("Ein weiterer Name erfordert ein Theater.")
    return add_reviewed_organization_name(writes, entity, case.incoming["name"], details)


def approve_case(
    case_id: uuid.UUID | str,
    *,
    revision: str,
    actor_id: str,
    target_id: uuid.UUID | str | None = None,
    fields: list[str] | None = None,
    allow_create: bool = False,
    note: str = "",
    assessment_choices: dict[str, str] | None = None,
    overrides: dict | None = None,
    organization_name: dict | None = None,
) -> uuid.UUID:
    """Apply exactly reviewed fields atomically; creation always requires explicit opt-in.

    Obtain revision from preview_case with the same target_id. A stale preview,
    unresolved dependency or conflicting source identity aborts the whole operation.
    """
    with get_session() as session:
        entity_id = approve_case_in_session(
            session,
            case_id,
            revision=revision,
            actor_id=actor_id,
            target_id=target_id,
            fields=fields,
            allow_create=allow_create,
            note=note,
            assessment_choices=assessment_choices,
            overrides=overrides,
            organization_name=organization_name,
        )
        session.commit()
        return entity_id


def approve_case_in_session(  # ruff: ignore[complex-structure]
    session: Session,
    case_id: uuid.UUID | str,
    *,
    revision: str,
    actor_id: str,
    target_id: uuid.UUID | str | None = None,
    fields: list[str] | None = None,
    allow_create: bool = False,
    note: str = "",
    assessment_choices: dict[str, str] | None = None,
    overrides: dict | None = None,
    organization_name: dict | None = None,
) -> uuid.UUID:
    """Apply a reviewed proposal with history, never committing the caller's session."""
    case = session.get(ReconciliationCase, uuid.UUID(str(case_id)), with_for_update=True)
    if case is None or case.status != "pending":
        raise ValueError("Case is missing or already decided")
    _require_general_case(case)
    preview = _preview(session, case, target_id)
    if revision != preview["revision"]:
        raise ValueError("Data changed since preview. Refresh and review again.")
    if preview["blocked"]:
        raise ValueError(f"Unresolved dependencies/conflicts: {preview['blocked']}")
    target_id = preview["target_id"]
    if not target_id and not allow_create:
        raise ValueError("Creation requires explicit approval")
    options = {row["field"]: row for row in preview["fields"]}
    selected = fields if fields is not None else [f for f, row in options.items() if row["selected"]]
    if set(selected) - options.keys():
        raise ValueError("Selected fields are not in the preview")
    if set(overrides or {}) - options.keys():
        raise ValueError("Edited fields are not in the preview")
    overrides = dict(overrides or {})
    if organization_name is not None and ("name" in selected or "name" in overrides):
        raise ValueError("Der Hauptname muss erhalten bleiben, wenn der Quellname als weiterer Name gespeichert wird.")
    for field in getattr(ENTITY_MODELS[case.entity_type], "date_fields", ()):
        if field in overrides:
            overrides[f"{field}_precision"] = parse_date(overrides[field])[1] if overrides[field] is not None else None
    undo = (
        _record_merge_undo(
            session,
            case.entity_type,
            [preview["target_state"], preview["duplicate_state"]],
            [case.id],
            actor_id,
        )
        if case.operation == "merge"
        else None
    )
    writes = EntityWriter(session, actor_id)
    entity = _apply_review_entity(writes, case, preview, selected, overrides, allow_create)
    _apply_review_links(writes, case, preview, entity, assessment_choices)
    name = _record_reviewed_organization_name(writes, case, entity, target_id, organization_name)
    case.context = {
        **case.context,
        "decision": {
            "before": preview["current"],
            "after": entity_snapshot(entity),
            "fields": selected,
            "duplicate": preview["duplicate_state"],
            **({"organization_name_id": str(name.id)} if name else {}),
        },
    }
    case.target_id = entity.id
    case.status, case.actor_id, case.decision_note = "approved", actor_id, note
    case.decided_at = dt.datetime.now(dt.UTC)
    session.add(case)
    writes.finish()
    if undo is not None:
        _finish_merge_undo(session, undo)
    return entity.id


def decide_case(case_id: uuid.UUID | str, *, status: str, actor_id: str, note: str) -> None:
    """Reject a proposal or reopen a rejected case, with an explicit audit note."""
    if status not in {"rejected", "pending"} or not note.strip():
        raise ValueError("Use rejected/pending and provide a reason")
    with get_session() as session:
        case = session.get(ReconciliationCase, uuid.UUID(str(case_id)), with_for_update=True)
        if case is None or case.status == "approved":
            raise ValueError("Missing or approved case cannot be changed")
        case.status, case.actor_id, case.decision_note = status, actor_id, note.strip()
        case.decided_at = dt.datetime.now(dt.UTC)
        session.add(case)
        session.commit()
