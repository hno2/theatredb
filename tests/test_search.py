import os
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import text
from sqlmodel import Session, SQLModel, col, create_engine
from streamlit.testing.v1 import AppTest

from backend.entity_management import catalog_page, entity_page
from backend.models import (
    Organization,
    OrganizationName,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    Text,
    TextTitle,
)
from backend.reconciliation import discover_duplicates, search_entities
from backend.search import SearchError, catalog_search_params, parse_search
from backend.search_normalization import fold_search
from backend.seasons import search_people, search_productions
from backend.user_management import DATABASE_URL, migrate
from frontend.management import uifactory
from frontend.management.texts import _text_options


@pytest.fixture(scope="module")
def postgres_search_engine():
    if os.getenv("THEATERDB_TEST_POSTGRES") != "1":
        pytest.skip("Set THEATERDB_TEST_POSTGRES=1 for disposable PostgreSQL integration tests")
    name = "theaterdb_search_test_" + uuid4().hex
    with psycopg.connect(
        DATABASE_URL.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False),
        autocommit=True,
    ) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        engine = create_engine(DATABASE_URL.set(database=name))
        try:
            migrate(engine)
            yield engine
        finally:
            engine.dispose()
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(params=["sqlite", "postgresql"])
def search_db(request, monkeypatch):
    if request.param == "postgresql":
        engine = request.getfixturevalue("postgres_search_engine")
    else:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(engine)
    with engine.connect() as connection, connection.begin() as transaction, Session(bind=connection) as session:
        name = f"Schaubühne {uuid4().hex}"
        theatre = Organization(name=name, address_locality="Karlsruhe", address_country="Deutschland")
        other = Organization(name="Andere Bühne", address_locality="Berlin")
        work = Text(title="Hamlet", genre="play", languages=["de"])
        author = Person(name="Bertolt Brecht")
        first = Production(name="Hamlet", organization_id=theatre.id)
        second = Production(name="Hamlet", organization_id=other.id)
        third = Production(name="100%_Real", organization_id=theatre.id)
        session.add_all([theatre, other, work, author])
        session.flush()
        session.add_all([first, second, third])
        session.flush()
        session.add_all(
            [
                ProductionText(production_id=first.id, text_id=work.id),
                ProductionMembership(production_id=first.id, person_id=author.id),
                TextTitle(text_id=work.id, title="Prinz von Dänemark"),
            ]
        )
        session.flush()
        monkeypatch.setattr("backend.entity_management.get_session", lambda: nullcontext(session))
        monkeypatch.setattr("backend.reconciliation.get_session", lambda: nullcontext(session))
        monkeypatch.setattr("frontend.management.uifactory.get_session", lambda: nullcontext(session))
        monkeypatch.setattr("frontend.management.texts.get_session", lambda: nullcontext(session))
        yield session, name, first, second, third, work, author
        session.close()
        transaction.rollback()
    if request.param == "sqlite":
        engine.dispose()


def test_search_ands_terms_across_title_and_location_and_maps_explicit_filters(search_db):
    _, theatre, first, second, third, *_ = search_db
    scope = [col(Production.id).in_([first.id, second.id, third.id])]
    for query in ("Hamlet Karlsruhe", "Karlsruhe Hamlet", f'theatre="{theatre}" & Hamlet', "city=Karlsruhe Hamlet"):
        rows, total = catalog_page(Production, query, scope, limit=6)
        assert total == 1
        assert rows[0]["id"] == str(first.id)
    assert catalog_page(Production, "Hamlet Berlin", scope, limit=6)[1] == 1
    assert catalog_page(Production, "100%_", scope, limit=6)[0][0]["id"] == str(third.id)
    assert catalog_page(Production, str(first.id), scope, limit=6)[1] == 1
    assert catalog_page(Production, "kind=text Hamlet", scope, limit=6) == ([], 0)


def test_search_alias_and_linked_filters_keep_entity_types_separate(search_db):
    _, theatre, first, _, _, work, author = search_db
    rows, _ = catalog_page(Text, '"Prinz von Danemark"', [col(Text.id) == work.id], limit=6)
    assert rows[0]["id"] == str(work.id)
    for model, entity in ((Text, work), (Person, author)):
        rows, total = catalog_page(model, f'theatre="{theatre}"', [col(model.id) == entity.id], limit=6)
        assert total == 1
        assert rows[0]["id"] == str(entity.id)
    assert catalog_page(Production, "genre=play language=de", [col(Production.id) == first.id], limit=6)[1] == 1


def test_organization_alternative_and_historical_names_are_searchable(search_db):
    session, _, first, second, *_ = search_db
    session.add_all(
        [
            OrganizationName(organization_id=first.organization_id, name="Landestheater", kind="historical"),
            OrganizationName(organization_id=first.organization_id, name="BST", kind="alternative"),
        ]
    )
    session.flush()
    scope = [col(Organization.id) == first.organization_id]
    for query in ("Landestheater", "BST"):
        assert entity_page(Organization, query, filters=scope, limit=10, offset=0)[1] == 1
        assert catalog_page(Organization, query, scope, limit=6)[1] == 1
        assert catalog_page(Production, query, [col(Production.id).in_([first.id, second.id])], limit=6)[1] == 1
        assert catalog_page(Production, f"theatre={query}", [col(Production.id) == first.id], limit=6)[1] == 1
        assert any(row["id"] == str(first.organization_id) for row in search_entities("organization", query))
        assert any(row.id == first.organization_id for row in uifactory._fk_entities(Organization, "name", query))


def test_postgres_typo_and_normalization_agree_with_python(search_db):
    session, _, *_ = search_db
    if session.get_bind().dialect.name != "postgresql":
        pytest.skip("Trigram operators are PostgreSQL-only; SQLite uses normalized substring matching")
    for value in ("Müller", "Mueller", "Goethe", "Göthe", "Brecht", "Straße", "ÅÉcole", "ẞ"):
        assert session.exec(text("SELECT search_fold(:value)").bindparams(value=value)).scalar_one() == fold_search(
            value
        )
    rows, total = catalog_page(Person, "Brcht", [col(Person.name) == "Bertolt Brecht"], limit=6)
    assert total >= 1
    assert rows[0]["name"] == "Bertolt Brecht"


def test_manual_search_order_aliases_filters_and_literal_wildcards(search_db):
    session, _, _, _, _, _, _ = search_db
    names = [Person(name=name) for name in ("Brecht", "Brecht Junior", "Albrecht", "Brcht", "100%_Real", "100xxReal")]
    works = [Text(title="Unrelated"), Text(title="Other")]
    session.add_all([*names, *works])
    session.flush()
    session.add_all(
        [
            TextTitle(text_id=works[0].id, title="Müller"),
            TextTitle(text_id=works[0].id, title="Kaleidoskop"),
        ]
    )
    session.flush()
    scope = [col(Person.id).in_([person.id for person in names])]
    first, total = entity_page(Person, "Brecht", limit=2, offset=0, filters=scope)
    second, _ = entity_page(Person, "Brecht", limit=10, offset=2, filters=scope)
    assert [row.name for row in first] == ["Brecht", "Albrecht"]
    assert second[0].name == "Brecht Junior"
    assert total == (4 if session.get_bind().dialect.name == "postgresql" else 3)
    assert [row.name for row in entity_page(Person, "100%_", limit=10, offset=0, filters=scope)[0]] == ["100%_Real"]
    assert [row.name for row in entity_page(Person, "%", limit=10, offset=0, filters=scope)[0]] == ["100%_Real"]
    assert [row.name for row in entity_page(Person, "_", limit=10, offset=0, filters=scope)[0]] == ["100%_Real"]
    assert entity_page(Person, str(names[0].id), limit=10, offset=0, filters=scope)[0][0].id == names[0].id
    assert entity_page(Text, "Mueller", limit=10, offset=0, filters=[col(Text.id).in_([w.id for w in works])])[0] == [
        works[0]
    ]
    assert str(works[0].id) in _text_options(session, "Mueller", set())
    assert str(works[0].id) not in _text_options(session, "Mueller", {works[0].id})
    assert any(row["id"] == str(works[0].id) for row in search_entities("text", "Mueller"))
    if session.get_bind().dialect.name == "postgresql":
        assert str(works[0].id) in _text_options(session, "Kaleidoskp", set())


def test_manual_pickers_use_normalization_and_postgres_typo_matching(search_db):
    session, _, _, _, _, _, _ = search_db
    people = [Person(name=name) for name in ("Brecht", "Goethe", "Müller", "Unrelated")]
    production = Production(name="Brecht")
    theatre = Organization(name="Brecht")
    located = Organization(name="Different", address_locality="Müller")
    session.add_all([*people, production, theatre, located])
    session.flush()
    assert people[1].id in {person.id for person in search_people(session, "Göthe")}
    assert people[2].id in {person.id for person in search_people(session, "Mueller")}
    assert search_people(session, "B") == []
    assert search_productions(session, "B") == []
    assert people[3].id not in {person.id for person in search_people(session, "Brecht")}
    scope = [col(Organization.id).in_([theatre.id, located.id])]
    assert entity_page(Organization, "Mueller", limit=10, offset=0, filters=scope)[0] == [located]
    uifactory._fk_entities.clear()
    uifactory._production_choices.clear()
    if session.get_bind().dialect.name == "postgresql":
        assert people[0].id in {person.id for person in search_people(session, "Brcht")}
        assert production.id in {row.id for row, _ in search_productions(session, "Brcht")}
        assert theatre.id in {
            row.id for row in entity_page(Organization, "Brcht", limit=10, offset=0, filters=scope)[0]
        }
        assert people[0].id in {row.id for row in uifactory._fk_entities(Person, "name", "Brcht")}
        assert str(production.id) in uifactory._production_choices("Brcht")
    else:
        assert people[0].id not in {person.id for person in search_people(session, "Brcht")}
    uifactory._fk_entities.clear()
    uifactory._production_choices.clear()


def test_duplicate_discovery_adds_only_review_candidates_for_typos(search_db):
    session, _, _, _, _, _, _ = search_db
    names = [Person(name="Brecht"), Person(name="Brcht"), Person(name="Unrelated")]
    session.add_all(names)
    session.flush()
    pairs = discover_duplicates("person", "Brecht")
    if session.get_bind().dialect.name == "postgresql":
        pair = next(pair for pair in pairs if pair["left"]["id"] == str(names[0].id))
        assert pair["right"]["id"] == str(names[1].id)
        assert pair["right"]["recommendation"] == "review"
    else:
        assert all(pair["right"]["id"] != str(names[1].id) for pair in pairs)


def test_postgres_manual_typo_pool_is_bounded_after_filters(search_db):
    session, _, *_ = search_db
    if session.get_bind().dialect.name != "postgresql":
        pytest.skip("SQLite does not expand typo candidates")
    names = [Person(name=f"Brcht {index:03}") for index in range(220)]
    exact = Person(name="Brecht")
    session.add_all([*names, exact])
    session.flush()
    scope = [col(Person.id).in_([person.id for person in names] + [exact.id])]
    first, total = entity_page(Person, "Brecht", limit=1, offset=0, filters=scope)
    assert first[0].id == exact.id
    assert total == 201
    last, _ = entity_page(Person, "Brecht", limit=5, offset=198, filters=scope)
    assert len(last) == 3
    subset = [col(Person.id).in_([names[-1].id, exact.id])]
    assert entity_page(Person, "Brecht", limit=10, offset=0, filters=subset)[1] == 2
    assert entity_page(Person, "Br", limit=500, offset=0, filters=scope)[1] == 221


@pytest.mark.parametrize(
    "query", ['theatre=""', "unknown=value", 'theatre="Unclosed', "tag=unknown", "kind=oops", "x " * 13]
)
def test_invalid_search_is_explicit(query):
    with pytest.raises(SearchError):
        parse_search(query)


def test_catalog_links_map_supported_fields_without_losing_other_terms():
    assert catalog_search_params("production", "theatre=Schaubühne & Hamlet tag=Schauspiel city=Karlsruhe") == {
        "organization_id": ["Schaubühne"],
        "tag_form": ["form.schauspiel"],
        "exclude_planned": ["false"],
        "q": ["Hamlet city=Karlsruhe"],
    }
    assert catalog_search_params("text", "genre=play language=de Hamlet") == {
        "genre": ["play"],
        "languages": ["de"],
        "q": ["Hamlet"],
    }
    assert catalog_search_params("production", "theatre=Berlin theatre=Hamburg")["q"] == ["theatre=Hamburg"]
    assert catalog_search_params("text", "language=de language=fr")["q"] == ["language=fr"]


def test_unified_relevance_keeps_exact_and_word_matches_before_substrings(search_db):
    session, _, _, _, _, _, author = search_db
    exact, substring = Person(name="Brecht"), Person(name="Albrecht")
    session.add_all([exact, substring])
    session.flush()
    rows, _ = catalog_page(
        Person, "Brecht", [col(Person.id).in_([author.id, exact.id, substring.id])], limit=3, relevance=True
    )
    assert [row["name"] for row in rows] == ["Brecht", "Bertolt Brecht", "Albrecht"]


def test_unified_search_renders_production_and_filter_link(search_db):
    session, theatre, first, *_ = search_db
    if session.get_bind().dialect.name != "sqlite":
        pytest.skip("UI behavior covered by SQLite fixture")
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "frontend/views/search.py")
    app.query_params["q"] = f'theatre="{theatre}" Hamlet'
    app.run(timeout=10)
    assert not app.exception
    assert any(heading.value == "Produktionen · 1" for heading in app.header)
    assert any(f"id={first.id}" in element.proto.body for element in app.get("html"))
    assert any("organization_id=" in element.proto.url for element in app.get("link_button"))
    app.text_input(key="q").set_value("wrong=filter").run()
    assert not app.exception
    assert app.error
