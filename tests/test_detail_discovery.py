from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
import streamlit as st
from sqlmodel import Session, SQLModel, create_engine
from streamlit.testing.v1 import AppTest

from backend import entity_management, user_management
from backend.data_quality import apply_quality_action
from backend.models import Organization, Person, Production, Text
from frontend import auth
from frontend.navigation import entity_path, entity_route
from frontend.views import discovery, organization


@pytest.fixture(autouse=True)
def public_ratings(monkeypatch):
    monkeypatch.setattr("frontend.views.personal.library.rating_summary", lambda *_: None)


DETAIL_PAGE = Path(__file__).resolve().parents[1] / "frontend" / "views" / "detail.py"
APP = DETAIL_PAGE.parents[1] / "app.py"


@pytest.mark.parametrize(
    ("kind", "model", "prefix"),
    [
        ("organization", Organization, "theater"),
        ("person", Person, "person"),
        ("production", Production, "produktion"),
        ("text", Text, "text"),
    ],
)
def test_readable_routes_keep_identity_through_renames_and_duplicate_names(kind, model, prefix) -> None:
    first, second = model(), model()
    path = entity_path(kind, str(first.id), 'Bühne & "Été" <script>')
    assert path == f"{prefix}-buehne-ete-script-{first.id}"
    assert entity_route(f"https://example.test/abendzettel/{path}?verified_only=0") == (path, kind, str(first.id))
    assert entity_path(kind, str(second.id), 'Bühne & "Été" <script>') != path
    renamed = entity_path(kind, str(first.id), "Neuer Name")
    assert entity_route(renamed) == (renamed, kind, str(first.id))
    symbol_path = entity_path(kind, str(first.id), "🎭")
    assert entity_route(symbol_path) == (symbol_path, kind, str(first.id))
    assert len(entity_path(kind, str(first.id), "a" * 1000)) < 130
    assert entity_route(f"{prefix}-name-not-a-uuid") is None
    assert entity_route("detail?kind=person&id=legacy") is None


@pytest.mark.parametrize(
    ("kind", "model"), [("organization", Organization), ("person", Person), ("production", Production), ("text", Text)]
)
def test_readable_detail_routes_override_conflicting_legacy_query(monkeypatch, tmp_path, kind, model) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'readable-routes.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    monkeypatch.setattr(auth, "current_user", lambda: None)
    record = model(**({"title": "Readable title"} if model is Text else {"name": "Readable title"}))
    with Session(engine) as session:
        session.add(record)
        session.commit()
        entity_id = str(record.id)
    path = entity_path(kind, entity_id, "Old name")
    monkeypatch.setattr(type(st.context), "url", property(lambda _: f"https://example.test/{path}"))
    try:
        app = AppTest.from_file(APP)
        app.query_params["verified_only"] = "0"
        app.run()
        app.query_params.update(kind="unknown", id="wrong", verified_only="0")
        app.switch_page("views/detail.py").run()
        assert not app.exception
        assert app.title[0].value == "Readable title"
        assert app.session_state["_entity_route"] == (path, kind, entity_id)
        assert 'aria-label="Zurück"' in app.markdown[0].value
    finally:
        organization.load_organization_profile.clear()
        engine.dispose()


@pytest.mark.parametrize(
    ("kind", "model", "management_page", "edit_tab"),
    [
        ("organization", Organization, "organizations", "Allgemein"),
        ("person", Person, "persons", "Edit"),
        ("production", Production, "productions", None),
        ("text", Text, "texts", None),
    ],
)
@pytest.mark.parametrize("role", ["anonymous", "reader", "admin"])
def test_entity_edit_navigation(monkeypatch, tmp_path, kind, model, management_page, edit_tab, role) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'edit-navigation.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    user = None if role == "anonymous" else auth.Principal(UUID(int=7), "Editor", is_admin=role == "admin")
    monkeypatch.setattr(auth, "current_user", lambda: user)
    record = model(**({"title": "Target"} if model is Text else {"name": "Target"}))
    with Session(engine) as session:
        session.add(record)
        session.commit()
        entity_id = str(record.id)
    try:
        app = AppTest.from_file(APP, default_timeout=20).run()
        assert not app.exception
        app.session_state["verified_only"] = False
        app.query_params.update(kind=kind, id=entity_id, verified_only="0")
        # A previous management visit must not redirect "Edit" to a relation tab.
        app.session_state[f"detail_tabs_{model.__name__}_{entity_id}"] = "Quellen"
        app.switch_page("views/detail.py").run()
        assert not app.exception
        assert app.title[0].value == "Target"
        buttons = [button for button in app.button if button.key == "edit_entity"]
        quality_buttons = [button for button in app.button if button.key == "quality_confirm_entity"]
        if role != "admin":
            assert not buttons
            assert not quality_buttons
            with pytest.raises(ValueError):
                app.switch_page(f"management/{management_page}.py")
            return
        assert buttons[0].label == "Bearbeiten"
        assert buttons[0].proto.help == "Bearbeiten"
        assert bool(quality_buttons) is (kind in {"production", "text"})
        assert any(
            row.get("title") and any(button.key == "edit_entity" for button in row.get("button"))
            for row in app.get("flex_container")
        )
        buttons[0].click().run()
        assert not app.exception
        assert app.title[0].value == f"{model.__name__}s Management"
        assert app.query_params[kind] == entity_id
        assert "id" not in app.query_params
        assert app.session_state[f"table_selected_{kind}"] == [entity_id]
        if edit_tab:
            assert app.tabs[0].label == edit_tab
            assert app.session_state[f"detail_tabs_{model.__name__}_{entity_id}"] == edit_tab
        assert any(button.label == "Save" for button in app.button)
    finally:
        organization.load_organization_profile.clear()
        engine.dispose()


def discovery_page(model, query: str = "", *, limit: int = 12, offset: int = 0, verified_only: bool = False):
    return entity_management.catalog_page(
        model,
        query,
        [entity_management.verified_organization_filter()] if verified_only else [],
        limit=limit,
        offset=offset,
        sort_by="premiere" if model is Production else "name",
        descending=model is Production,
    )


@pytest.fixture
def directory(monkeypatch) -> Mock:
    page = Mock(
        return_value=(
            [{"id": "theatre", "name": "Bühne", "address_locality": "Wien", "address_country": "Österreich"}],
            1,
        )
    )
    monkeypatch.setattr(discovery, "catalog_page", page)
    return page


def assert_page_call(page: Mock, model, query: str, offset: int, *, verified: bool = False) -> None:
    args, kwargs = page.call_args
    assert args[:2] == (model, query)
    assert len(args[2]) == int(verified)
    assert kwargs == {
        "limit": 12,
        "offset": offset,
        "sort_by": "premiere" if model is Production else "name",
        "descending": model is Production,
    }


def test_detail_entry_shows_links_without_dropdowns_or_open_button(directory) -> None:
    app = AppTest.from_file(DETAIL_PAGE).run()
    assert not app.exception
    assert app.text_input[0].proto.live_debounce_ms == 500
    assert_page_call(directory, Organization, "", 0, verified=True)
    assert not app.selectbox
    assert not app.button
    assert any('href="theater-buehne-theatre"' in element.value for element in app.markdown)
    assert any(element.value == "Wien · Österreich" for element in app.text)


def test_missing_detail_keeps_same_tab_directory_link(monkeypatch) -> None:
    monkeypatch.setattr(entity_management, "get_entity_graph", Mock(side_effect=ValueError("not found")))
    app = AppTest.from_file(DETAIL_PAGE)
    app.session_state["_principal"] = auth.Principal(UUID(int=7), "Editor", is_admin=True)
    app.query_params.update(kind="production", id="missing")
    app.run()
    assert not app.exception
    assert app.error[0].value == "Not found"
    assert not app.button
    assert 'href="produktionen" target="_self"' in app.markdown[0].value
    assert "← Zurück zu Produktionen</a>" in app.markdown[0].value
    assert "<span>Produktion</span>" in app.markdown[0].value


def test_production_directory_has_direct_links_and_theatre_context(directory) -> None:
    directory.return_value = (
        [
            {
                "id": "production",
                "name": "Hamlet",
                "premiere": "2026-03-04",
                "organization": {"id": "theatre", "name": "Bühne", "address_locality": "Wien"},
            },
        ],
        1,
    )
    app = AppTest.from_file(DETAIL_PAGE)
    app.query_params["kind"] = "production"
    app.run()
    assert not app.exception
    assert_page_call(directory, Production, "", 0)
    html = "\n".join(element.proto.body for element in app.get("html"))
    assert 'href="produktion-hamlet-production"' in html
    assert 'href="theater-buehne-wien-theatre"' in html
    assert ">Bühne · Wien</a>" in html
    assert "Premiere: 04.03.2026" in html


def test_directory_search_pagination_and_changed_search_reset(directory) -> None:
    directory.return_value = (directory.return_value[0], 25)
    app = AppTest.from_file(DETAIL_PAGE).run()
    assert not app.number_input
    assert not app.button
    assert [widget.value for widget in app.pagination] == [1, 1]
    app.pagination[0].set_value(3).run()
    assert not app.exception
    assert_page_call(directory, Organization, "", 24, verified=True)
    assert [widget.value for widget in app.pagination] == [3, 3]
    app.pagination[1].set_value(2).run()
    assert_page_call(directory, Organization, "", 12, verified=True)
    assert [widget.value for widget in app.pagination] == [2, 2]
    app.pagination[1].set_value(3).run()
    assert_page_call(directory, Organization, "", 24, verified=True)
    app.text_input[0].set_value("  Wien  ").run()
    assert_page_call(directory, Organization, "Wien", 0, verified=True)
    assert [widget.value for widget in app.pagination] == [1, 1]
    app.pagination[0].set_value(3).run()
    directory.return_value = (directory.return_value[0], 1)
    app.run()
    assert not app.exception
    assert_page_call(directory, Organization, "Wien", 0, verified=True)
    assert not app.pagination


def test_large_directory_keeps_pagination_bounded_and_last_page_reachable(directory) -> None:
    directory.return_value = (directory.return_value[0], 1200)
    app = AppTest.from_file(DETAIL_PAGE).run()
    assert not app.exception
    assert not app.button
    assert all(widget.num_pages == 100 for widget in app.pagination)
    assert all(widget.proto.max_visible_pages == 7 for widget in app.pagination)
    app.pagination[0].set_value(100).run()
    assert_page_call(directory, Organization, "", 1188, verified=True)
    assert [widget.value for widget in app.pagination] == [100, 100]
    app.pagination[0].set_value(99).run()
    assert_page_call(directory, Organization, "", 1176, verified=True)
    app.pagination[1].set_value(1).run()
    assert_page_call(directory, Organization, "", 0, verified=True)
    assert [widget.value for widget in app.pagination] == [1, 1]


def test_empty_directory_and_search_are_explicit(directory) -> None:
    directory.return_value = ([], 0)
    app = AppTest.from_file(DETAIL_PAGE).run()
    assert not app.exception
    assert "Keine geprüften Theater gefunden" in app.info[0].value
    app.text_input[0].set_value("Hamlet").run()
    assert "Ändere die Suche" in app.info[0].value
    app.button(key="discovery_reset_organization").click().run()
    assert not app.exception
    assert_page_call(directory, Organization, "", 0)
    app.radio[0].set_value("person").run()
    assert_page_call(directory, Person, "", 0)


def test_direct_theatre_link_respects_filter_without_exposing_quality(monkeypatch, tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'profiles.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr("backend.user_management._get_engine", lambda: engine)
    with Session(engine, expire_on_commit=False) as session:
        theatres = [Organization(name=name) for name in ("Unverified", "Verified", "General update")]
        session.add_all(theatres)
        session.commit()
    unchecked, checked, flagged = theatres
    for theatre, scope in ((checked, "productions"), (flagged, "general")):
        apply_quality_action(theatre.id, "verify_general", actor_id="editor", evidence="Audit citation")
        apply_quality_action(
            theatre.id, "flag_update", actor_id="editor", update_scope=scope, update_reason="Audit note"
        )
    try:
        rows, total = discovery_page(Organization, limit=1, verified_only=True)
        assert total == 1
        assert [row["name"] for row in rows] == [checked.name]
        for theatre in (unchecked, flagged, checked):
            app = AppTest.from_file(DETAIL_PAGE)
            app.query_params.update(kind="organization", id=str(theatre.id))
            app.run()
            assert not app.exception
            if theatre is checked:
                assert app.title[0].value == checked.name
                assert not any(item.value == "Datenqualität" for item in app.subheader)
            else:
                assert not app.title
                assert "Kein passendes Theater" in app.info[0].value
        app = AppTest.from_file(DETAIL_PAGE)
        app.query_params.update(kind="organization", id=str(unchecked.id), verified_only="0")
        app.run()
        assert not app.exception
        assert app.title[0].value == unchecked.name
        assert 'href="theater?verified_only=0"' in app.markdown[0].value
    finally:
        organization.load_organization_profile.clear()
        engine.dispose()


def test_catalog_search_is_bounded_searchable_literal_and_detached(monkeypatch) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        theatre = Organization(name="Bühne", address_locality="Wien", address_country="Österreich")
        other = Organization(name="Other", address_locality="Berlin")
        productions = [
            Production(name="Old", organization=theatre, premiere=datetime(2020, 1, 1, tzinfo=UTC)),
            Production(name="New", organization=theatre, premiere=datetime(2026, 1, 1, tzinfo=UTC)),
            Production(name="100%_literal"),
            Production(name="Elsewhere", organization=other),
        ]
        session.add_all([theatre, other, *productions, Person(name="Alex"), Person(name="Alex")])
        session.commit()
        newest_id = str(productions[1].id)
    monkeypatch.setattr(entity_management, "get_session", lambda: Session(engine))
    rows, total = discovery_page(Production, "wien", limit=1)
    assert total == 2
    assert [row["id"] for row in rows] == [newest_id]
    assert rows[0]["organization"]["address_locality"] == "Wien"
    rows, total = discovery_page(Production, "Bühne", limit=1, offset=1)
    assert total == 2
    assert [row["name"] for row in rows] == ["Old"]
    rows, total = discovery_page(Production, "%_")
    assert total == 1
    assert rows[0]["name"] == "100%_literal"
    assert rows[0]["organization"] is None
    assert discovery_page(Organization, "wien")[1] == 1
    assert discovery_page(Organization, "Österreich")[1] == 1
    rows, total = discovery_page(Person, "Alex")
    assert total == 2
    assert len({row["id"] for row in rows}) == 2
    assert discovery_page(Production, "missing") == ([], 0)
    assert discovery_page(Production, offset=100) == ([], 4)
    for limit, offset in ((0, 0), (101, 0), (12, -1)):
        with pytest.raises(ValueError, match="bounds"):
            discovery_page(Production, limit=limit, offset=offset)
    engine.dispose()
