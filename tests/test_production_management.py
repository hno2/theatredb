import json
from collections.abc import Iterator
from datetime import datetime as dt
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import Engine, event, update
from sqlmodel import Session, SQLModel, col, create_engine, select
from streamlit.testing.v1 import AppTest

from backend import user_management
from backend.entity_management import update_entities
from backend.models import (
    Award,
    EntitySource,
    Organization,
    Person,
    Production,
    ProductionMembership,
    ProductionTag,
    Source,
    TagOrigin,
    TagStatus,
    Text,
    TextContribution,
)
from backend.taxonomy import facet_options, set_production_tags, sync_vocabulary
from frontend.management.filters import field_value_options
from frontend.management.productions import _apply_bulk_tag_changes
from frontend.management.uifactory import _build_fields, _production_choices, _rename_existing_fk_if_changed

PRODUCTION_APP = Path(__file__).resolve().parents[1] / "frontend" / "management" / "productions.py"
PERSON_APP = PRODUCTION_APP.with_name("persons.py")


@pytest.fixture
def db(monkeypatch, tmp_path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{tmp_path / 'production-management.db'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    yield engine
    engine.dispose()


def test_selected_production_integer_field_is_rendered_without_decimal(db) -> None:
    with Session(db) as session:
        session.add_all([Production(name="With duration", duration=90), Production(name="No duration")])
        session.commit()

    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    assert not app.exception

    dataframe = app.dataframe[0].value
    selected_row = next(index for index, value in enumerate(dataframe["duration"]) if value == 90)
    dataframe_key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[dataframe_key] = {"selection": {"rows": [selected_row], "columns": []}}
    app.run()

    assert not app.exception
    duration = next(widget for widget in app.text_input if widget.label == "Duration")
    assert duration.value == "90"


def test_production_table_resolves_foreign_keys_to_names(db) -> None:
    organization = Organization(name="Example Theatre")
    text = Text(title="Example Play")
    production = Production(
        name="Example Production",
        organization=organization,
        texts=[text],
    )
    organization_id = organization.id
    text_id = text.id
    with Session(db) as session:
        session.add(production)
        session.commit()

    app = AppTest.from_file(str(PRODUCTION_APP)).run()

    assert not app.exception
    table = app.dataframe[0].value
    assert "organization" in table.columns
    assert ["Example Theatre"] in table["organization"].values
    assert str(organization_id) not in str(table)
    assert str(text_id) not in str(table)
    assert list(app.dataframe[0].proto.column_order[:3]) == ["name", "premiere", "organization"]
    config = json.loads(app.dataframe[0].proto.columns)
    assert config["organization"]["type_config"]["type"] == "list"


def test_search_covers_productions_beyond_first_page(db) -> None:
    with Session(db) as session:
        session.add_all([Production(name=f"Alpha {i:03}") for i in range(60)] + [Production(name="Zeta 100%")])
        session.commit()

    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    assert not app.exception
    assert len(app.dataframe[0].value) == 50
    assert app.text_input(key="crud_search_production").proto.live_debounce_ms == 500
    app.text_input(key="crud_search_production").set_value("100%").run()
    assert not app.exception
    assert list(app.dataframe[0].value["name"]) == ["Zeta 100%"]
    assert app.caption[0].value == "61 Produktionen insgesamt"


def test_filter_section_applies_sql_filters(db) -> None:
    venue = Organization(name="Schauspielhaus")
    with Session(db) as session:
        session.add_all(
            [
                Production(name="Match", organization=venue, duration=90, tags=["Komödie"], premiere=dt(2020, 5, 1)),
                Production(name="Other venue", organization=Organization(name="Oper"), duration=90, tags=["Komödie"]),
                Production(name="Too long", organization=venue, duration=200, tags=["Komödie"]),
                Production(name="Wrong tag", organization=venue, duration=90, tags=["Drama"]),
            ]
            + [Production(name=f"Filler {i:03}") for i in range(60)]
        )
        session.commit()

    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    assert not app.exception
    assert not app.expander[0].proto.expanded
    assert app.text_input(key="filter_production_organization_id").proto.live_debounce_ms == 500
    assert app.multiselect(key="filter_production_tags").options == ["Drama", "Komödie"]
    app.text_input(key="filter_production_organization_id").set_value("schauspiel")
    app.number_input(key="filter_production_duration_to").set_value(120)
    app.multiselect(key="filter_production_tags").set_value(["Komödie"])
    app.run()
    assert not app.exception
    assert list(app.dataframe[0].value["name"]) == ["Match"]
    app.number_input(key="filter_production_premiere_from").set_value(2021).run()
    assert any("Setze die Filter zurück" in info.value for info in app.info)
    assert "0 Treffer" in [caption.value for caption in app.caption]
    assert not app.expander[0].get("button")
    app.button(key="filter_production__remove_Premiere").click().run()
    assert not app.exception
    assert app.number_input(key="filter_production_premiere_from").value is None
    assert app.number_input(key="filter_production_duration_to").value == 120
    assert list(app.dataframe[0].value["name"]) == ["Match"]
    app.text_input(key="crud_search_production").set_value("missing").run()
    app.button(key="filter_production__reset").click().run()
    assert not app.exception
    assert not app.text_input(key="crud_search_production").value
    assert app.number_input(key="filter_production_duration_to").value is None
    assert not app.multiselect(key="filter_production_tags").value
    assert len(app.dataframe[0].value) == 50


def test_empty_management_offers_creation_without_writing(db) -> None:
    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    assert not app.exception
    assert any("Neu anlegen" in info.value for info in app.info)
    add = app.expander(key="crud_add_production")
    assert add.label == "Neu anlegen"
    app.session_state["crud_add_production"] = True
    app.run()
    assert not app.exception
    assert any(button.label == "Add" for button in app.button)
    with Session(db) as session:
        assert session.exec(select(Production)).all() == []


def test_person_filter_section_filters_json_types(db) -> None:
    with Session(db) as session:
        session.add_all(
            [
                Person(name="Ada", type=["director"], nationality="DE"),
                Person(name="Bea", type=["actor"], nationality="AT"),
                Person(name="Cora", type=["assistant_director"], nationality="DE"),
            ]
        )
        session.commit()

    app = AppTest.from_file(str(PRODUCTION_APP.with_name("persons.py"))).run()
    app.multiselect(key="filter_person_type").set_value(["director", "actor"]).run()
    assert not app.exception
    assert list(app.dataframe[0].value["name"]) == ["Ada", "Bea"]
    app.multiselect(key="filter_person_nationality").set_value(["DE"]).run()
    assert not app.exception
    assert list(app.dataframe[0].value["name"]) == ["Ada"]
    app.button(key="filter_person__reset").click().run()
    assert len(app.dataframe[0].value) == 3


@pytest.mark.parametrize("count", [200, 201])
def test_category_filters_bound_options_and_leave_free_text_alone(db, count) -> None:
    with Session(db) as session:
        session.add_all(
            Organization(
                name=f"Theatre {i}", address_locality=f"City {i}", url="https://example.org", description="Same"
            )
            for i in range(count)
        )
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP.with_name("organizations.py"))).run()
    assert not app.exception
    if count == 200:
        assert len(app.multiselect(key="filter_organization_address_locality").options) == 200
    else:
        assert app.text_input(key="filter_organization_address_locality")
    assert app.text_input(key="filter_organization_url")
    assert app.text_input(key="filter_organization_description")


def test_category_options_cache_bounded_flattened_values(db) -> None:
    with Session(db) as session:
        session.add(Person(name="Many types", type=[f"type{i:03}" for i in range(201)]))
        session.add(Organization(name="Many tags", tags=[f"tag{i:03}" for i in range(201)]))
        session.commit()
    queries = []

    def record_query(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        queries.append(statement)

    event.listen(db, "before_cursor_execute", record_query)
    try:
        assert field_value_options(Organization, "tags") is None
        assert field_value_options(Organization, "tags") is None
    finally:
        event.remove(db, "before_cursor_execute", record_query)
    assert len(queries) == 1
    assert "LIMIT" in queries[0]
    assert len(field_value_options(Person, "type") or []) == 201


def _select_person(app: AppTest) -> AppTest:
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    return app.run()


@pytest.mark.parametrize("selected_rows", [[0], [0, 1]])
def test_person_selection_roundtrips_through_url(db, selected_rows) -> None:
    people = [Person(name=name) for name in ("Ada", "Bea")]
    ids = [str(person.id) for person in people]
    with Session(db) as session:
        session.add_all(people)
        session.commit()
    app = AppTest.from_file(str(PERSON_APP))
    app.query_params["keep"] = "value"
    app.run()
    key = app.dataframe[0].proto.id.split("-", 2)[2]
    app.session_state[key] = {
        "edited_rows": {index: {"Auswahl": True} for index in selected_rows},
        "added_rows": [],
        "deleted_rows": [],
    }
    app.run()
    assert not app.exception
    expected = [ids[index] for index in selected_rows]
    saved_params = dict(app.query_params)
    app.query_params["person"] = ids[1]
    app.run()
    assert not app.exception
    table = app.dataframe[0].value
    assert table.index[table["Auswahl"]].tolist() == [ids[1]]
    restored = AppTest.from_file(str(PERSON_APP))
    restored.query_params.update(saved_params)
    restored.run()
    assert not restored.exception
    table = restored.dataframe[0].value
    assert table.index[table["Auswahl"]].tolist() == expected
    assert restored.query_params["keep"] == "value"
    key = restored.dataframe[0].proto.id.split("-", 2)[2]
    restored.session_state[key] = {
        "edited_rows": {index: {"Auswahl": False} for index in selected_rows},
        "added_rows": [],
        "deleted_rows": [],
    }
    restored.run()
    assert not restored.exception
    assert "person" not in restored.query_params
    assert restored.query_params["keep"] == "value"


def test_person_url_selection_loads_beyond_first_page_and_survives_search(db) -> None:
    selected_person = Person(name="Z Selected")
    selected_id = str(selected_person.id)
    with Session(db) as session:
        session.add_all([Person(name=f"Person {i:03}") for i in range(60)] + [selected_person])
        session.commit()
    app = AppTest.from_file(str(PERSON_APP))
    app.query_params["person"] = selected_id
    app.run()
    assert not app.exception
    assert app.dataframe[0].value.iloc[0]["name"] == "Z Selected"
    assert app.dataframe[0].value.iloc[0]["Auswahl"]
    assert app.tabs[0].label == "Edit"
    app.text_input(key="crud_search_person").set_value("no matching names").run()
    assert not app.exception
    assert app.dataframe[0].value.index.tolist() == [selected_id]
    assert app.dataframe[0].value.iloc[0]["Auswahl"]
    app.run()
    assert app.dataframe[0].value.iloc[0]["Auswahl"]


def test_person_url_selection_rejects_bad_and_deleted_ids(db) -> None:
    app = AppTest.from_file(str(PERSON_APP))
    app.query_params["person"] = ["not-a-uuid", "00000000-0000-0000-0000-000000000001"]
    app.run()
    assert not app.exception
    assert "person" not in app.query_params
    assert len(app.warning) == 2


def test_person_edit_keeps_current_types_when_cached_options_are_stale(db) -> None:
    person = Person(name="Ada", type=["director"])
    person_id = person.id
    with Session(db) as session:
        session.add(person)
        session.commit()
    app = AppTest.from_file(str(PERSON_APP)).run()
    assert field_value_options(Person, "type") == ["director"]
    with Session(db) as session:
        saved = session.get(Person, person_id)
        assert saved is not None
        saved.type = ["author"]
        session.add(saved)
        session.commit()
    app.run()
    app = _select_person(app)
    assert not app.exception
    widget = app.multiselect(key=f"edit_person_{person_id}_field_type")
    assert widget.value == ["author"]
    assert "author" in widget.options


def test_production_suggestions_are_bounded_cached_and_escape_search(db) -> None:
    with Session(db) as session:
        session.add_all(
            [Production(name=f"Hamlet {i:03}", premiere=f"{1900 + i}") for i in range(60)]
            + [Production(name="100% Hamlet", premiere="2026"), Production(name="100X Hamlet")]
        )
        session.commit()
    queries = []

    def record_query(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        queries.append(statement)

    event.listen(db, "before_cursor_execute", record_query)
    try:
        assert _production_choices("H") == {}
        assert queries == []
        choices = _production_choices("Ha")
        assert len(choices) == 50
        assert next(iter(choices.values()))[0] == "100% Hamlet"
        assert _production_choices("Ha") == choices
        assert len(queries) == 1
        assert [info[0] for info in _production_choices("100%").values()] == ["100% Hamlet"]
    finally:
        event.remove(db, "before_cursor_execute", record_query)


def test_production_add_searches_while_typing_and_saves_existing_choice(db) -> None:
    person = Person(name="Ada")
    production = Production(name="Hamlet", organization=Organization(name="Example Theatre"), premiere="2026")
    person_id, production_id = person.id, production.id
    with Session(db) as session:
        session.add_all([person, production])
        session.commit()
    app = _select_person(AppTest.from_file(str(PERSON_APP)).run())
    app.session_state[f"detail_tabs_Person_{person_id}"] = "Productions :grey-badge[0]"
    app.run()
    form_key = f"add_ProductionMembership_{person_id}"
    choice_key = f"{form_key}_fk_pick_production_id"
    search_key = f"{form_key}_fk_search_production_id"
    assert app.multiselect(key=choice_key).options == []
    app.text_input(key=search_key).set_value("H").run()
    assert app.multiselect(key=choice_key).options == []
    app.text_input(key=search_key).set_value("Ha").run()
    assert not app.exception
    options = app.multiselect(key=choice_key).options
    assert len(options) == 1
    assert "Example Theatre" in options[0] and "2026" in options[0]
    app.multiselect(key=choice_key).set_value(options)
    app.text_input(key=f"{form_key}_field_role_name").set_value("director")
    next(button for button in app.button if button.label == "Add to Productions").click().run()
    assert not app.exception
    assert not app.error
    assert app.tabs[1].label == "Productions :grey-badge[1]"
    with Session(db) as session:
        membership = session.exec(select(ProductionMembership)).one()
        assert membership.person_id == person_id
        assert membership.production_id == production_id


def test_person_relation_tabs_show_latest_productions_with_context(db, monkeypatch) -> None:
    person = Person(name="Example Person")
    person_id = person.id
    with Session(db) as session:
        session.add_all(
            ProductionMembership(
                person=person,
                production=Production(name=name, premiere=premiere, organization=Organization(name=name + " Theatre")),
                role_name="actor",
            )
            for name, premiere in [("Old", "2000"), ("Unknown", None), ("Latest", "2026-09"), ("Earlier", "2026-01")]
        )
        session.commit()
    app = _select_person(AppTest.from_file(str(PERSON_APP)).run())
    assert not app.exception
    assert [tab.label for tab in app.tabs] == [
        "Edit",
        "Productions :grey-badge[4]",
        "Text Contributions :grey-badge[0]",
    ]
    assert len(app.dataframe) == 1
    app.query_params["tab"] = "Productions"
    app.run()
    assert not app.exception
    editor = app.dataframe[1]
    assert editor.value["production_id"].tolist() == ["Latest", "Earlier", "Old", "Unknown"]
    assert editor.value["theatre"].tolist() == ["Latest Theatre", "Earlier Theatre", "Old Theatre", "Unknown Theatre"]
    assert editor.value["year"].iloc[:3].tolist() == [2026, 2026, 2000]
    assert editor.proto.editing_mode == editor.proto.EditingMode.FIXED
    app.session_state[editor.proto.id.split("-", 2)[2]] = {
        "edited_rows": {0: {"role_name": "director"}},
        "added_rows": [],
        "deleted_rows": [],
    }
    app.button(key=f"save_ProductionMembership_person_id_{person_id}").click().run()
    editor_key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {"edited_rows": {1: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.run().button(key=f"remove_ProductionMembership_person_id_{person_id}").click().run()
    assert not app.exception
    assert not app.error
    assert app.tabs[1].label == "Productions :grey-badge[3]"
    assert app.dataframe[1].value["production_id"].tolist() == ["Latest", "Old", "Unknown"]
    assert app.dataframe[1].value["role_name"].tolist() == ["director", "actor", "actor"]
    open_key = f"open_ProductionMembership_person_id_{person_id}"
    assert app.button(key=open_key).disabled
    editor_key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    switched = []
    monkeypatch.setattr("streamlit.switch_page", lambda page, query_params: switched.append((page, query_params)))
    app.run().button(key=open_key).click().run()
    with Session(db) as session:
        latest = session.exec(select(Production).where(Production.name == "Latest")).one()
    assert switched == [("management/productions.py", {"production": [str(latest.id)]})]


def test_management_pages_deeplink_selected_record_and_tab(db) -> None:
    production = Production(name="Deep Link")
    production_id = production.id
    with Session(db) as session:
        session.add_all([Production(name=f"Production {i:03}") for i in range(60)] + [production])
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP))
    app.query_params["production"] = str(production_id)
    app.run()
    assert not app.exception
    assert app.text_input(key=f"edit_production_{production_id}_field_name").value == "Deep Link"
    person = Person(name="Ada")
    person_id = person.id
    with Session(db) as session:
        session.add(person)
        session.commit()
    app = AppTest.from_file(str(PERSON_APP))
    app.query_params.update(person=str(person_id), tab="Text Contributions")
    app.run()
    assert not app.exception
    assert app.session_state[f"detail_tabs_Person_{person_id}"] == "Text Contributions :grey-badge[0]"
    assert app.tabs[2].label == "Text Contributions :grey-badge[0]"


def test_person_text_editor_edits_and_deletes_only_links(db) -> None:
    person = Person(name="Example Person")
    text = Text(title="Example Text")
    other = Person(name="Z Other")
    person_id, text_id, other_id = person.id, text.id, other.id
    with Session(db) as session:
        session.add_all(
            [
                TextContribution(person=person, text=text, role="author"),
                TextContribution(person=person, text=text, role="editor"),
                TextContribution(person=other, text=text, role="author"),
            ]
        )
        session.commit()
    app = _select_person(AppTest.from_file(str(PERSON_APP)).run())
    tab_key = f"detail_tabs_Person_{person_id}"
    app.session_state[tab_key] = "Text Contributions :grey-badge[2]"
    app.run()
    assert not app.exception
    editor = app.dataframe[1]
    assert editor.proto.editing_mode == editor.proto.EditingMode.FIXED
    editor_key = editor.proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {"edited_rows": {1: {"role": "translator"}}, "added_rows": [], "deleted_rows": []}
    app.button(key=f"save_TextContribution_person_id_{person_id}").click().run()
    editor_key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.run().button(key=f"remove_TextContribution_person_id_{person_id}").click().run()
    assert not app.exception
    assert not app.error, [error.value for error in app.error]
    assert app.tabs[2].label == "Text Contributions :grey-badge[1]"
    assert app.dataframe[1].value["role"].tolist() == ["translator"]
    with Session(db) as session:
        credits = session.exec(select(TextContribution)).all()
        assert {(credit.person_id, credit.role) for credit in credits} == {
            (person_id, "translator"),
            (other_id, "author"),
        }
        assert session.get(Text, text_id) is not None
    editor_key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.run().button(key=f"remove_TextContribution_person_id_{person_id}").click().run()
    assert not app.exception
    assert app.tabs[2].label == "Text Contributions :grey-badge[0]"
    assert app.dataframe[1].value.empty
    app.text_input(key=f"add_TextContribution_{person_id}_fk_search_text_id").set_value("Example").run()
    app.multiselect(key=f"add_TextContribution_{person_id}_fk_pick_text_id").set_value(["Example Text"])
    app.text_input(key=f"add_TextContribution_{person_id}_field_role").set_value("author")
    next(button for button in app.button if button.label == "Add to Text Contributions").click().run()
    assert not app.exception
    assert not app.error
    assert app.tabs[2].label == "Text Contributions :grey-badge[1]"
    assert app.dataframe[1].value["role"].tolist() == ["author"]


def test_person_text_contributions_sorted_and_text_choices_cached(db) -> None:
    person = Person(name="Example Person")
    person_id = person.id
    with Session(db) as session:
        session.add_all(
            [
                TextContribution(person=person, text=Text(title=title), role=role)
                for title, role in (("Zeta", "author"), ("alpha", "editor"), ("Beta", "author"))
            ]
        )
        session.commit()
    app = _select_person(AppTest.from_file(str(PERSON_APP)).run())
    app.session_state[f"detail_tabs_Person_{person_id}"] = "Text Contributions :grey-badge[3]"
    queries = []

    def record_query(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        if "text.title" in statement and "LIMIT" in statement:
            queries.append(statement)

    event.listen(db, "before_cursor_execute", record_query)
    try:
        app.run()
        assert not queries
        picker_key = f"add_TextContribution_{person_id}_fk_pick_text_id"
        assert app.multiselect(key=picker_key).options == []
        app.text_input(key=f"add_TextContribution_{person_id}_fk_search_text_id").set_value("al").run()
        app.run()
    finally:
        event.remove(db, "before_cursor_execute", record_query)
    assert not app.exception
    assert app.dataframe[1].value["text_id"].tolist() == ["alpha", "Beta", "Zeta"]
    assert app.multiselect(key=picker_key).options == ["alpha"]
    assert len(queries) == 1


def test_person_text_contributions_merge_selected_texts(db) -> None:
    person = Person(name="Example Person")
    keep, duplicate = Text(title="Faust"), Text(title="Faust I")
    person_id, keep_id, duplicate_id = person.id, keep.id, duplicate.id
    with Session(db) as session:
        session.add_all([TextContribution(person=person, text=text, role="author") for text in (keep, duplicate)])
        session.commit()
    app = _select_person(AppTest.from_file(str(PERSON_APP)).run())
    app.session_state[f"detail_tabs_Person_{person_id}"] = "Text Contributions :grey-badge[2]"
    app.run()
    assert app.button(key="merge_text").disabled
    editor_key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {
        "edited_rows": {0: {"Auswahl": True}, 1: {"Auswahl": True}},
        "added_rows": [],
        "deleted_rows": [],
    }
    app.run()
    assert not app.button(key="merge_text").disabled
    app.button(key="merge_text").click().run()
    assert not app.exception
    survivor = app.selectbox(key="merge_survivor_text")
    survivor.set_value(str(keep_id)).run()
    next(box for box in app.selectbox if box.label == "Titel: Wert behalten").set_value(str(keep_id)).run()
    next(button for button in app.button if button.label == "Zusammenführung speichern").click().run()
    assert not app.exception
    assert app.tabs[2].label == "Text Contributions :grey-badge[1]"
    assert len(app.dataframe[1].value) == 1
    with Session(db) as session:
        assert session.get(Text, duplicate_id) is None
        survivor_text = session.get(Text, keep_id)
        assert survivor_text is not None
        assert survivor_text.title == "Faust"
        credits = session.exec(select(TextContribution)).all()
        assert [(credit.person_id, credit.text_id, credit.role) for credit in credits] == [
            (person_id, keep_id, "author")
        ]


@pytest.mark.parametrize(
    ("model", "label"),
    [
        (Organization, "Organisationen"),
        (Person, "Personen"),
        (Production, "Produktionen"),
        (Text, "Texte"),
        (Award, "Auszeichnungen"),
        (Source, "Quellen"),
    ],
)
def test_management_pages_show_item_count(db, model, label) -> None:
    field = "title" if model is Text else "name"
    with Session(db) as session:
        session.add_all([model(**{field: f"Example {index}"}) for index in range(2)])
        session.commit()

    app = AppTest.from_string(
        f"from backend.models import {model.__name__}\n"
        "from frontend.management.uifactory import render_sqlmodel_crud\n"
        f"render_sqlmodel_crud(model_cls={model.__name__})"
    ).run()

    assert not app.exception
    assert app.caption[0].value == f"2 {label} insgesamt"


@pytest.mark.parametrize(
    "model,record_url",
    [
        (Organization, "https://example.org/records/123"),
        (Person, "https://example.org/records/123"),
        (Production, "https://example.org/records/123"),
        (Text, "https://example.org/records/123"),
        (Award, "https://example.org/records/123"),
        (Production, None),
        (Production, "javascript:alert(1)"),
    ],
)
def test_selected_entity_sources_have_clickable_record_urls(db, model, record_url) -> None:
    entity = model(**({"title": "Example"} if model is Text else {"name": "Example"}))
    source = Source(name="Example Source", base_url="https://example.org")
    with Session(db) as session:
        session.add(entity)
        session.add(source)
        session.flush()
        session.add(
            EntitySource(
                source_id=source.id,
                entity_type=model._entity_type,
                entity_id=entity.id,
                external_url=record_url,
            )
        )
        session.commit()

    app = AppTest.from_string(
        f"from backend.models import {model.__name__}\n"
        "from frontend.management.uifactory import render_sqlmodel_crud\n"
        f"render_sqlmodel_crud(model_cls={model.__name__})"
    ).run()
    dataframe_key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[dataframe_key] = {"selection": {"rows": [0], "columns": []}}
    app.run()

    assert not app.exception
    sources = app.dataframe[1]
    if record_url and record_url.startswith("https://"):
        assert sources.value["external_url"].tolist() == [record_url]
    else:
        assert sources.value["external_url"].isna().all()
    assert len(app.warning) == int(bool(record_url and not record_url.startswith("https://")))
    assert sources.value["source"].tolist() == ["Example Source"]
    assert json.loads(sources.proto.columns)["external_url"]["type_config"]["type"] == "link"


@pytest.mark.parametrize("url", [None, "javascript:alert(1)", "https://example.org"])
def test_source_management_links_only_valid_web_urls(db, url) -> None:
    with Session(db) as session:
        session.add(Source(name="Example", base_url=url))
        session.commit()
    app = AppTest.from_string(
        "from backend.models import Source\n"
        "from frontend.management.uifactory import render_sqlmodel_crud\n"
        "render_sqlmodel_crud(model_cls=Source)"
    ).run()

    assert not app.exception
    table = app.dataframe[0]
    assert json.loads(table.proto.columns)["base_url"]["type_config"]["type"] == "link"
    if url and url.startswith("https://"):
        assert table.value["base_url"].tolist() == [url]
    else:
        assert table.value["base_url"].isna().all()
    assert len(app.warning) == int(bool(url and not url.startswith("https://")))


def test_organization_table_starts_with_name_and_clickable_websites(db) -> None:
    with Session(db) as session:
        session.add(
            Organization(name="Example Theatre", url="https://example.org", url_plays="https://example.org/plays")
        )
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP.with_name("organizations.py"))).run()

    assert not app.exception
    table = app.dataframe[0]
    assert list(table.proto.column_order[:4]) == ["Auswahl", "name", "url", "url_plays"]
    assert list(table.proto.column_order).count("Auswahl") == 1
    config = json.loads(table.proto.columns)
    assert config["url"]["type_config"]["type"] == "link"
    assert config["url_plays"]["type_config"]["type"] == "link"
    assert config["url"]["label"] == "Website"
    assert config["url_plays"]["label"] == "Spielplan"


def test_organization_editor_preserves_venues_and_offers_existing_tags_and_types(db) -> None:
    theater = Organization(
        name="Theater", type="Stadttheater", tags=["Oper"], venues={"Großes Haus": 500, "Studio": None}
    )
    with Session(db) as session:
        session.add_all([theater, Organization(name="Other", type="Festival", tags=["Tanz"])])
        session.commit()
        identifier = theater.id
    app = AppTest.from_file(str(PRODUCTION_APP.with_name("organizations.py"))).run()
    table_key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    index = app.dataframe[0].value["name"].tolist().index("Theater")
    app.session_state[table_key] = {
        "edited_rows": {index: {"Auswahl": True}},
        "added_rows": [],
        "deleted_rows": [],
    }
    app.run()
    assert not app.exception
    tags = app.multiselect(key=f"edit_organization_{identifier}_field_tags")
    assert tags.value == ["Oper"]
    assert "Tanz" in tags.options
    kind = app.selectbox(key=f"edit_organization_{identifier}_field_type")
    assert kind.value == "Stadttheater" and "Festival" in kind.options
    venue_editor = app.dataframe[1]
    assert venue_editor.value.to_dict("records") == [
        {"Name": "Großes Haus", "Plätze": "500"},
        {"Name": "Studio", "Plätze": ""},
    ]
    tags.set_value(["Oper", "Tanz"])
    kind.select("Festival")
    next(button for button in app.button if button.label == "Save").click().run()
    assert not app.exception and not app.error
    with Session(db) as session:
        saved = session.get(Organization, identifier)
        assert saved is not None
        assert saved.tags == ["Oper", "Tanz"] and saved.type == "Festival"
        assert saved.venues == {"Großes Haus": 500, "Studio": None}


def test_organization_editor_rejects_duplicate_venues(db) -> None:
    with Session(db) as session:
        theater = Organization(name="Theater", venues={"Studio": 100})
        session.add(theater)
        session.commit()
        identifier = theater.id
    app = AppTest.from_file(str(PRODUCTION_APP.with_name("organizations.py"))).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.run()
    venue_key = f"edit_organization_{identifier}_field_venues"
    app.session_state[venue_key] = {
        "edited_rows": {},
        "added_rows": [{"Name": "Studio", "Plätze": "200"}],
        "deleted_rows": [],
    }
    next(button for button in app.button if button.label == "Save").click().run()
    assert not app.exception
    assert any("eindeutige" in error.value for error in app.error), [error.value for error in app.error]
    with Session(db) as session:
        saved = session.get(Organization, identifier)
        assert saved is not None
        assert saved.venues == {"Studio": 100}


def test_organization_table_edits_and_deletes_selected_record(db) -> None:
    theater = Organization(name="Theater", address_locality="Berlin")
    with Session(db) as session:
        session.add(theater)
        session.commit()
        identifier = theater.id
    app = AppTest.from_file(str(PRODUCTION_APP.with_name("organizations.py"))).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"address_locality": "Bonn"}}, "added_rows": [], "deleted_rows": []}
    app.run()
    assert not app.exception and not app.error
    with Session(db) as session:
        saved = session.get(Organization, identifier)
        assert saved is not None
        assert saved.address_locality == "Bonn"
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.run()
    next(button for button in app.button if button.label == "Delete").click().run()
    assert not app.exception
    with Session(db) as session:
        assert session.get(Organization, identifier) is None


def test_organization_editor_handles_legacy_venue_list(db) -> None:
    with Session(db) as session:
        theater = Organization(name="Theater")
        session.add(theater)
        session.flush()
        identifier = theater.id
        session.exec(
            update(Organization)
            .where(col(Organization.id) == identifier)
            .values(venues=cast(Any, [{"Großes Haus": "500"}, {"Studio": ""}]))
        )
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP.with_name("organizations.py"))).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.run()
    assert not app.exception
    assert app.dataframe[1].value.to_dict("records") == [
        {"Name": "Großes Haus", "Plätze": "500"},
        {"Name": "Studio", "Plätze": ""},
    ]
    next(button for button in app.button if button.label == "Save").click().run()
    assert not app.exception and not app.error
    with Session(db) as session:
        saved = session.get(Organization, identifier)
        assert saved is not None
        assert saved.venues == {"Großes Haus": 500, "Studio": None}


def test_person_table_starts_with_name_type_and_life_dates(db) -> None:
    with Session(db) as session:
        session.add(Person(name="Example Person", type=["actor"]))
        session.commit()
    app = AppTest.from_file(str(PERSON_APP)).run()

    assert not app.exception
    table = app.dataframe[0]
    assert list(table.proto.column_order[:5]) == ["Auswahl", "name", "type", "born", "died"]
    assert table.value["type"].tolist() == [["actor"]]
    assert json.loads(table.proto.columns)["type"]["type_config"]["type"] == "list"


def test_cast_and_crew_editor_shows_person_name_without_ids(db) -> None:
    production = Production(name="Example Production")
    person = Person(name="Example Person")
    person_id = person.id
    with Session(db) as session:
        session.add(ProductionMembership(production=production, person=person, role_name="actor"))
        session.commit()

    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    dataframe_key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[dataframe_key] = {"selection": {"rows": [0], "columns": []}}
    app.query_params["tab"] = "Cast & Crew"
    app.run()

    assert not app.exception
    app.query_params["tab"] = "Cast & Crew"
    app.run()
    assert not app.exception
    editor = app.dataframe[1]
    assert "Example Person" in editor.value["person_id"].values
    assert str(person_id) not in str(editor.value)
    column_config = json.loads(editor.proto.columns)
    assert column_config["__id"]["hidden"]
    assert column_config["person_id"]["label"] == "Person"


def _select_productions(app: AppTest, indices: list[int]) -> AppTest:
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"selection": {"rows": indices, "columns": []}}
    return app.run()


def test_production_tabs_and_multiple_selection_roundtrip(db) -> None:
    productions = [Production(name=name) for name in ("Alpha", "Beta")]
    ids = [str(production.id) for production in productions]
    with Session(db) as session:
        session.add_all(productions)
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    _select_productions(app, [0])
    assert not app.exception
    assert [tab.label for tab in app.tabs] == [
        "Edit",
        "Profil & Inhalt",
        "Texte :grey-badge[0]",
        "Cast & Crew :grey-badge[0]",
    ]
    _select_productions(app, [0, 1])
    assert not app.exception
    assert app.query_params["production"] == ids
    name = next(widget for widget in app.text_input if widget.label == "Name")
    assert name.value == "Mehrere"
    assert name.disabled
    assert all(widget.label != "Felder ändern" for widget in app.multiselect)
    restored = AppTest.from_file(str(PRODUCTION_APP))
    restored.query_params.update(dict(app.query_params))
    restored.run()
    assert not restored.exception
    assert "2 Einträge gemeinsam bearbeiten" in [header.value for header in restored.subheader]
    assert restored.query_params["production"] == ids


def test_bulk_edit_changes_only_edited_fields_and_preserves_individual_list_values(db) -> None:
    with Session(db) as session:
        session.add_all(
            [
                Production(name="Alpha", duration=90, description="Common", tags=["Komödie", "Gemeinsam"]),
                Production(name="Beta", duration=120, description="Common", tags=["Drama", "Gemeinsam"]),
            ]
        )
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    _select_productions(app, [0, 1])
    assert not app.exception
    assert all(widget.label not in {"Performance Venues", "Performance Dates"} for widget in app.text_input)
    assert next(widget for widget in app.text_input if widget.label == "Description").value == "Common"
    duration = next(widget for widget in app.text_input if widget.label == "Duration (Mehrere)")
    duration.set_value("95")
    tags = next(widget for widget in app.text_area if widget.label == "Tags (Mehrere)")
    assert tags.value == "Gemeinsam"
    tags.set_value("Tragödie")
    next(button for button in app.button if button.label == "Änderungen auf alle anwenden").click().run()
    assert not app.exception
    with Session(db) as session:
        saved = session.exec(select(Production).order_by(Production.name)).all()
        assert [(row.name, row.duration, row.tags) for row in saved] == [
            ("Alpha", 95, ["Komödie", "Tragödie"]),
            ("Beta", 95, ["Drama", "Tragödie"]),
        ]
        assert all(row.description == "Common" for row in saved)


def test_bulk_edit_untouched_mixed_values_are_not_cleared(db) -> None:
    with Session(db) as session:
        session.add_all(
            [
                Production(name="Alpha", duration=90, description="One"),
                Production(name="Beta", duration=120, description="Two"),
            ]
        )
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    _select_productions(app, [0, 1])
    description = next(widget for widget in app.text_input if widget.label == "Description")
    assert description.disabled
    assert description.value == "Mehrere"
    next(widget for widget in app.text_input if widget.label == "Suggested Min Age").set_value("12")
    next(button for button in app.button if button.label == "Änderungen auf alle anwenden").click().run()
    assert not app.exception
    with Session(db) as session:
        saved = session.exec(select(Production).order_by(Production.name)).all()
        assert [(row.name, row.duration, row.description, row.suggested_min_age) for row in saved] == [
            ("Alpha", 90, "One", 12),
            ("Beta", 120, "Two", 12),
        ]


def test_bulk_edit_failure_rolls_back_whole_selection(db) -> None:
    production = Production(name="Alpha", duration=90)
    production_id = production.id
    with Session(db) as session:
        session.add(production)
        session.commit()
    with pytest.raises(ValueError, match="not found"):
        update_entities(
            Production,
            entity_ids=[str(production_id), "00000000-0000-0000-0000-000000000001"],
            payload={"duration": 95},
            actor_id=None,
            append_fields=set(),
        )
    with Session(db) as session:
        saved = session.get(Production, production_id)
        assert saved is not None
        assert saved.duration == 90


def test_bulk_sparte_add_preserves_other_tags_and_replace_is_facet_scoped(db) -> None:
    productions = [Production(name=name) for name in ("Alpha", "Beta")]
    ids = [production.id for production in productions]
    with Session(db) as session:
        sync_vocabulary(session)
        session.add_all(productions)
        session.commit()
        set_production_tags(session, ids[0], {"form.oper", "theme.migration"}, None)
        set_production_tags(session, ids[1], {"form.tanz", "premiere.ua"}, None)
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    _select_productions(app, [0, 1])
    assert not app.exception
    assert all(widget.label != "Facetten ändern" for widget in app.multiselect)
    assert len([widget for widget in app.multiselect if widget.label.startswith(("Profil:", "Inhalt:"))]) == 9
    next(widget for widget in app.multiselect if widget.label == "Profil: Sparte (Mehrere)").set_value(
        ["form.schauspiel"]
    )
    next(button for button in app.button if button.label == "Merkmale auf alle anwenden").click().run()
    assert not app.exception
    with Session(db) as session:
        rows = session.exec(select(ProductionTag).where(ProductionTag.status == TagStatus.PUBLISHED)).all()
        assignments = {(row.production_id, row.tag_code) for row in rows}
        assert assignments == {
            (ids[0], "form.oper"),
            (ids[0], "theme.migration"),
            (ids[0], "form.schauspiel"),
            (ids[1], "form.tanz"),
            (ids[1], "premiere.ua"),
            (ids[1], "form.schauspiel"),
        }
        assert all(row.origin == TagOrigin.MANUAL for row in rows)
        options = facet_options(session)
    _apply_bulk_tag_changes(ids, options, {"form": "Ersetzen"}, {"form": {"form.performance"}}, None)
    with Session(db) as session:
        rows = session.exec(select(ProductionTag).where(ProductionTag.status == TagStatus.PUBLISHED)).all()
        assert {(row.production_id, row.tag_code) for row in rows} == {
            (ids[0], "form.performance"),
            (ids[0], "theme.migration"),
            (ids[1], "form.performance"),
            (ids[1], "premiere.ua"),
        }


def test_bulk_tags_remove_only_shared_values_and_ignore_untouched_facets(db) -> None:
    productions = [Production(name=name) for name in ("Alpha", "Beta")]
    ids = [production.id for production in productions]
    with Session(db) as session:
        sync_vocabulary(session)
        session.add_all(productions)
        session.commit()
        set_production_tags(session, ids[0], {"form.schauspiel", "form.oper", "theme.migration"}, None)
        set_production_tags(session, ids[1], {"form.schauspiel", "form.tanz"}, None)
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    _select_productions(app, [0, 1])
    sparte = next(widget for widget in app.multiselect if widget.label == "Profil: Sparte (Mehrere)")
    assert sparte.value == ["form.schauspiel"]
    sparte.set_value([])
    next(button for button in app.button if button.label == "Merkmale auf alle anwenden").click().run()
    assert not app.exception
    with Session(db) as session:
        rows = session.exec(select(ProductionTag).where(ProductionTag.status == TagStatus.PUBLISHED)).all()
        assert {(row.production_id, row.tag_code) for row in rows} == {
            (ids[0], "form.oper"),
            (ids[0], "theme.migration"),
            (ids[1], "form.tanz"),
        }


def test_renaming_cast_and_crew_name_updates_shared_person(db) -> None:
    production = Production(name="Example Production")
    other_production = Production(name="Other Production")
    production_id = production.id
    person = Person(name="Original Name")
    person_id = person.id
    with Session(db) as session:
        session.add_all(
            [
                ProductionMembership(production=production, person=person, role_name="actor"),
                ProductionMembership(production=other_production, person=person, role_name="director"),
            ]
        )
        session.commit()
    with Session(db) as session:
        membership = session.exec(
            select(ProductionMembership).where(ProductionMembership.production_id == production_id)
        ).one()
    person_field = next(
        field
        for field in _build_fields(
            ProductionMembership,
            field_overrides={
                "person_id": {"kind": "fk_select", "fk_model": Person, "fk_display": "name"},
                "production_id": {"exclude": True},
            },
        )
        if field.name == "person_id"
    )
    resolved_id = _rename_existing_fk_if_changed(
        person_field,
        "Renamed Person",
        membership,
        {str(person_id): "Original Name"},
        {"payload_field": "name", "rename_existing": True},
        "test",
    )

    assert resolved_id == str(person_id)
    with Session(db) as session:
        saved_person = session.get(Person, person_id)
        memberships = session.exec(select(ProductionMembership)).all()
        assert saved_person is not None and saved_person.name == "Renamed Person"
        assert len(memberships) == 2
        assert {membership.person_id for membership in memberships} == {person_id}
