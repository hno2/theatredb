"""Short-lived caches of detached, public data, never personal library or auth state."""

from collections.abc import Callable, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from threading import Lock
from typing import Any, Literal, Protocol, cast

import streamlit as st
from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement
from sqlmodel import SQLModel

from backend import entity_management, user_management
from backend.entity_management import CatalogModel
from backend.taxonomy import facet_options
from frontend.focus import focused


@dataclass
class _Revision:
    value: int = 0
    lock: Lock = field(default_factory=Lock)


_revision = _Revision()


@event.listens_for(Session, "after_commit")
def _committed(session: Session) -> None:
    if not session.in_nested_transaction():
        with _revision.lock:
            _revision.value += 1


class CachedRead[**P, R](Protocol):
    """Public read retaining Streamlit's explicit cache clearing."""

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Read a detached snapshot."""
        ...

    def clear(self) -> None:
        """Clear public read caches."""
        ...


def public_cache[**P, R](loader: Callable[P, R]) -> CachedRead[P, R]:
    """Share a 64-entry, 30-second public cache; local commits invalidate all loaders."""

    @st.cache_data(ttl=30, max_entries=64, show_spinner=False)
    def cached(loader_key: tuple[str, str], scope: tuple[int, int, bool], *args: P.args, **kwargs: P.kwargs) -> R:
        return loader(*args, **kwargs)

    @wraps(loader)
    def read(*args: P.args, **kwargs: P.kwargs) -> R:
        with _revision.lock:
            scope = (id(user_management._get_engine()), _revision.value, focused())
        return cached((loader.__module__, loader.__qualname__), scope, *args, **kwargs)

    result = cast(CachedRead[P, R], read)
    result.clear = cached.clear
    return result


@public_cache
def public_facet_options() -> dict[str, list[tuple[str, str]]]:
    """Share active taxonomy options across public filters."""
    with user_management.get_session() as session:
        return facet_options(session)


type FilterKey = tuple[tuple[str, MutableMapping[str, Any]], ...]


def _filter_key(filters: Sequence[ColumnElement[bool]]) -> FilterKey:
    dialect = user_management._get_engine().dialect
    compiled = (clause.compile(dialect=dialect) for clause in filters)
    return tuple((str(clause), clause.params) for clause in compiled)


def catalog_theatre_locations(search: str, filters: Sequence[ColumnElement[bool]]) -> list[dict[str, Any]]:
    """Cache map locations using the same filter identity as the catalog."""
    return _catalog_theatre_locations(search, filter_key=_filter_key(filters), _filters=filters)


@public_cache
def _catalog_theatre_locations(
    search: str, *, filter_key: FilterKey, _filters: Sequence[ColumnElement[bool]]
) -> list[dict[str, Any]]:
    return entity_management.catalog_theatre_locations(search, _filters, focused=focused())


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
) -> tuple[list[dict[str, Any]], int]:
    """Key SQL filters by compiled SQL and parameters, while executing the original clauses."""
    return _catalog_page(
        model,
        search,
        filter_key=_filter_key(filters),
        _filters=filters,
        limit=limit,
        offset=offset,
        upcoming_from=upcoming_from,
        sort_by=sort_by,
        descending=descending,
        relevance=relevance,
    )


@public_cache
def _catalog_page(
    model: CatalogModel,
    search: str,
    *,
    filter_key: FilterKey,
    _filters: Sequence[ColumnElement[bool]],
    limit: int,
    offset: int,
    upcoming_from: datetime | None,
    sort_by: Literal["name", "premiere"],
    descending: bool,
    relevance: bool,
) -> tuple[list[dict[str, Any]], int]:
    return entity_management.catalog_page(
        model,
        search,
        _filters,
        limit=limit,
        offset=offset,
        upcoming_from=upcoming_from,
        sort_by=sort_by,
        descending=descending,
        relevance=relevance,
        focused=focused(),
    )


@public_cache
def _text_lineage_index() -> entity_management.TextLineageIndex:
    """Cache the text lineage graph and production counts across catalog searches and pages."""
    return entity_management.build_text_lineage_index(focused=focused())


def catalog_text_families_page(
    search: str,
    filters: Sequence[ColumnElement[bool]],
    *,
    limit: int,
    offset: int = 0,
    sort_by: Literal["relevance", "name", "premiere"] = "premiere",
    descending: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Cache paginated root-text cards with their lineage and rolled-up production totals."""
    return _catalog_text_families_page(
        search,
        filter_key=_filter_key(filters),
        _filters=filters,
        limit=limit,
        offset=offset,
        sort_by=sort_by,
        descending=descending,
    )


@public_cache
def _catalog_text_families_page(
    search: str,
    *,
    filter_key: FilterKey,
    _filters: Sequence[ColumnElement[bool]],
    limit: int,
    offset: int,
    sort_by: Literal["relevance", "name", "premiere"],
    descending: bool,
) -> tuple[list[dict[str, Any]], int]:
    return entity_management.catalog_text_families_page(
        search,
        _filters,
        limit=limit,
        offset=offset,
        sort_by=sort_by,
        descending=descending,
        focused=focused(),
        lineage_index=_text_lineage_index(),
    )


@public_cache
def get_text_family_cards(text_id: str) -> list[dict[str, Any]]:
    """Cache the root-family lineage card(s) for a single text detail page."""
    return entity_management.text_family_cards(text_id, focused=focused(), lineage_index=_text_lineage_index())


def catalog_suggestions(
    model: CatalogModel, search: str, filters: Sequence[ColumnElement[bool]]
) -> list[tuple[str, str]]:
    """Cache bounded suggestions independently of result pages."""
    return _catalog_suggestions(model, search, filter_key=_filter_key(filters), _filters=filters)


@public_cache
def _catalog_suggestions(
    model: CatalogModel, search: str, *, filter_key: FilterKey, _filters: Sequence[ColumnElement[bool]]
) -> list[tuple[str, str]]:
    return entity_management.catalog_suggestions(model, search, _filters, focused=focused())


@public_cache
def get_entity_graph[ModelT: SQLModel](
    model_cls: type[ModelT], entity_id: str, *, max_depth: int = 3
) -> dict[str, Any]:
    """Reuse detached detail data without changing API or management reads."""
    return entity_management.get_entity_graph(model_cls, entity_id, max_depth=max_depth, focused=focused())


def get_people_productions(person_ids: list[str]) -> list[dict[str, Any]]:
    """Equivalent person sets share one cached production snapshot."""
    return _people_productions(tuple(sorted(set(person_ids))))


@public_cache
def get_person_works(person_id: str) -> list[dict[str, Any]]:
    """Cache a person's credited author and composer works."""
    return entity_management.get_person_works(person_id, focused=focused())


@public_cache
def _people_productions(person_ids: tuple[str, ...]) -> list[dict[str, Any]]:
    return entity_management.get_people_productions(list(person_ids), focused=focused())


@public_cache
def get_production_taxonomy(production_id: str) -> list[dict[str, Any]]:
    """Cache only published taxonomy assignments."""
    return entity_management.get_production_taxonomy(production_id)
