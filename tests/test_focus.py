import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine, select
from streamlit.testing.v1 import AppTest

from backend import library
from backend.api import app
from backend.entity_management import (
    EntityNotFoundError,
    catalog_page,
    get_entity_graph,
    get_organization_profile,
    get_people_productions,
)
from backend.focus import entity_filter, production_filter
from backend.models import (
    Organization,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    Text,
    TextContribution,
)
from backend.taxonomy import set_production_tags, sync_vocabulary
from frontend.auth import Principal
from frontend.views import mentions as mention_view

APP = Path(__file__).resolve().parents[1] / "frontend" / "app.py"


@pytest.fixture(scope="session")
def database_template(database_schema, tmp_path_factory):
    path = tmp_path_factory.mktemp("focus-seed") / "focus.db"
    shutil.copyfile(database_schema, path)
    engine = create_engine(f"sqlite:///{path}")
    theatre = Organization(name="Mixed")
    opera_theatre = Organization(name="Opera")
    actor = Person(name="Actor")
    singer = Person(name="Singer")
    author = Person(name="Author")
    text = Text(title="Spoken text")
    opera_text = Text(title="Opera text")
    play = Production(name="Play", organization_id=theatre.id, tags=["Schauspiel"])
    youth = Production(name="Youth", organization_id=theatre.id, tags=["Jugendtheater"])
    performance = Production(name="Performance", organization_id=theatre.id, tags=["Performance"])
    opera = Production(name="Young opera", organization_id=opera_theatre.id, tags=["Oper", "Jugendtheater"])
    mixed = Production(name="Mixed opera", organization_id=theatre.id, tags=["Oper", "Schauspiel"])
    unknown = Production(name="Unknown", organization_id=theatre.id)
    with Session(engine, expire_on_commit=False) as session:
        sync_vocabulary(session)
        session.commit()
        session.add_all(
            [
                theatre,
                opera_theatre,
                actor,
                singer,
                author,
                text,
                opera_text,
                play,
                youth,
                performance,
                opera,
                mixed,
                unknown,
                ProductionText(production_id=play.id, text_id=text.id),
                ProductionText(production_id=opera.id, text_id=opera_text.id),
                ProductionMembership(person_id=actor.id, production_id=play.id),
                ProductionMembership(person_id=actor.id, production_id=opera.id),
                ProductionMembership(person_id=singer.id, production_id=opera.id),
                TextContribution(person_id=author.id, text_id=text.id, role="author"),
            ]
        )
        session.commit()
    engine.dispose()
    return path


@pytest.fixture
def focus_db(database):
    with Session(database, expire_on_commit=False) as session:
        theatre = session.exec(select(Organization).where(Organization.name == "Mixed")).one()
        actor = session.exec(select(Person).where(Person.name == "Actor")).one()
        author = session.exec(select(Person).where(Person.name == "Author")).one()
        opera = session.exec(select(Production).where(Production.name == "Young opera")).one()
        text = session.exec(select(Text).where(Text.title == "Spoken text")).one()
        opera_text = session.exec(select(Text).where(Text.title == "Opera text")).one()
    return database, theatre, actor, author, opera, text, opera_text


def test_focus_classification(focus_db):
    engine, _, _, _, _, _, _ = focus_db
    with Session(engine) as session:
        assert set(session.exec(select(Production.name).where(production_filter()))) == {"Play", "Youth", "Performance"}
        assert set(session.exec(select(Person.name).where(entity_filter(Person)))) == {"Actor", "Author"}
        assert set(session.exec(select(Organization.name).where(entity_filter(Organization)))) == {"Mixed"}
        assert set(session.exec(select(Text.title).where(entity_filter(Text)))) == {"Spoken text"}


def test_focus_respects_rejected_tag(focus_db):
    engine, _, _, _, _, _, _ = focus_db
    with Session(engine) as session:
        play = session.exec(select(Production).where(Production.name == "Play")).one()
        set_production_tags(session, play.id, set(), "editor")
        session.commit()
        assert "Play" not in set(session.exec(select(Production.name).where(production_filter())))
        assert "Spoken text" not in set(session.exec(select(Text.title).where(entity_filter(Text))))


def test_focus_public_results_without_changing_api(focus_db):
    engine, theatre, actor, author, opera, text, opera_text = focus_db
    with Session(engine) as session:
        session.add(TextContribution(person_id=actor.id, text_id=text.id, role="author"))
        session.commit()
    assert catalog_page(Production, "", [], limit=10)[1] == 6
    assert {row["name"] for row in catalog_page(Production, "", [], limit=10, focused=True)[0]} == {
        "Play",
        "Youth",
        "Performance",
    }
    assert {row["name"] for row in get_organization_profile(str(theatre.id), focused=True)["productions"]} == {
        "Play",
        "Youth",
        "Performance",
    }
    assert [row["name"] for row in get_people_productions([str(actor.id)], focused=True)] == ["Play"]
    assert [row["name"] for row in get_people_productions([str(author.id)], focused=True)] == ["Play"]
    people = catalog_page(Person, "", [], limit=10, focused=True)[0]
    assert {row["name"]: row["production_count"] for row in people} == {"Actor": 1, "Author": 1}
    person = get_entity_graph(Person, str(actor.id), focused=True)
    assert all(credit["production_id"] != str(opera.id) for credit in person["production_memberships"])
    assert get_entity_graph(Text, str(text.id), focused=True)["title"] == "Spoken text"
    with pytest.raises(EntityNotFoundError):
        get_entity_graph(Text, str(opera_text.id), focused=True)
    with pytest.raises(EntityNotFoundError):
        get_entity_graph(Production, str(opera.id), focused=True)
    with TestClient(app) as client:
        assert client.get(f"/api/productions/{opera.id}").status_code == 200


def test_profile_focus_survives_page_changes_and_can_be_reversed(focus_db):
    app_test = AppTest.from_file(str(APP), default_timeout=20).run()
    assert not app_test.exception
    assert not app_test.sidebar.toggle
    app_test.switch_page("views/profile.py").run()
    assert not app_test.toggle(key="focus").value
    app_test.toggle(key="focus").set_value(True).run()
    assert not app_test.exception
    app_test.switch_page("views/catalog_productions.py").run()
    assert not app_test.exception
    assert app_test.session_state["focus"]
    cards = " ".join(item.proto.body for item in app_test.get("html"))
    assert "Play" in cards and "Performance" in cards and "Young opera" not in cards
    assert "focus=true" in cards
    app_test.switch_page("views/catalog_texts.py").run()
    assert not app_test.exception
    assert app_test.session_state["focus"]
    text_cards = " ".join(item.proto.body for item in app_test.get("html"))
    assert "Spoken text</a>" in text_cards and "Opera text</a>" not in text_cards
    app_test.switch_page("views/profile.py").run()
    assert app_test.toggle(key="focus").value
    app_test.toggle(key="focus").set_value(False).run()
    app_test.switch_page("views/catalog_productions.py").run()
    assert not app_test.exception
    cards = " ".join(item.proto.body for item in app_test.get("html"))
    assert "Young opera" in cards


def test_focus_can_be_opened_from_a_link_without_visiting_profile(focus_db):
    app_test = AppTest.from_file(str(APP), default_timeout=20)
    app_test.query_params["focus"] = "true"
    app_test.run()
    assert not app_test.exception
    assert app_test.session_state["focus"]
    app_test.switch_page("views/profile.py").run()
    assert app_test.toggle(key="focus").value


def test_focus_hides_but_does_not_remove_saved_items(focus_db):
    engine, _, _, _, opera, text, _ = focus_db
    with Session(engine) as session:
        user = library.find_or_create_user(session, "focus-test", "Reader")
        library.set_want(session, user.id, "text", text.id, True)
        library.set_want(session, user.id, "production", opera.id, True)
        session.commit()
        user_id = user.id
    app_test = AppTest.from_file(str(APP.parent / "views" / "collection.py"), default_timeout=20)
    app_test.session_state["_principal"] = Principal(user_id, "Reader", is_admin=False)
    app_test.session_state["focus"] = True
    app_test.run()
    assert not app_test.exception
    cards = " ".join(item.proto.body for item in app_test.get("html"))
    assert "Spoken text" in cards and "Young opera" not in cards
    app_test.session_state["focus"] = False
    app_test.run()
    assert not app_test.exception
    cards = " ".join(item.proto.body for item in app_test.get("html"))
    assert "Young opera" in cards


def test_focus_disables_out_of_scope_mention_links(focus_db, monkeypatch):
    engine, _, actor, _, _, _, _ = focus_db
    with Session(engine) as session:
        singer = session.exec(select(Person).where(Person.name == "Singer")).one()
        singer_id = str(singer.id)
    previews = [
        {"kind": "person", "id": str(actor.id), "name": actor.name},
        {"kind": "person", "id": singer_id, "name": "Singer"},
    ]
    monkeypatch.setenv("THEATERDB_INLINE_LINKING", "1")
    monkeypatch.setattr(mention_view, "_catalog", lambda: SimpleNamespace(candidates=[1]))
    monkeypatch.setattr(mention_view.mentions, "render_description", lambda *args: ("text", previews))
    rendered = []
    monkeypatch.setattr(mention_view, "_COMPONENT", lambda **kwargs: rendered.append(kwargs["data"]))
    app_test = AppTest.from_string(
        'from frontend.views.mentions import render_description\nrender_description("text", "person", "owner")'
    )
    app_test.session_state["focus"] = True
    app_test.run()
    assert not app_test.exception
    assert "focus=true" in rendered[0]["previews"][0]["url"]
    assert not rendered[0]["previews"][1]["url"]
