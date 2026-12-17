from __future__ import annotations

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import Any, Literal, TypeVar, cast
from uuid import UUID

from sqlalchemy import JSON, case, exists, extract, literal, true
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select as sa_select
from sqlalchemy.orm import (
    InstrumentedAttribute,
    Load,
    Mapped,
    Mapper,
    load_only,
    raiseload,
    selectinload,
    with_loader_criteria,
)
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import TableValuedAlias
from sqlmodel import Session, SQLModel, col, func, select
from sqlmodel.sql.expression import Select, SelectOfScalar

from backend.config import RECLASSIFIED_ROLE_ALIASES, canonical_role
from backend.data_quality import QUALITY_FIELDS
from backend.date_precision import DatePrecision
from backend.focus import entity_filter, production_filter
from backend.reconciliation import resolve_id
from backend.scd2 import add_scd2_event
from backend.search import SearchModel, configure_search, parse_search, public_search_filters, public_search_rank
from backend.search_normalization import fold_search, manual_search
from backend.seasons import season_entries
from backend.taxonomy import production_card_tags, production_tags
from backend.user_management import get_session
from backend.venues import import_venues, include_performance_date
from backend.writes import EntityWriter

from .models import (
    EntitySource,
    EntityType,
    LineageRelation,
    Organization,
    OrganizationMembership,
    OrganizationName,
    OrganizationSeason,
    OrganizationSeasonCheck,
    OrganizationVenue,
    Performance,
    Person,
    Production,
    ProductionMembership,
    ProductionTag,
    ProductionText,
    SeasonPerson,
    SeasonProduction,
    Source,
    SourceMixin,
    Tag,
    TagStatus,
    Text,
    TextContribution,
    TextLineage,
    TextTitle,
    Venue,
)

ModelT = TypeVar("ModelT", bound=SQLModel)


class EntityNotFoundError(ValueError):
    """The requested entity does not exist after resolving merged IDs."""


def _snapshot[ModelT: SQLModel](entity: ModelT) -> dict[str, Any]:
    """Create a JSON-serializable snapshot of the entity's current state."""
    return entity.model_dump(mode="json")


def _public_snapshot(entity: SQLModel) -> dict[str, Any]:
    """Serialize public organization data without internal reviewer identities."""
    data = _snapshot(entity)
    if isinstance(entity, Organization):
        for field in ("general_verified_by", "history_verified_by", "update_flagged_by"):
            data.pop(field, None)
    elif isinstance(entity, OrganizationSeasonCheck):
        data.pop("checked_by", None)
    elif isinstance(entity, Person):
        data["type"] = list(
            dict.fromkeys(
                canonical_role(value) if value.strip().casefold() in RECLASSIFIED_ROLE_ALIASES else value
                for value in (data.get("type") or [])
            )
        )
    return data


def _entity_identity(entity: SQLModel) -> tuple[str, str]:
    """Create a stable identity tuple for the entity based on its class name and id."""
    data = entity.model_dump(mode="python")
    return (entity.__class__.__name__, str(data.get("id", id(entity))))


def _entity_id(entity: SQLModel) -> str:
    return str(entity.model_dump(mode="python")["id"])


def _serialize_entity_graph(
    entity: SQLModel,
    *,
    seen: set[tuple[str, str]] | None = None,
    max_depth: int = 3,
    sources: dict[tuple[EntityType, UUID], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Serialize entity plus attached relationships into JSON-safe nested dict."""
    seen = seen or set()
    ident = _entity_identity(entity)
    data = _public_snapshot(entity)
    if ident in seen or max_depth <= 0:
        return data

    seen.add(ident)
    mapper = cast(Mapper[Any], sa_inspect(entity.__class__))
    for rel in mapper.relationships:
        rel_value = getattr(entity, rel.key)
        if rel_value is None:
            data[rel.key] = None
            continue
        if rel.uselist:
            data[rel.key] = [
                _serialize_entity_graph(child, seen=seen.copy(), max_depth=max_depth - 1, sources=sources)
                for child in rel_value
            ]
            continue
        data[rel.key] = _serialize_entity_graph(rel_value, seen=seen.copy(), max_depth=max_depth - 1, sources=sources)

    if isinstance(entity, SourceMixin):
        data["sources"] = (
            sources.get((entity._entity_type, UUID(_entity_id(entity))), [])
            if sources is not None
            else [_snapshot(source) for source in entity.sources]
        )
    return data


def _resolve_order_by[ModelT: SQLModel](
    model_cls: type[ModelT], order_by: str | InstrumentedAttribute[Any] | None = None
) -> InstrumentedAttribute[Any] | None:
    """Resolve `order_by` into a SQLModel column/expression.

    Accepts either a SQLAlchemy column/expression or a field name string.
    Falls back to `name`, then `title`, then `id` when field is missing.
    """
    if order_by is not None and not isinstance(order_by, str):
        return order_by
    candidates = ([order_by] if order_by is not None else []) + ["name", "title", "id"]
    for field in candidates:
        value = getattr(model_cls, field, None)
        if value is not None:
            return cast(InstrumentedAttribute[Any], value)
    return None


def list_entities[ModelT: SQLModel](
    model_cls: type[ModelT], order_by: str | InstrumentedAttribute[Any] | None = None
) -> list[ModelT]:
    """List all entities of the given type, optionally ordered by a specified field."""
    with get_session() as session:
        stmt = select(model_cls)
        order_expr = _resolve_order_by(model_cls, order_by)
        if order_expr is not None:
            stmt = stmt.order_by(order_expr)
        return list(session.exec(stmt).all())


def list_entities_where[ModelT: SQLModel](
    model_cls: type[ModelT],
    *,
    filter_field: str,
    filter_value: Any,  # ruff: ignore[any-type]
    order_by: str | None = "id",
) -> list[ModelT]:
    """List entities of the given type filtered by a field value, optionally ordered."""
    with get_session() as session:
        col = getattr(model_cls, filter_field)
        stmt = select(model_cls).where(col == filter_value)
        order_expr = _resolve_order_by(model_cls, order_by)
        if order_expr is not None:
            stmt = stmt.order_by(order_expr)
        return list(session.exec(stmt).all())


def _matching_entities[ModelT: SQLModel](
    model_cls: type[ModelT],
    search: str,
    filters: Sequence[ColumnElement[bool]] = (),
    *,
    production_context: bool = False,
    focused: bool = False,
) -> SelectOfScalar[ModelT]:
    identifier = _resolve_order_by(model_cls, "id")
    label = _resolve_order_by(model_cls)
    if identifier is None or label is None:
        raise ValueError(f"{model_cls.__name__} cannot be listed")
    stmt = select(model_cls).where(*filters)
    if focused and model_cls in (Organization, Person, Production, Text):
        stmt = stmt.where(entity_filter(model_cls))
    if production_context and search.strip():
        return stmt.where(*public_search_filters(cast(SearchModel, model_cls), search)).order_by(label, identifier)
    if search := search.strip():
        try:
            entity_id = UUID(search)
        except ValueError:
            fields = (
                (col(Organization.address_locality), col(Organization.address_country))
                if model_cls is Organization
                else ()
            )
            match, rank = manual_search(
                model_cls,
                label,
                search,
                fields=fields,
                aliases=col(TextTitle.title)
                if model_cls is Text
                else col(OrganizationName.name)
                if model_cls is Organization
                else None,
                alias_id=col(TextTitle.text_id)
                if model_cls is Text
                else col(OrganizationName.organization_id)
                if model_cls is Organization
                else None,
                filters=filters,
            )
            return stmt.where(match).order_by(rank, label, identifier)
        else:
            stmt = stmt.where(identifier == entity_id)
    return stmt.order_by(label, identifier)


def list_matching_entities[ModelT: SQLModel](
    model_cls: type[ModelT], search: str, *, filters: Sequence[ColumnElement[bool]] = ()
) -> list[ModelT]:
    """Return all entities matching a directory search."""
    with get_session() as session:
        configure_search(session, search)
        return list(session.exec(_matching_entities(model_cls, search, filters)).all())


def verified_organization_filter() -> ColumnElement[bool]:
    """Match theatres whose general information was checked and is not flagged for update."""
    scope = col(Organization.update_scope)
    return (
        col(Organization.general_verified_at).is_not(None)
        & col(Organization.general_verification_evidence).is_not(None)
        & (scope.is_(None) | (scope == "productions"))
    )


def entity_page[ModelT: SQLModel](
    model_cls: type[ModelT], search: str, *, limit: int, offset: int, filters: Sequence[ColumnElement[bool]] = ()
) -> tuple[list[ModelT], int]:
    """Search and filter before pagination, with IDs as deterministic sort tie-breakers."""
    stmt = _matching_entities(model_cls, search, filters)
    with get_session() as session:
        configure_search(session, search)
        total = session.exec(select(func.count()).select_from(stmt.order_by(None).subquery())).one()
        return list(session.exec(stmt.limit(limit).offset(offset)).all()), total


def entities_by_ids[ModelT: SQLModel](model_cls: type[ModelT], ids: set[UUID]) -> list[ModelT]:
    """Load only the rows referenced by the current page."""
    identifier = _resolve_order_by(model_cls, "id")
    if not ids or identifier is None:
        return []
    with get_session() as session:
        return list(session.exec(select(model_cls).where(identifier.in_(ids))).all())


def linked_sources(session: Session, kind: EntityType, entity_id: UUID) -> list[tuple[EntitySource, str | None]]:
    """Load just the entity's source links and names using the entity-source index."""
    stmt = (
        select(EntitySource, Source.name)
        .outerjoin(Source, col(EntitySource.source_id) == col(Source.id))
        .where(EntitySource.entity_type == kind, EntitySource.entity_id == entity_id)
        .order_by(col(EntitySource.sourced_at))
    )
    return [(link, name) for link, name in session.exec(stmt)]


def organization_coverage(
    *, verified_only: bool = False, focused: bool = False
) -> tuple[int, int, int, list[tuple[str, str, int]]]:
    """Aggregate directory and map coverage without loading organization records."""
    city = func.trim(func.coalesce(Organization.address_locality, ""))
    country = func.trim(func.coalesce(Organization.address_country, ""))
    mapped = col(Organization.latitude).between(-90, 90) & col(Organization.longitude).between(-180, 180)
    filters = (verified_organization_filter(),) if verified_only else ()
    if focused:
        filters += (entity_filter(Organization),)
    locations = (
        select(city.label("city"), country.label("country"), func.count().label("entries"))
        .select_from(Organization)
        .where(func.length(city) > 0, *filters)
        .group_by(city, country)
        .subquery()
    )
    with get_session() as session:
        total, positioned, places = session.exec(
            select(
                func.count(), func.count().filter(mapped), select(func.count()).select_from(locations).scalar_subquery()
            )
            .select_from(Organization)
            .where(*filters)
        ).one()
        top = [
            (city_name, country_name, entries)
            for city_name, country_name, entries in session.exec(
                select(locations.c.city, locations.c.country, locations.c.entries)
                .order_by(locations.c.entries.desc(), locations.c.city, locations.c.country)
                .limit(5)
            )
        ]
    return total, positioned, places, top


def _json_field_values(session: Session, column: InstrumentedAttribute) -> TableValuedAlias:
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        array = case((func.json_typeof(column) == "array", column), else_=literal([], type_=JSON))
        return func.json_array_elements_text(array).table_valued("value")
    if dialect == "sqlite":
        return func.json_each(column).table_valued("value")
    raise ValueError(f"JSON field values do not support {dialect}")


def get_unique_field_values[ModelT: SQLModel](
    model_cls: type[ModelT], field_name: str, *, limit: int | None = None
) -> list[str]:
    """Return distinct nonblank scalar or JSON-array values, optionally bounded in SQL."""
    with get_session() as session:
        column = getattr(model_cls, field_name)
        if isinstance(column.type, JSON):
            values = _json_field_values(session, column)
            value = values.c.value
            stmt = select(value).select_from(model_cls).join(values, true())
        else:
            value = column
            stmt = select(value)
        stmt = stmt.where(value.is_not(None), func.length(func.trim(value)) > 0).distinct().order_by(value)
        if limit is not None:
            stmt = stmt.limit(limit)
        return list(session.exec(stmt).all())


def json_field_filter(model: type[SQLModel], field_name: str, selected: list[str]) -> ColumnElement[bool]:
    """Match any selected value as an exact JSON array member."""
    with get_session() as session:
        values = _json_field_values(session, getattr(model, field_name))
    return select(1).select_from(values).where(values.c.value.in_(selected)).exists()


def get_entity_graph[ModelT: SQLModel](
    model_cls: type[ModelT], entity_id: str, *, max_depth: int = 3, focused: bool = False
) -> dict[str, Any]:
    """Fetch one entity by id with nested relationship data."""
    with get_session() as session:
        resolved_id = UUID(entity_id)
        if hasattr(model_cls, "_entity_type"):
            resolved_id = resolve_id(session, model_cls._entity_type, resolved_id)
        identifier = _resolve_order_by(model_cls, "id")
        if identifier is None:
            raise ValueError(f"{model_cls.__name__} has no identifier")
        stmt = select(model_cls).where(identifier == resolved_id).options(*_graph_loads(model_cls, max_depth))
        if focused:
            if model_cls in (Organization, Person, Production, Text):
                stmt = stmt.where(entity_filter(model_cls))
            for model in (Organization, Person, Production, Text):
                stmt = stmt.options(with_loader_criteria(model, entity_filter(model)))
            production_ids = select(Production.id).where(production_filter())
            stmt = stmt.options(
                with_loader_criteria(ProductionMembership, col(ProductionMembership.production_id).in_(production_ids)),
                with_loader_criteria(SeasonProduction, col(SeasonProduction.production_id).in_(production_ids)),
                with_loader_criteria(
                    OrganizationMembership,
                    col(OrganizationMembership.person_id).in_(select(Person.id).where(entity_filter(Person)))
                    & col(OrganizationMembership.organization_id).in_(
                        select(Organization.id).where(entity_filter(Organization))
                    ),
                ),
                with_loader_criteria(
                    SeasonPerson,
                    col(SeasonPerson.person_id).in_(select(Person.id).where(entity_filter(Person))),
                ),
            )
        entity = session.exec(stmt).one_or_none()
        if entity is None:
            raise EntityNotFoundError(f"{model_cls.__name__} not found")
        sources: dict[tuple[EntityType, UUID], list[dict[str, Any]]] = {}
        if max_depth > 0:
            ids = {
                state.identity[0]
                for state in session.identity_map.all_states()
                if state.identity and issubclass(state.class_, SourceMixin)
            }
            for batch in batched(ids, 500, strict=False):
                for source in session.exec(select(EntitySource).where(col(EntitySource.entity_id).in_(batch))):
                    sources.setdefault((source.entity_type, source.entity_id), []).append(_snapshot(source))
        return _serialize_entity_graph(entity, max_depth=max_depth, sources=sources)


def _graph_loads(model: type[SQLModel], depth: int) -> list[Load]:
    if depth <= 0:
        return []
    return [
        (
            Load(model).selectinload(getattr(model, relation.key))
            if relation.uselist
            else Load(model).joinedload(getattr(model, relation.key))
        ).options(*_graph_loads(relation.mapper.class_, depth - 1))
        for relation in cast(Mapper[Any], sa_inspect(model)).relationships
    ]


def get_production_taxonomy(production_id: str) -> list[dict[str, Any]]:
    """Controlled tag assignments of one production for display."""
    with get_session() as session:
        return production_tags(session, UUID(production_id))


def _text_snapshot(text: Text) -> dict[str, Any]:
    contributions = [
        {**_snapshot(contribution), "person": _snapshot(contribution.person)} for contribution in text.contributions
    ]
    return {**_snapshot(text), "contributions": contributions}


def _venue_snapshot(venue: Venue) -> dict[str, Any]:
    return {
        **_snapshot(venue),
        "organization": _public_snapshot(venue.organization) if venue.organization else None,
    }


def _performance_snapshot(performance: Performance) -> dict[str, Any]:
    return {**_snapshot(performance), "venue": _venue_snapshot(performance.venue)}


def get_people_productions(person_ids: list[str], *, focused: bool = False) -> list[dict[str, Any]]:
    """Fetch distinct productions and credits for people, without recursive graphs."""
    if not person_ids:
        return []
    ids = [UUID(person_id) for person_id in person_ids]
    with get_session() as session:
        matching = select(ProductionMembership.production_id).where(col(ProductionMembership.person_id).in_(ids))
        if focused:
            matching = matching.union(
                select(ProductionText.production_id)
                .join(TextContribution, col(TextContribution.text_id) == col(ProductionText.text_id))
                .where(col(TextContribution.person_id).in_(ids))
            )
        stmt = (
            select(Production)
            .where(col(Production.id).in_(matching))
            .options(
                selectinload(cast(InstrumentedAttribute, Production.organization)),
                selectinload(cast(InstrumentedAttribute, Production.performances))
                .joinedload(cast(InstrumentedAttribute, Performance.venue))
                .joinedload(cast(InstrumentedAttribute, Venue.organization)),
                selectinload(cast(InstrumentedAttribute, Production.memberships)).selectinload(
                    cast(InstrumentedAttribute, ProductionMembership.person)
                ),
                selectinload(cast(InstrumentedAttribute, Production.texts))
                .selectinload(cast(InstrumentedAttribute, Text.contributions))
                .selectinload(cast(InstrumentedAttribute, TextContribution.person)),
            )
            .order_by(col(Production.name), col(Production.id))
        )
        if focused:
            stmt = stmt.where(production_filter()).options(
                with_loader_criteria(Organization, entity_filter(Organization))
            )
        productions = session.exec(stmt).all()
        card_tags = production_card_tags(session, productions)
        return [
            {
                **_snapshot(production),
                "card_tags": card_tags[production.id],
                "organization": _public_snapshot(production.organization) if production.organization else None,
                "performances": [_performance_snapshot(performance) for performance in production.performances],
                "memberships": [
                    {**_snapshot(membership), "person": _snapshot(membership.person)}
                    for membership in production.memberships
                ],
                "texts": [_text_snapshot(text) for text in production.texts],
            }
            for production in productions
        ]


def get_person_works(person_id: str, *, focused: bool = False) -> list[dict[str, Any]]:
    """Fetch distinct texts credited to a person as author or composer."""
    person_uuid = UUID(person_id)
    with get_session() as session:
        text_ids = {
            text_id
            for text_id, role in session.exec(
                select(TextContribution.text_id, TextContribution.role).where(TextContribution.person_id == person_uuid)
            )
            if canonical_role(role) in {"author", "composer"}
        }
        if not text_ids:
            return []
        stmt = select(Text).where(col(Text.id).in_(text_ids)).order_by(col(Text.title), col(Text.id))
        if focused:
            stmt = stmt.where(entity_filter(Text))
        texts = session.exec(stmt)
        return [_snapshot(text) for text in texts]


def get_organization_profile(entity_id: str, *, verified_only: bool = False, focused: bool = False) -> dict[str, Any]:
    """Load theatre display/filter data in batches, without following reverse relationships."""
    with get_session() as session:
        resolved_id = resolve_id(session, EntityType.ORGANIZATION, UUID(entity_id))
        production_relation = cast(InstrumentedAttribute, Organization.productions)
        filters = (verified_organization_filter(),) if verified_only else ()
        if focused:
            filters += (entity_filter(Organization),)
            production_relation = production_relation.and_(production_filter())
        owner_filters = [with_loader_criteria(Organization, entity_filter(Organization))] if focused else []
        productions = selectinload(production_relation)
        organization = session.exec(
            select(Organization)
            .where(Organization.id == resolved_id, *filters)
            .options(
                raiseload("*"),
                productions.selectinload(cast(InstrumentedAttribute, Production.memberships)).joinedload(
                    cast(InstrumentedAttribute, ProductionMembership.person)
                ),
                productions.selectinload(cast(InstrumentedAttribute, Production.texts))
                .selectinload(cast(InstrumentedAttribute, Text.contributions))
                .joinedload(cast(InstrumentedAttribute, TextContribution.person)),
                productions.selectinload(cast(InstrumentedAttribute, Production.performances))
                .joinedload(cast(InstrumentedAttribute, Performance.venue))
                .joinedload(cast(InstrumentedAttribute, Venue.organization)),
                selectinload(cast(InstrumentedAttribute, Organization.memberships)).joinedload(
                    cast(InstrumentedAttribute, OrganizationMembership.person)
                ),
                selectinload(cast(InstrumentedAttribute, Organization.alternative_names)),
                *owner_filters,
            )
        ).one_or_none()
        if organization is None:
            raise EntityNotFoundError("Organization not found")
        quality_checks = session.exec(
            select(OrganizationSeasonCheck)
            .where(OrganizationSeasonCheck.organization_id == resolved_id)
            .order_by(col(OrganizationSeasonCheck.season_start_year))
        ).all()
        season_people, season_productions = season_entries(session, resolved_id)
        people_ids: set[UUID] = set()
        if focused:
            person_candidates = {membership.person_id for membership in organization.memberships} | {
                UUID(row["person_id"]) for row in season_people
            }
            production_candidates = {UUID(row["production_id"]) for row in season_productions}
            people_ids = set(
                session.exec(select(Person.id).where(col(Person.id).in_(person_candidates), entity_filter(Person)))
            )
            production_ids = set(
                session.exec(
                    select(Production.id).where(col(Production.id).in_(production_candidates), production_filter())
                )
            )
            season_people = [row for row in season_people if UUID(row["person_id"]) in people_ids]
            season_productions = [row for row in season_productions if UUID(row["production_id"]) in production_ids]
        card_tags = production_card_tags(session, organization.productions)
        played_venues = (
            select(Performance.venue_id)
            .join(Production, col(Production.id) == col(Performance.production_id))
            .where(Production.organization_id == resolved_id)
        )
        if focused:
            played_venues = played_venues.where(production_filter())
        venues = session.exec(
            select(Venue)
            .where(
                (col(Venue.organization_id) == resolved_id)
                | col(Venue.id).in_(
                    select(OrganizationVenue.venue_id).where(OrganizationVenue.organization_id == resolved_id)
                )
                | col(Venue.id).in_(played_venues)
            )
            .options(selectinload(cast(InstrumentedAttribute, Venue.organization)), *owner_filters)
            .order_by(col(Venue.name), col(Venue.id))
        ).all()
        form_matches = session.exec(
            select(ProductionTag.production_id, ProductionTag.tag_code)
            .join(Production, col(Production.id) == col(ProductionTag.production_id))
            .join(Tag, col(Tag.code) == col(ProductionTag.tag_code))
            .where(
                Production.organization_id == resolved_id,
                Tag.facet == "form",
                ProductionTag.status == TagStatus.PUBLISHED,
            )
        ).all()
        forms: dict[UUID, list[str]] = {}
        for production_id, code in form_matches:
            forms.setdefault(production_id, []).append(code)
        entries = [
            {
                **_snapshot(production),
                "card_tags": card_tags[production.id],
                "form_codes": forms.get(production.id, []),
                "performances": [_performance_snapshot(performance) for performance in production.performances],
                "memberships": [
                    {**_snapshot(membership), "person": _snapshot(membership.person)}
                    for membership in production.memberships
                ],
                "texts": [_text_snapshot(text) for text in production.texts],
            }
            for production in organization.productions
        ]
        return {
            **_public_snapshot(organization),
            "physical_venues": [_venue_snapshot(venue) for venue in venues],
            "season_checks": [
                {
                    "season_start_year": check.season_start_year,
                    "checked_at": check.checked_at.isoformat(),
                    "evidence": check.evidence,
                }
                for check in quality_checks
            ],
            "season_people": season_people,
            "season_productions": season_productions,
            "alternative_names": [_snapshot(name) for name in organization.alternative_names],
            "productions": entries,
            "memberships": [
                {**_snapshot(membership), "person": _snapshot(membership.person)}
                for membership in organization.memberships
                if not focused or membership.person.id in people_ids
            ],
            "sources": [_snapshot(source) for source in organization.sources],
        }


type CatalogModel = type[Organization | Production | Person | Text]


def _catalog_count_columns(
    model: CatalogModel, focused: bool
) -> tuple[ColumnElement[Any] | Mapped[Any], ColumnElement[Any], ColumnElement[bool]]:
    if model is Person and focused:
        eligible = select(Production.id).where(production_filter())
        credits = (
            select(ProductionMembership.person_id, ProductionMembership.production_id)
            .where(col(ProductionMembership.production_id).in_(eligible))
            .union(
                select(TextContribution.person_id, ProductionText.production_id)
                .join(ProductionText, col(ProductionText.text_id) == col(TextContribution.text_id))
                .where(col(ProductionText.production_id).in_(eligible))
            )
            .subquery()
        )
        return credits.c.person_id, func.count(credits.c.production_id), true()
    if model is Person:
        return (
            col(ProductionMembership.person_id),
            func.count(col(ProductionMembership.production_id).distinct()),
            true(),
        )
    if model is Text:
        scope = (
            col(ProductionText.production_id).in_(select(Production.id).where(production_filter()))
            if focused
            else true()
        )
        return col(ProductionText.text_id), func.count(col(ProductionText.production_id).distinct()), scope
    return col(Production.organization_id), func.count(col(Production.id)), production_filter() if focused else true()


def catalog_theatre_locations(
    search: str, filters: Sequence[ColumnElement[bool]], *, focused: bool = False
) -> list[dict[str, Any]]:
    """Return mapped theatres matching the same search and filters as the catalog."""
    matches = _matching_entities(Organization, search, filters, production_context=True, focused=focused)
    with get_session() as session:
        configure_search(session, search)
        rows = session.exec(matches).all()
        return [
            {
                "id": str(row.id),
                "name": row.name,
                "city": row.address_locality or "",
                "lat": row.latitude,
                "lon": row.longitude,
            }
            for row in rows
            if row.latitude is not None
            and row.longitude is not None
            and -90 <= row.latitude <= 90
            and -180 <= row.longitude <= 180
        ]


def catalog_page(
    model: CatalogModel,
    search: str,
    filters: Sequence[ColumnElement[bool]],
    *,
    limit: int,
    offset: int = 0,
    upcoming_from: datetime | None = None,
    sort_by: Literal["name", "premiere"] = "premiere",
    descending: bool = True,
    relevance: bool = False,
    focused: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch one public result page, ranking by distinct productions or premiere date."""
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("Invalid catalog page bounds")
    if sort_by not in {"name", "premiere"}:
        raise ValueError("Invalid catalog sort field")
    stmt = _matching_entities(model, search, filters, production_context=True, focused=focused)
    search_label = col(getattr(model, "title" if model is Text else "name"))
    priority = (public_search_rank(search_label, search),) if relevance and search.strip() else ()
    if model is Production:
        premiere = col(Production.premiere)
        if upcoming_from is not None:
            stmt = stmt.where(
                premiere >= upcoming_from,
                col(Production.premiere_precision).in_([DatePrecision.DAY, DatePrecision.MINUTE]),
            )
        sort_column = col(Production.name) if sort_by == "name" else premiere
        order = (
            premiere.asc()
            if upcoming_from is not None
            else (sort_column.desc() if descending else sort_column.asc()).nulls_last()
        )
        with get_session() as session:
            configure_search(session, search)
            total = session.exec(select(func.count()).select_from(stmt.order_by(None).subquery())).one()
            rows = session.exec(
                stmt.order_by(None)
                .order_by(*priority, order, col(Production.name), col(Production.id))
                .options(selectinload(cast(InstrumentedAttribute, Production.organization)))
                .limit(limit)
                .offset(offset)
            ).all()
            card_tags = production_card_tags(session, [row for row in rows if isinstance(row, Production)])
            return [
                _public_snapshot(row)
                | {
                    "organization": _public_snapshot(row.organization) if row.organization else None,
                    "card_tags": card_tags[row.id],
                }
                for row in rows
                if isinstance(row, Production)
            ], total

    entity_id = col(model.id)
    owner, count, scope = _catalog_count_columns(model, focused)
    matches = stmt.order_by(None).subquery()
    all_matches = matches
    label = matches.c.title if model is Text else matches.c.name
    priority = (public_search_rank(label, search),) if relevance and search.strip() else ()
    if sort_by == "name":
        matches = (
            sa_select(matches)
            .order_by(*priority, label.desc() if descending else label.asc(), matches.c.id)
            .limit(limit)
            .offset(offset)
            .cte("catalog_name_page")
        )
        label = matches.c.title if model is Text else matches.c.name
        priority = (public_search_rank(label, search),) if relevance and search.strip() else ()
    count_stmt = select(owner.label("owner"), count.label("count")).where(owner.is_not(None), scope)
    if sort_by == "name" or search.strip() or filters:
        count_stmt = count_stmt.where(owner.in_(select(matches.c.id)))
    counts = count_stmt.group_by(owner).subquery()
    production_count = func.coalesce(counts.c.count, 0)
    ordering = (
        (label.desc() if descending else label.asc(), entity_id)
        if sort_by == "name"
        else (production_count.desc() if descending else production_count.asc(), label, entity_id)
    )
    with get_session() as session:
        configure_search(session, search)
        total = session.exec(select(func.count()).select_from(all_matches)).one()
        page = (
            select(model, production_count)
            .join(matches, entity_id == matches.c.id)
            .outerjoin(counts, entity_id == counts.c.owner)
            .order_by(*priority, *ordering)
        )
        if sort_by != "name":
            page = page.limit(limit).offset(offset)
        if model is Text:
            page = page.options(
                selectinload(cast(InstrumentedAttribute, Text.contributions)).selectinload(
                    cast(InstrumentedAttribute, TextContribution.person)
                )
            )
        rows = session.exec(page).all()
        return [
            (_text_snapshot(row) if isinstance(row, Text) else _public_snapshot(row)) | {"production_count": count}
            for row, count in rows
        ], total


_LINEAGE_RANK = {
    LineageRelation.TRANSLATION.value: 0,
    LineageRelation.ADAPTATION.value: 1,
    LineageRelation.BASED_ON.value: 2,
}


@dataclass(frozen=True, slots=True)
class TextLineageIndex:
    """Cached lineage topology and production totals for fast text-family browsing."""

    members_by_root: dict[UUID, tuple[tuple[UUID, str], ...]]
    roots_by_member: dict[UUID, tuple[UUID, ...]]
    direct_counts: dict[UUID, int]
    family_counts: dict[UUID, int]
    # Root IDs with total_productions > 0, ordered by (-count, str(id)).
    nonzero_root_counts: tuple[tuple[UUID, int], ...]
    # Roots with 0 direct productions but > 0 productions via linked texts.
    family_only_nonzero_roots: frozenset[UUID]
    derived_ids: frozenset[UUID]
    root_total: int


def _collect_root_members(root_id: UUID, children_of: dict[UUID, list[tuple[UUID, str]]]) -> dict[UUID, str]:
    """BFS descendants of one root, keeping the tightest effective lineage relation per node."""
    best_rel: dict[UUID, str] = {}
    queue: deque[tuple[UUID, str | None]] = deque([(root_id, None)])
    while queue:
        node_id, path_rel = queue.popleft()
        for child_id, edge_rel in children_of.get(node_id, ()):
            if child_id == root_id:
                continue
            eff_rel = edge_rel if path_rel is None or _LINEAGE_RANK[edge_rel] >= _LINEAGE_RANK[path_rel] else path_rel
            prev = best_rel.get(child_id)
            if prev is None or _LINEAGE_RANK[eff_rel] < _LINEAGE_RANK[prev]:
                best_rel[child_id] = eff_rel
                queue.append((child_id, eff_rel))
    return best_rel


def _nonzero_root_ranking(
    direct_counts: dict[UUID, int], family_counts: dict[UUID, int], derived_ids: set[UUID]
) -> tuple[tuple[tuple[UUID, int], ...], frozenset[UUID]]:
    nonzero_map = {
        text_id: family_counts.get(text_id, count)
        for text_id, count in direct_counts.items()
        if count > 0 and text_id not in derived_ids
    }
    family_only_nonzero: set[UUID] = set()
    for root_id, count in family_counts.items():
        if count > 0:
            nonzero_map[root_id] = count
            if direct_counts.get(root_id, 0) == 0:
                family_only_nonzero.add(root_id)
    ranked = tuple(sorted(nonzero_map.items(), key=lambda item: (-item[1], str(item[0]))))
    return ranked, frozenset(family_only_nonzero)


def build_text_lineage_index(*, focused: bool = False) -> TextLineageIndex:
    """Load lineage edges, per-text production counts, and root total in three index-backed queries."""
    with get_session() as session:
        edge_stmt = select(TextLineage.source_text_id, TextLineage.derived_text_id, TextLineage.relation)
        if focused:
            visible = select(Text.id).where(entity_filter(Text))
            edge_stmt = edge_stmt.where(
                col(TextLineage.source_text_id).in_(visible),
                col(TextLineage.derived_text_id).in_(visible),
            )
        edges = list(session.exec(edge_stmt).all())

        count_stmt = select(col(ProductionText.text_id), func.count(col(ProductionText.production_id).distinct()))
        if focused:
            count_stmt = count_stmt.where(
                col(ProductionText.production_id).in_(select(Production.id).where(production_filter()))
            )
        direct_counts = {
            text_id: count
            for text_id, count in session.exec(count_stmt.group_by(col(ProductionText.text_id)))
            if text_id is not None
        }

        total_stmt = select(func.count(col(Text.id)))
        if focused:
            total_stmt = total_stmt.where(entity_filter(Text))
        total_texts = session.exec(total_stmt).one()

    children_of: dict[UUID, list[tuple[UUID, str]]] = {}
    derived_ids: set[UUID] = set()
    sources: set[UUID] = set()
    for source_id, derived_id, relation in edges:
        children_of.setdefault(source_id, []).append((derived_id, LineageRelation(relation).value))
        derived_ids.add(derived_id)
        sources.add(source_id)

    members_by_root: dict[UUID, tuple[tuple[UUID, str], ...]] = {}
    roots_by_member_acc: dict[UUID, list[UUID]] = {}
    family_counts: dict[UUID, int] = {}
    for root_id in sources - derived_ids:
        best_rel = _collect_root_members(root_id, children_of)
        if not best_rel:
            continue
        members_by_root[root_id] = tuple(best_rel.items())
        for member_id in best_rel:
            roots_by_member_acc.setdefault(member_id, []).append(root_id)
        family_counts[root_id] = direct_counts.get(root_id, 0) + sum(
            direct_counts.get(member_id, 0) for member_id in best_rel
        )

    nonzero_root_counts, family_only_nonzero = _nonzero_root_ranking(direct_counts, family_counts, derived_ids)
    return TextLineageIndex(
        members_by_root=members_by_root,
        roots_by_member={member_id: tuple(roots) for member_id, roots in roots_by_member_acc.items()},
        direct_counts=direct_counts,
        family_counts=family_counts,
        nonzero_root_counts=nonzero_root_counts,
        family_only_nonzero_roots=family_only_nonzero,
        derived_ids=frozenset(derived_ids),
        root_total=max(0, total_texts - len(derived_ids)),
    )


def _fetch_titles(session: Session, text_ids: Sequence[UUID]) -> dict[UUID, str]:
    titles: dict[UUID, str] = {}
    for batch in batched(text_ids, 400, strict=False):
        titles.update(session.exec(select(Text.id, Text.title).where(col(Text.id).in_(batch))).all())
    return titles


def _slice_ranked_roots(
    session: Session,
    ranked_counts: Sequence[tuple[UUID, int]],
    *,
    offset: int,
    limit: int,
    descending: bool,
) -> list[UUID]:
    """Return [offset:offset+limit] from count-sorted roots, fetching titles only for tie buckets."""
    if not ranked_counts or offset >= len(ranked_counts) or limit <= 0:
        return []
    end = min(offset + limit, len(ranked_counts))
    start_count = ranked_counts[offset][1]
    end_count = ranked_counts[end - 1][1]

    # Expand to full count buckets at the start and end boundaries for deterministic title tie-breaking.
    bucket_start = offset
    while bucket_start > 0 and ranked_counts[bucket_start - 1][1] == start_count:
        bucket_start -= 1
    bucket_end = end
    while bucket_end < len(ranked_counts) and ranked_counts[bucket_end][1] == end_count:
        bucket_end += 1

    window = ranked_counts[bucket_start:bucket_end]
    titles = _fetch_titles(session, [rid for rid, _ in window])
    sorted_window = sorted(
        ((rid, count, titles.get(rid, "")) for rid, count in window),
        key=lambda item: (-item[1] if descending else item[1], item[2].casefold(), str(item[0])),
    )
    local_start = offset - bucket_start
    return [rid for rid, _, _ in sorted_window[local_start : local_start + limit]]


def _unfiltered_zero_prod_roots(
    session: Session,
    index: TextLineageIndex,
    *,
    offset: int,
    limit: int,
    focused: bool,
) -> list[UUID]:
    """Page through 0-production root texts using anti-joins on indexed foreign keys."""
    if limit <= 0:
        return []
    is_derived = exists(select(1).where(col(TextLineage.derived_text_id) == col(Text.id)))
    prod_where = [col(ProductionText.text_id) == col(Text.id)]
    if focused:
        prod_where.append(col(ProductionText.production_id).in_(select(Production.id).where(production_filter())))
    has_direct_prod = exists(select(1).where(*prod_where))

    stmt = select(Text.id).where(~is_derived, ~has_direct_prod)
    if focused:
        stmt = stmt.where(entity_filter(Text))
    if index.family_only_nonzero_roots:
        stmt = stmt.where(col(Text.id).not_in(index.family_only_nonzero_roots))
    stmt = stmt.order_by(func.lower(col(Text.title)), col(Text.id)).limit(limit).offset(offset)
    return list(session.exec(stmt).all())


def _text_card_snapshot(text: Text) -> dict[str, Any]:
    """Serialize only the fields rendered in the text catalog card."""
    return {
        "id": str(text.id),
        "title": text.title,
        "subtitle": text.subtitle,
        "genre": text.genre,
        "languages": list(text.languages or ()),
        "total_cast_min": text.total_cast_min,
        "total_cast_max": text.total_cast_max,
        "suggested_min_age": text.suggested_min_age,
        "contributions": [
            {
                "role": contribution.role,
                "person": {"id": str(contribution.person.id), "name": contribution.person.name},
            }
            for contribution in text.contributions
            if contribution.person is not None
        ],
    }


def _unfiltered_text_family_roots(
    session: Session,
    index: TextLineageIndex,
    *,
    limit: int,
    offset: int,
    sort_by: Literal["name", "premiere"],
    descending: bool,
    focused: bool,
) -> tuple[list[UUID], int]:
    total = index.root_total
    if total == 0 or offset >= total:
        return [], total
    if sort_by == "name":
        is_derived = exists(select(1).where(col(TextLineage.derived_text_id) == col(Text.id)))
        stmt = select(Text.id).where(~is_derived)
        if focused:
            stmt = stmt.where(entity_filter(Text))
        order = (
            (col(Text.title).desc(), col(Text.id).desc()) if descending else (col(Text.title).asc(), col(Text.id).asc())
        )
        return list(session.exec(stmt.order_by(*order).limit(limit).offset(offset)).all()), total
    if descending:
        nonzero_len = len(index.nonzero_root_counts)
        if offset >= nonzero_len:
            return (
                _unfiltered_zero_prod_roots(session, index, offset=offset - nonzero_len, limit=limit, focused=focused),
                total,
            )
        page_ids = _slice_ranked_roots(session, index.nonzero_root_counts, offset=offset, limit=limit, descending=True)
        if len(page_ids) < limit:
            page_ids.extend(
                _unfiltered_zero_prod_roots(session, index, offset=0, limit=limit - len(page_ids), focused=focused)
            )
        return page_ids, total
    zero_total = max(0, total - len(index.nonzero_root_counts))
    asc_nonzero = list(reversed(index.nonzero_root_counts))
    if offset >= zero_total:
        return _slice_ranked_roots(
            session, asc_nonzero, offset=offset - zero_total, limit=limit, descending=False
        ), total
    page_ids = _unfiltered_zero_prod_roots(session, index, offset=offset, limit=limit, focused=focused)
    if len(page_ids) < limit:
        page_ids.extend(
            _slice_ranked_roots(session, asc_nonzero, offset=0, limit=limit - len(page_ids), descending=False)
        )
    return page_ids, total


def _direct_field_hit_ids(session: Session, candidate_ids: set[UUID], terms: Sequence[str]) -> set[UUID]:
    """Identify which candidate texts have a non-fuzzy substring match in TextTitle or Person.name."""
    if not candidate_ids or not terms:
        return set()
    by_text: dict[UUID, list[str]] = {}
    for batch in batched(candidate_ids, 400, strict=False):
        for text_id, alias in session.exec(
            select(TextTitle.text_id, TextTitle.title).where(col(TextTitle.text_id).in_(batch))
        ).all():
            by_text.setdefault(text_id, []).append(fold_search(alias))
        for text_id, name in session.exec(
            select(TextContribution.text_id, Person.name)
            .join(Person, col(Person.id) == col(TextContribution.person_id))
            .where(col(TextContribution.text_id).in_(batch))
        ).all():
            by_text.setdefault(text_id, []).append(fold_search(name))
    return {text_id for text_id, values in by_text.items() if all(any(term in val for val in values) for term in terms)}


def _title_match_tier(title_folded: str, joined_terms: str, terms: Sequence[str]) -> int | None:
    """Return 0 (exact), 1 (whole-word), 2 (substring) for a title, or None if not a direct title match."""
    if title_folded == joined_terms:
        return 0
    if all(re.search(rf"(^|\W){re.escape(term)}(\W|$)", title_folded) for term in terms):
        return 1
    if all(term in title_folded for term in terms):
        return 2
    return None


def _rank_text_family_roots(
    session: Session,
    index: TextLineageIndex,
    matched_by_root: dict[UUID, set[UUID]],
    titles: dict[UUID, str],
    search: str,
    *,
    descending: bool,
) -> list[UUID]:
    """Rank matched roots: main title (exact/word/substr) > main text fields > subcards > fuzzy."""
    parsed = parse_search(search) if search.strip() else None
    terms = tuple(fold_search(term) for term in (parsed.terms if parsed else ()))
    if not terms:
        return sorted(
            matched_by_root,
            key=lambda rid: (
                -(index.family_counts.get(rid, index.direct_counts.get(rid, 0)))
                if descending
                else index.family_counts.get(rid, index.direct_counts.get(rid, 0)),
                titles.get(rid, "").casefold(),
                str(rid),
            ),
        )

    joined = " ".join(terms)
    all_matched_ids = {tid for tids in matched_by_root.values() for tid in tids}
    missing_titles = [tid for tid in (all_matched_ids | matched_by_root.keys()) if tid not in titles]
    if missing_titles:
        titles.update(_fetch_titles(session, missing_titles))

    title_tiers: dict[UUID, int | None] = {
        tid: _title_match_tier(fold_search(titles.get(tid, "")), joined, terms)
        for tid in all_matched_ids | matched_by_root.keys()
    }
    non_title_candidates = {tid for tid in all_matched_ids if title_tiers.get(tid) is None}
    field_hits = _direct_field_hit_ids(session, non_title_candidates, terms)

    def sort_key(root_id: UUID) -> tuple[int, int, str, str]:
        matched_set = matched_by_root[root_id]
        root_title_tier = title_tiers.get(root_id)
        if root_title_tier is not None:
            tier = root_title_tier
        elif root_id in field_hits:
            tier = 3
        elif any(tid != root_id and (title_tiers.get(tid) is not None or tid in field_hits) for tid in matched_set):
            tier = 4
        else:
            tier = 5
        prods = index.family_counts.get(root_id, index.direct_counts.get(root_id, 0))
        return (
            tier if descending else -tier,
            -prods if descending else prods,
            titles.get(root_id, "").casefold(),
            str(root_id),
        )

    return sorted(matched_by_root, key=sort_key)


def _filtered_text_family_roots(
    session: Session,
    index: TextLineageIndex,
    search: str,
    filters: Sequence[ColumnElement[bool]],
    *,
    limit: int,
    offset: int,
    sort_by: Literal["relevance", "name", "premiere"],
    descending: bool,
    focused: bool,
) -> tuple[list[UUID], int, dict[UUID, set[UUID]]]:
    configure_search(session, search)
    matches = (
        _matching_entities(Text, search, filters, production_context=True, focused=focused).order_by(None).subquery()
    )
    if sort_by == "relevance":
        matched_rows = list(session.exec(select(matches.c.id, matches.c.title)).all())
        if not matched_rows:
            return [], 0, {}
        titles = dict(matched_rows)
        matched_ids = [text_id for text_id, _ in matched_rows]
    else:
        matched_ids = list(session.exec(select(matches.c.id)).all())
        if not matched_ids:
            return [], 0, {}
        titles = {}

    matched_by_root: dict[UUID, set[UUID]] = {}
    for text_id in matched_ids:
        for root_id in index.roots_by_member.get(text_id, (text_id,)):
            matched_by_root.setdefault(root_id, set()).add(text_id)

    total = len(matched_by_root)
    if offset >= total:
        return [], total, matched_by_root

    if sort_by == "relevance":
        ordered = _rank_text_family_roots(session, index, matched_by_root, titles, search, descending=descending)
        return ordered[offset : offset + limit], total, matched_by_root

    if sort_by == "name":
        root_ids = list(matched_by_root)
        if len(root_ids) <= 2000:
            order = (
                (col(Text.title).desc(), col(Text.id).desc())
                if descending
                else (col(Text.title).asc(), col(Text.id).asc())
            )
            page_ids = list(
                session.exec(
                    select(Text.id).where(col(Text.id).in_(root_ids)).order_by(*order).limit(limit).offset(offset)
                ).all()
            )
            return page_ids, total, matched_by_root
        titles = _fetch_titles(session, root_ids)
        ordered = sorted(root_ids, key=lambda rid: (titles.get(rid, "").casefold(), str(rid)), reverse=descending)
        return ordered[offset : offset + limit], total, matched_by_root

    ranked = sorted(
        ((rid, index.family_counts.get(rid, index.direct_counts.get(rid, 0))) for rid in matched_by_root),
        key=lambda item: (-item[1] if descending else item[1], str(item[0])),
    )
    return (
        _slice_ranked_roots(session, ranked, offset=offset, limit=limit, descending=descending),
        total,
        matched_by_root,
    )


def _hydrate_text_family_cards(
    session: Session,
    index: TextLineageIndex,
    page_root_ids: Sequence[UUID],
    matched_by_root: dict[UUID, set[UUID]],
) -> list[dict[str, Any]]:
    needed_ids = set(page_root_ids)
    for root_id in page_root_ids:
        needed_ids.update(member_id for member_id, _ in index.members_by_root.get(root_id, ()))

    text_cols = tuple(
        cast(InstrumentedAttribute, attr)
        for attr in (
            Text.id,
            Text.title,
            Text.subtitle,
            Text.genre,
            Text.languages,
            Text.total_cast_min,
            Text.total_cast_max,
            Text.suggested_min_age,
        )
    )
    person_cols = (cast(InstrumentedAttribute, Person.id), cast(InstrumentedAttribute, Person.name))
    hydrated: dict[UUID, Text] = {}
    for batch in batched(needed_ids, 400, strict=False):
        rows = session.exec(
            select(Text)
            .where(col(Text.id).in_(batch))
            .options(
                load_only(*text_cols),
                selectinload(cast(InstrumentedAttribute, Text.contributions))
                .selectinload(cast(InstrumentedAttribute, TextContribution.person))
                .load_only(*person_cols),
            )
        ).all()
        for row in rows:
            hydrated[row.id] = row

    cards: list[dict[str, Any]] = []
    for root_id in page_root_ids:
        root_text = hydrated.get(root_id)
        if root_text is None:
            continue
        matched_set = matched_by_root.get(root_id, set())
        buckets: dict[str, list[dict[str, Any]]] = {
            LineageRelation.TRANSLATION.value: [],
            LineageRelation.ADAPTATION.value: [],
            LineageRelation.BASED_ON.value: [],
        }
        for member_id, rel in index.members_by_root.get(root_id, ()):
            member_text = hydrated.get(member_id)
            if member_text is not None:
                buckets[rel].append(
                    _text_card_snapshot(member_text)
                    | {
                        "production_count": index.direct_counts.get(member_id, 0),
                        "relation": rel,
                        "matched": member_id in matched_set,
                    }
                )
        for bucket in buckets.values():
            bucket.sort(
                key=lambda item: (not item["matched"], -item["production_count"], item["title"].casefold(), item["id"])
            )
        direct = index.direct_counts.get(root_id, 0)
        cards.append(
            _text_card_snapshot(root_text)
            | {
                "production_count": direct,
                "total_production_count": index.family_counts.get(root_id, direct),
                "matched": root_id in matched_set,
                "translations": buckets[LineageRelation.TRANSLATION.value],
                "adaptations": buckets[LineageRelation.ADAPTATION.value],
                "other_linked": buckets[LineageRelation.BASED_ON.value],
            }
        )
    return cards


def catalog_text_families_page(
    search: str,
    filters: Sequence[ColumnElement[bool]],
    *,
    limit: int,
    offset: int = 0,
    sort_by: Literal["relevance", "name", "premiere"] = "premiere",
    descending: bool = True,
    focused: bool = False,
    lineage_index: TextLineageIndex | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Fetch one page of root texts with grouped lineage and rolled-up production totals."""
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("Invalid catalog page bounds")
    if sort_by not in {"relevance", "name", "premiere"}:
        raise ValueError("Invalid catalog sort field")

    index = lineage_index if lineage_index is not None else build_text_lineage_index(focused=focused)
    has_criteria = bool(search.strip() or filters)

    with get_session() as session:
        if has_criteria:
            page_root_ids, total, matched_by_root = _filtered_text_family_roots(
                session,
                index,
                search,
                filters,
                limit=limit,
                offset=offset,
                sort_by=sort_by,
                descending=descending,
                focused=focused,
            )
        else:
            effective_sort: Literal["name", "premiere"] = "premiere" if sort_by == "relevance" else sort_by
            page_root_ids, total = _unfiltered_text_family_roots(
                session,
                index,
                limit=limit,
                offset=offset,
                sort_by=effective_sort,
                descending=descending,
                focused=focused,
            )
            matched_by_root = {}
        if not page_root_ids:
            return [], total
        return _hydrate_text_family_cards(session, index, page_root_ids, matched_by_root), total


def text_family_cards(
    text_id: str,
    *,
    focused: bool = False,
    lineage_index: TextLineageIndex | None = None,
) -> list[dict[str, Any]]:
    """Return hydrated root-family card(s) containing text_id, reusing the cached lineage index."""
    uid = UUID(text_id)
    index = lineage_index if lineage_index is not None else build_text_lineage_index(focused=focused)
    root_ids = list(index.roots_by_member.get(uid, (uid,)))
    with get_session() as session:
        return _hydrate_text_family_cards(session, index, root_ids, {root_id: {uid} for root_id in root_ids})


def catalog_summary(
    model: CatalogModel, search: str, filters: Sequence[ColumnElement[bool]], *, focused: bool = False
) -> list[tuple[str, int]]:
    """Aggregate the whole filtered result set, independent of pagination."""
    matches = (
        _matching_entities(model, search, filters, production_context=True, focused=focused).order_by(None).subquery()
    )
    if model is Production:
        bucket = extract("year", matches.c.premiere)
        stmt = select(bucket, func.count()).where(matches.c.premiere.is_not(None)).group_by(bucket).order_by(bucket)
    else:
        fields: dict[CatalogModel, str] = {Organization: "address_country", Person: "nationality", Text: "genre"}
        field = fields[model]
        bucket = matches.c[field]
        count = func.count()
        stmt = select(bucket, count).where(func.length(bucket) > 0).group_by(bucket)
        stmt = stmt.order_by(count.desc(), bucket).limit(8)
    with get_session() as session:
        return [(str(label), count) for label, count in session.exec(stmt)]


def catalog_suggestions(
    model: CatalogModel, search: str, filters: Sequence[ColumnElement[bool]], *, focused: bool = False
) -> list[tuple[str, str]]:
    """Return up to five matching (label, entity ID) pairs, preferring prefix matches."""
    if len(search) < 2:
        return []
    stmt = _matching_entities(model, search, filters, production_context=True, focused=focused).order_by(None)
    matches = stmt.subquery()
    label = matches.c.title if model is Text else matches.c.name
    labels = select(label.label("label"), matches.c.id).where(func.lower(label) != search.lower()).distinct()
    if model is Text:
        variants = select(col(TextTitle.title).label("label"), col(TextTitle.text_id).label("id")).where(
            col(TextTitle.text_id).in_(select(matches.c.id)),
            col(TextTitle.title).icontains(search, autoescape=True),
            func.lower(col(TextTitle.title)) != search.lower(),
        )
        labels = labels.union(variants)
    names = labels.subquery()
    prefix_rank = case((names.c.label.istartswith(search, autoescape=True), 0), else_=1)
    with get_session() as session:
        configure_search(session, search)
        return [
            (label, str(entity_id))
            for label, entity_id in session.exec(
                select(names.c.label, names.c.id).order_by(prefix_rank, names.c.label, names.c.id).limit(5)
            )
        ]


def _include_performance_date(session: Session, performance: Performance, actor_id: str | None) -> None:
    writer = EntityWriter(session, actor_id)
    include_performance_date(writer, performance)
    writer.finish()


def _import_organization_venues(session: Session, organization: Organization, actor_id: str | None) -> None:
    if organization.venues:
        writer = EntityWriter(session, actor_id)
        _, conflict = import_venues(writer, organization, organization.venues)
        if conflict:
            raise ValueError("Spielstättendaten widersprechen vorhandenen Spielstätten.")
        writer.finish()


def _remove_unlisted_performances(
    session: Session, production: Production, dates: list[str], actor_id: str | None
) -> None:
    for performance in session.exec(select(Performance).where(Performance.production_id == production.id)).all():
        if performance.date not in dates:
            add_scd2_event(
                session,
                entity_name="performance",
                entity_id=str(performance.id),
                operation="delete",
                snapshot=_snapshot(performance),
                actor_id=actor_id,
            )
            session.delete(performance)


def create_entity[ModelT: SQLModel](
    model_cls: type[ModelT],
    *,
    payload: dict[str, Any],
    actor_id: str | None,
    source_links: list[dict] | None = None,
    get_if_exists: dict[str, Any] | None = None,
) -> ModelT:
    """Create a new entity, optionally checking for existing one by unique fields first.

    Args:
        model_cls: The SQLModel class of the entity to create.
        entity_name: A human-readable name for the entity type, used in audit logs.
        payload: The data for the new entity.
        actor_id: The ID of the user or system creating the entity, for audit logs.
        source_links: Optional list of source link dicts to attach to the entity.
        get_if_exists: Optional dict of field names and values to check for existing entity before creating a new one.

    Returns:
        The created (or existing) entity instance.
    """
    with get_session() as session:
        if QUALITY_FIELDS.intersection(payload):
            message = (
                "Organization assessments must use apply_quality_action"
                if model_cls is Organization
                else "Data quality fields must use a quality action"
            )
            raise ValueError(message)
        if model_cls is OrganizationSeasonCheck:
            raise ValueError("Season checks must use apply_quality_action")
        if get_if_exists:
            stmt = select(model_cls)
            for key, value in get_if_exists.items():
                stmt = stmt.where(getattr(model_cls, key) == value)
            matches = list(session.exec(stmt.limit(2)))
            if len(matches) > 1:
                raise ValueError(f"Multiple {model_cls.__name__} rows match get_if_exists fields")
            if matches:
                existing = matches[0]
                _attach_missing_sources(session, model_cls, _entity_id(existing), source_links)
                session.commit()
                session.refresh(existing)
                return existing

        entity = model_cls.model_validate(payload)
        if isinstance(entity, Performance):
            _include_performance_date(session, entity, actor_id)
        session.add(entity)
        session.flush()
        if isinstance(entity, Organization):
            _import_organization_venues(session, entity, actor_id)

        entity_id = _entity_id(entity)
        _attach_missing_sources(session, model_cls, entity_id, source_links)

        add_scd2_event(
            session,
            entity_name=model_cls.__name__.lower(),
            entity_id=entity_id,
            operation="insert",
            snapshot=_snapshot(entity),
            actor_id=actor_id,
        )
        session.commit()
        session.refresh(entity)
        return entity


def _attach_missing_sources[ModelT: SQLModel](
    session: Session,
    model_cls: type[ModelT],
    entity_id: str,
    source_links: list[dict] | None,
) -> None:
    """Attach source links that don't already exist on the entity."""
    for link in source_links or []:
        entity_type = getattr(model_cls, "_entity_type", None)
        if not isinstance(entity_type, EntityType):
            raise TypeError(f"{model_cls.__name__} cannot have sources attached")

        already_exists = session.exec(
            select(EntitySource).where(
                EntitySource.entity_type == entity_type,
                EntitySource.entity_id == entity_id,
                EntitySource.source_id == link["source_id"],
            )
        ).first()

        if already_exists:
            continue

        session.add(
            EntitySource(
                source_id=link["source_id"],
                entity_type=entity_type,
                entity_id=entity_id,
                external_id=link.get("external_id"),
                external_url=link.get("external_url"),
                external_title=link.get("external_title"),
            )
        )


def update_entity[ModelT: SQLModel](
    model_cls: type[ModelT],
    *,
    entity_id: str,
    payload: dict[str, Any],
    actor_id: str | None,
) -> ModelT:
    """Update an existing entity by id, recording the operation in SCD2 history."""
    with get_session() as session:
        entity = _update_entity(session, model_cls, entity_id, payload, actor_id)
        session.commit()
        session.refresh(entity)
        return entity


def _update_entity[ModelT: SQLModel](
    session: Session, model_cls: type[ModelT], entity_id: str, payload: dict[str, Any], actor_id: str | None
) -> ModelT:
    if QUALITY_FIELDS.intersection(payload):
        message = (
            "Organization assessments must use apply_quality_action"
            if model_cls is Organization
            else "Data quality fields must use a quality action"
        )
        raise ValueError(message)
    if model_cls is OrganizationSeasonCheck:
        raise ValueError("Season checks must use apply_quality_action")
    entity = session.get(model_cls, UUID(entity_id))
    if entity is None:
        raise ValueError(f"{model_cls.__name__} not found")

    data = entity.model_dump(mode="python")
    for field in getattr(model_cls, "date_fields", ()):
        if field in payload and f"{field}_precision" not in payload:
            data.pop(f"{field}_precision", None)
    validated = model_cls.model_validate({**data, **payload})
    if isinstance(validated, Performance):
        _include_performance_date(session, validated, actor_id)
    if isinstance(entity, Production) and isinstance(validated, Production) and "performance_dates" in payload:
        _remove_unlisted_performances(session, entity, validated.performance_dates, actor_id)
    changed_fields = set(payload)
    changed_fields.update(f"{field}_precision" for field in getattr(model_cls, "date_fields", ()) if field in payload)
    for key in changed_fields:
        setattr(entity, key, getattr(validated, key))
    session.add(entity)
    if isinstance(entity, Organization) and "venues" in payload and data.get("venues") != entity.venues:
        _import_organization_venues(session, entity, actor_id)

    add_scd2_event(
        session,
        entity_name=model_cls.__name__.lower(),
        entity_id=_entity_id(entity),
        operation="update",
        snapshot=_snapshot(entity),
        actor_id=actor_id,
    )
    return entity


def update_entities(
    model_cls: type[SQLModel],
    *,
    entity_ids: list[str],
    payload: dict[str, Any],
    actor_id: str | None,
    append_fields: set[str],
    remove_values: dict[str, list[str]] | None = None,
) -> None:
    """Apply a patch atomically; list deltas preserve values not shared by the selection."""
    with get_session() as session:
        for entity_id in entity_ids:
            entity = session.get(model_cls, UUID(entity_id))
            if entity is None:
                raise ValueError(f"{model_cls.__name__} not found")
            patch = dict(payload)
            for field in append_fields:
                current = getattr(entity, field)
                added = patch[field]
                if not isinstance(current, list) or not isinstance(added, list):
                    raise TypeError(f"{field} is not a list")
                removed = (remove_values or {}).get(field, [])
                patch[field] = list(dict.fromkeys([*(value for value in current if value not in removed), *added]))
            _update_entity(session, model_cls, entity_id, patch, actor_id)
        session.commit()


def _delete_production_text_links(session: Session, entity: SQLModel, actor_id: str | None) -> None:
    if not isinstance(entity, Production | Text):
        return
    link_col = ProductionText.production_id if isinstance(entity, Production) else ProductionText.text_id
    for link in session.exec(select(ProductionText).where(link_col == entity.id)).all():
        add_scd2_event(
            session,
            entity_name="productiontext",
            entity_id=str(link.id),
            operation="delete",
            snapshot=_snapshot(link),
            actor_id=actor_id,
        )
        session.delete(link)


def _check_organization_names(session: Session, entity: Organization) -> None:
    if session.exec(select(OrganizationName.id).where(OrganizationName.organization_id == entity.id)).first():
        raise ValueError("Weitere Namen zuerst entfernen, bevor dieses Theater gelöscht werden kann.")


def delete_entity[ModelT: SQLModel](  # ruff: ignore[complex-structure]
    model_cls: type[ModelT],
    *,
    entity_id: str,
    actor_id: str | None,
) -> None:
    """Delete an entity by id, recording the operation in SCD2 history."""
    if model_cls is OrganizationSeasonCheck:
        raise ValueError("Season checks must use apply_quality_action")
    with get_session() as session:
        entity = session.get(model_cls, UUID(entity_id))
        if entity is None:
            raise ValueError(f"{model_cls.__name__} not found")

        references = []
        if isinstance(entity, Organization):
            _check_organization_names(session, entity)
            references = [
                select(SeasonPerson.id).where(SeasonPerson.organization_id == entity.id),
                select(SeasonProduction.id).where(SeasonProduction.organization_id == entity.id),
                select(Venue.id).where(Venue.organization_id == entity.id),
                select(OrganizationVenue.id).where(OrganizationVenue.organization_id == entity.id),
            ]
        elif isinstance(entity, Person):
            references = [select(SeasonPerson.id).where(SeasonPerson.person_id == entity.id)]
        elif isinstance(entity, Production):
            references = [
                select(SeasonProduction.id).where(SeasonProduction.production_id == entity.id),
                select(Performance.id).where(Performance.production_id == entity.id),
            ]
        elif isinstance(entity, Venue):
            references = [
                select(OrganizationVenue.id).where(OrganizationVenue.venue_id == entity.id),
                select(Performance.id).where(Performance.venue_id == entity.id),
            ]
        if any(session.exec(statement).first() for statement in references):
            raise ValueError("Spielzeiteinträge, Vorstellungen oder verknüpfte Spielstätten zuerst entfernen.")

        if isinstance(entity, Organization):
            seasons = session.exec(
                select(OrganizationSeason).where(OrganizationSeason.organization_id == entity.id)
            ).all()
            for season in seasons:
                add_scd2_event(
                    session,
                    entity_name="organizationseason",
                    entity_id=str(season.id),
                    operation="delete",
                    snapshot=_snapshot(season),
                    actor_id=actor_id,
                )
                session.delete(season)
            checks = session.exec(
                select(OrganizationSeasonCheck).where(OrganizationSeasonCheck.organization_id == entity.id)
            ).all()
            for check in checks:
                add_scd2_event(
                    session,
                    entity_name="organizationseasoncheck",
                    entity_id=str(check.id),
                    operation="delete",
                    snapshot=_snapshot(check),
                    actor_id=actor_id,
                )
                session.delete(check)

        _delete_production_text_links(session, entity, actor_id)

        add_scd2_event(
            session,
            entity_name=model_cls.__name__.lower(),
            entity_id=_entity_id(entity),
            operation="delete",
            snapshot=_snapshot(entity),
            actor_id=actor_id,
        )
        session.delete(entity)
        session.commit()


def count_entities[ModelT: SQLModel](model_cls: type[ModelT]) -> int:
    """Count the number of entities of a given type."""
    with get_session() as session:
        return session.exec(select(func.count()).select_from(model_cls)).one()


def count_entities_many(*model_classes: type[SQLModel], focused: bool = False) -> dict[type[SQLModel], int]:
    """Count multiple entity types in one database round trip."""
    if not model_classes:
        return {}
    stmt = Select(
        *(
            select(func.count())
            .select_from(model_cls)
            .where(
                entity_filter(model_cls)
                if focused and model_cls in (Organization, Person, Production, Text)
                else true()
            )
            .scalar_subquery()
            for model_cls in model_classes
        )
    )
    with get_session() as session:
        values = session.exec(stmt).one()
    return dict(zip(model_classes, values, strict=True))
