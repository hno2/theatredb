from datetime import date, datetime
from typing import Literal
from unittest.mock import Mock
from uuid import UUID

import pytest
import streamlit as st
from sqlalchemy import JSON, event, literal
from sqlmodel import Session, SQLModel, col, create_engine

from backend import entity_management, user_management
from backend.models import Organization, Person, Text
from frontend import public_data
from frontend.views import text as text_view


@pytest.fixture
def cache_db(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'cache.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    with Session(engine) as session:
        people = [Person(name=name) for name in ("Alpha", "Beta", "Gamma")]
        session.add_all(people)
        session.commit()
        ids = [str(person.id) for person in people]
    queries = []

    @event.listens_for(engine, "before_cursor_execute")
    def executed(*args: object):
        queries.append(args[2])

    yield engine, ids, queries
    st.cache_data.clear()
    engine.dispose()


def test_catalog_cache_keys_and_independent_snapshots(cache_db) -> None:
    _, _, queries = cache_db
    rows, total = public_data.catalog_page(
        Person, "", [col(Person.name) != "Gamma"], limit=1, sort_by="name", descending=False
    )
    assert total == 2 and rows[0]["name"] == "Alpha"
    assert queries
    rows[0]["name"] = "Client mutation"
    queries.clear()
    again, _ = public_data.catalog_page(
        Person, "", [col(Person.name) != "Gamma"], limit=1, sort_by="name", descending=False
    )
    assert not queries
    assert again[0]["name"] == "Alpha"

    def page(
        query: str = "",
        excluded: str = "Gamma",
        *,
        limit: int = 1,
        offset: int = 0,
        descending: bool = False,
        sort_by: Literal["name", "premiere"] = "name",
        relevance: bool = False,
        upcoming_from: datetime | None = None,
    ):
        return public_data.catalog_page(
            Person,
            query,
            [col(Person.name) != excluded],
            limit=limit,
            offset=offset,
            descending=descending,
            sort_by=sort_by,
            relevance=relevance,
            upcoming_from=upcoming_from,
        )

    variants = [
        lambda: page(excluded="Beta"),
        lambda: page(offset=1),
        lambda: page(limit=2),
        lambda: page(descending=True),
        lambda: page(sort_by="premiere"),
        lambda: page("Alpha"),
        lambda: page("Alpha", relevance=True),
        lambda: page(upcoming_from=datetime(2026, 1, 1)),
    ]
    for read in variants:
        queries.clear()
        read()
        assert queries


def test_postgresql_json_filters_have_distinct_cache_keys(cache_db, monkeypatch) -> None:
    engine = create_engine("postgresql+psycopg://")
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    page = Mock(return_value=([], 0))
    suggestions = Mock(return_value=[])
    locations = Mock(return_value=[])
    monkeypatch.setattr(entity_management, "catalog_page", page)
    monkeypatch.setattr(entity_management, "catalog_suggestions", suggestions)
    monkeypatch.setattr(entity_management, "catalog_theatre_locations", locations)

    def filters(value: str):
        return [entity_management.json_field_filter(Text, "languages", [value])]

    for value in ("de", "de", "en"):
        public_data.catalog_page(Text, "", filters(value), limit=10)
        public_data.catalog_suggestions(Text, "", filters(value))
        public_data.catalog_theatre_locations("", filters(value))
    assert page.call_count == suggestions.call_count == locations.call_count == 2

    first = [col(Organization.tags) == literal(["one"], type_=JSON)]
    second = [col(Organization.tags) == literal(["two"], type_=JSON)]
    assert public_data._filter_key(first) != public_data._filter_key(second)
    engine.dispose()


def test_commit_invalidates_graph_and_rollback_preserves_cache(cache_db) -> None:
    engine, ids, queries = cache_db
    assert public_data.get_entity_graph(Person, ids[0], max_depth=0)["name"] == "Alpha"
    queries.clear()
    assert public_data.get_entity_graph(Person, ids[0], max_depth=0)["name"] == "Alpha"
    assert not queries
    with Session(engine) as session:
        person = session.get(Person, UUID(ids[0]))
        assert person is not None
        person.name = "Changed"
        session.add(person)
        session.commit()
    queries.clear()
    assert public_data.get_entity_graph(Person, ids[0], max_depth=0)["name"] == "Changed"
    assert queries
    with Session(engine) as session:
        person = session.get(Person, UUID(ids[0]))
        assert person is not None
        person.name = "Rolled back"
        session.add(person)
        session.flush()
        session.rollback()
    queries.clear()
    assert public_data.get_entity_graph(Person, ids[0], max_depth=0)["name"] == "Changed"
    assert not queries


def test_nested_commit_does_not_invalidate_until_outer_commit(cache_db) -> None:
    engine, _, _ = cache_db
    calls = []

    @public_data.public_cache
    def read():
        calls.append(True)
        return "public"

    read()
    with Session(engine) as session, session.begin():
        with session.begin_nested():
            pass
        read()
        assert len(calls) == 1
    read()
    assert len(calls) == 2


def test_loaders_with_identical_arguments_do_not_share_results(cache_db) -> None:
    @public_data.public_cache
    def first(identifier: str):
        return {"first": identifier}

    @public_data.public_cache
    def second(identifier: str):
        return {"second": identifier}

    assert first("same") == {"first": "same"}
    assert second("same") == {"second": "same"}
    assert first("same") == {"first": "same"}


def test_cache_is_database_scoped(cache_db, monkeypatch, tmp_path) -> None:
    assert public_data.catalog_page(Person, "", [], limit=1)[1] == 3
    other = create_engine(f"sqlite:///{tmp_path / 'other.db'}")
    SQLModel.metadata.create_all(other)
    monkeypatch.setattr(user_management, "_get_engine", lambda: other)
    try:
        assert public_data.catalog_page(Person, "", [], limit=1) == ([], 0)
    finally:
        other.dispose()


def test_person_sets_and_staging_dates_are_cache_keys(cache_db, monkeypatch) -> None:
    _, ids, _ = cache_db
    people = Mock(return_value=[{"id": "public"}])
    monkeypatch.setattr(entity_management, "get_people_productions", people)
    assert public_data.get_people_productions(ids + ids) == [{"id": "public"}]
    assert public_data.get_people_productions(list(reversed(ids))) == [{"id": "public"}]
    people.assert_called_once_with(sorted(ids), focused=False)
    staging = Mock(return_value=[])
    monkeypatch.setattr(text_view.library, "stagings", staging)
    text_view._stagings(UUID(ids[0]), date(2026, 1, 1))
    text_view._stagings(UUID(ids[0]), date(2026, 1, 1))
    text_view._stagings(UUID(ids[0]), date(2026, 1, 2))
    assert staging.call_count == 2
    assert staging.call_args.kwargs == {"today": date(2026, 1, 2), "focused": False}
