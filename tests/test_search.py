import os
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlmodel import Session, SQLModel, col, create_engine
from streamlit.testing.v1 import AppTest

from backend.entity_management import catalog_page
from backend.models import Organization, Person, Production, ProductionMembership, Text, TextTitle
from backend.search import SearchError, catalog_search_params, parse_search
from backend.search_normalization import fold_search
from backend.user_management import _get_engine


@pytest.fixture(params=["sqlite", "postgresql"])
def search_db(request, monkeypatch):
    if request.param == "postgresql":
        if os.getenv("THEATERDB_TEST_POSTGRES") != "1":
            pytest.skip("Set THEATERDB_TEST_POSTGRES=1 for rollback-only local PostgreSQL integration tests")
        engine = _get_engine()
    else:
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
        SQLModel.metadata.create_all(engine)
    with engine.connect() as connection, connection.begin() as transaction, Session(bind=connection) as session:
        name = f"Schaubühne {uuid4().hex}"
        theatre = Organization(name=name, address_locality="Karlsruhe", address_country="Deutschland")
        other = Organization(name="Andere Bühne", address_locality="Berlin")
        work = Text(title="Hamlet", genre="play", languages=["de"])
        author = Person(name="Bertolt Brecht")
        first = Production(name="Hamlet", organization_id=theatre.id, text_id=work.id)
        second = Production(name="Hamlet", organization_id=other.id)
        third = Production(name="100%_Real", organization_id=theatre.id)
        session.add_all(
            [
                theatre,
                other,
                work,
                author,
                first,
                second,
                third,
                ProductionMembership(production_id=first.id, person_id=author.id),
                TextTitle(text_id=work.id, title="Prinz von Dänemark"),
            ]
        )
        session.flush()
        monkeypatch.setattr("backend.entity_management.get_session", lambda: nullcontext(session))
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
