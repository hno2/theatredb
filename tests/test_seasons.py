import datetime as dt
from uuid import UUID

import pytest
from alembic import command
from sqlalchemy import inspect
from sqlmodel import Session, SQLModel, create_engine, select
from streamlit.testing.v1 import AppTest

from backend import config, user_management
from backend.data_quality import season_label
from backend.entity_management import delete_entity, get_organization_profile
from backend.models import (
    EntityType,
    Organization,
    OrganizationName,
    OrganizationSeason,
    Person,
    Production,
    SeasonPerson,
    SeasonProduction,
)
from backend.reconciliation import merge_entities_in_session, merge_entity, preview_entity_merge
from backend.scd2 import SCD2History
from backend.seasons import (
    add_matching_premieres,
    create_season,
    matching_premieres,
    save_person,
    save_production,
    season_entries,
    season_years,
)
from backend.writes import EntityWriter
from frontend.auth import Principal
from frontend.views.organization import load_organization_profile


@pytest.fixture
def seasons(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'seasons.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    with Session(engine) as session:
        house = Organization(name="Theater")
        person = Person(name="Alex")
        production = Production(name="Hamlet", organization_id=house.id, premiere=dt.datetime(2020, 1, 1))
        session.add_all([house, person, production])
        session.commit()
        ids = house.id, person.id, production.id
    yield engine, ids
    load_organization_profile.clear()
    engine.dispose()


def test_season_records_are_explicit_audited_and_independent(seasons):
    engine, (house, person, production) = seasons
    with Session(engine) as session:
        save_person(session, house, person, 2026, ensemble=True, functions=["Intendanz", "Regie"], actor_id="editor")
        save_production(session, house, production, 2026, kind="revival", date=dt.date(2026, 9, 1), actor_id="editor")
        save_production(session, house, production, 2027, kind="revival", date=None, actor_id="editor")
        session.commit()
        people, productions = season_entries(session, house)
        assert people[0]["functions"] == ["Intendanz", "Regie"]
        assert {row["season_start_year"] for row in productions} == {2026, 2027}
        stored_production = session.get(Production, production)
        assert stored_production is not None
        assert stored_production.premiere == dt.datetime(2020, 1, 1)
        assert len(session.exec(select(SCD2History)).all()) == 3
        with pytest.raises(ValueError, match="Ensemble"):
            save_person(session, house, person, 2026, ensemble=False, functions=[], actor_id="editor")
        with pytest.raises(ValueError, match="Kategorie"):
            save_production(session, house, production, 2026, kind="other", date=None, actor_id="editor")
    for model, entity_id in ((Organization, house), (Person, person), (Production, production)):
        with pytest.raises(ValueError, match="Spielzeiteinträge"):
            delete_entity(model, entity_id=str(entity_id), actor_id="editor")
    profile = get_organization_profile(str(house))
    assert profile["season_people"][0]["name"] == "Alex"
    assert {row["kind"] for row in profile["season_productions"]} == {"revival"}


def test_person_merge_refuses_colliding_season_entries(seasons):
    engine, (house, person, _) = seasons
    with Session(engine) as session:
        duplicate = Person(name="Alex")
        session.add(duplicate)
        session.flush()
        save_person(session, house, person, 2026, ensemble=True, functions=[], actor_id="editor")
        save_person(session, house, duplicate.id, 2026, ensemble=False, functions=["Intendanz"], actor_id="editor")
        session.commit()
        revision = preview_entity_merge(EntityType.PERSON, [person, duplicate.id], target_id=person)["revision"]
        with pytest.raises(ValueError, match="Spielzeiteinträge"):
            merge_entities_in_session(
                session,
                EntityType.PERSON,
                [person, duplicate.id],
                target_id=person,
                revision=revision,
                actor_id="editor",
            )
        session.rollback()
        assert len(session.exec(select(SeasonPerson)).all()) == 2


def test_editor_adds_and_edits_season_entries(seasons):
    engine, (house, _, production_id) = seasons
    app = AppTest.from_string("""
import streamlit as st
from frontend.management.seasons import render_season_editor
render_season_editor({"id": st.session_state.house})
""")
    app.session_state.house = str(house)
    app.session_state["_principal"] = Principal(UUID(int=7), "Editor", is_admin=True)
    app.run()
    assert not app.exception
    picker = next(widget for widget in app.selectbox if widget.label == "Produktion auswählen")
    picker.select(next(option for option in picker.options if option.startswith("Hamlet"))).run()
    assert not app.exception
    next(widget for widget in app.selectbox if widget.label == "Art").select("Wiederaufnahme")
    next(widget for widget in app.button if widget.label == "Produktion speichern").click().run()
    assert not app.exception
    next(widget for widget in app.text_input if widget.label == "Person suchen").set_value("Alex").run()
    next(widget for widget in app.selectbox if widget.label == "Person auswählen").select_index(0).run()
    next(widget for widget in app.text_area if widget.label.startswith("Weitere Funktionen")).set_value(
        "Intendanz\nRegie"
    )
    next(widget for widget in app.button if widget.label == "Person speichern").click().run()
    assert not app.exception
    with Session(engine) as session:
        assert session.exec(select(SeasonProduction)).one().kind == "revival"
        assert session.exec(select(SeasonPerson)).one().functions == ["Intendanz", "Regie"]
        assert session.exec(select(SeasonProduction)).one().season_start_year == config.CURRENT_SEASON_START_YEAR
    link = next(item for item in app.markdown if "Hamlet</a>" in item.value)
    assert f"detail?kind=production&amp;id={production_id}" in link.value
    remove = next(widget for widget in app.button if widget.label == ":material/delete:")
    assert remove.proto.type == "tertiary"
    assert "Hamlet aus dieser Spielzeit entfernen" in remove.proto.help
    remove.click().run()
    assert not app.exception
    with Session(engine) as session:
        assert not session.exec(select(SeasonProduction)).all()
        assert session.exec(select(SeasonPerson)).one()


def test_public_season_selector_shows_recorded_entries(seasons):
    engine, (house, person, production) = seasons
    with Session(engine) as session:
        save_person(session, house, person, 2025, ensemble=False, functions=["Intendanz"], actor_id="editor")
        save_production(session, house, production, 2026, kind="revival", date=dt.date(2026, 9, 1), actor_id="editor")
        session.commit()
        people, productions = season_entries(session, house)
    app = AppTest.from_string("""
import streamlit as st
from frontend.views.organization import render_seasons
render_seasons(st.session_state.profile)
""")
    app.session_state.profile = {"id": str(house), "season_people": people, "season_productions": productions}
    app.run()
    assert not app.exception
    assert [item.value for item in app.subheader] == [
        "Produktionen :grey-badge[1]",
        "Ensemble & Leitung :grey-badge[0]",
    ]
    assert any("Wiederaufnahme" in item.value and "01.09.2026" in item.value for item in app.caption)
    app.selectbox[0].select("2025/26").run()
    assert not app.exception
    assert [item.value for item in app.subheader] == [
        "Produktionen :grey-badge[0]",
        "Ensemble & Leitung :grey-badge[1]",
    ]
    assert any("Intendanz" in item.value for item in app.caption)


def test_bulk_premieres_overlap_and_preserve_existing(seasons):
    engine, (house, _, original) = seasons
    with Session(engine) as session:
        other = Organization(name="Other")
        session.add(other)
        fixtures = [
            Production(name=name, organization_id=house, premiere=value)
            for name, value in (
                ("Before", "2026-08-31"),
                ("Start", "2026-09-01"),
                ("End", "2027-08-31"),
                ("After", "2027-09-01"),
                ("Month", "2026-09"),
                ("Year", "2027"),
                ("No date", None),
                ("Existing", "2026-10-01"),
            )
        ]
        session.add_all([*fixtures, Production(name="Other house", organization_id=other.id, premiere="2026-10-01")])
        session.commit()
        existing = next(row for row in fixtures if row.name == "Existing")
        save_production(session, house, existing.id, 2026, kind="revival", date=None, actor_id="editor")
        session.commit()
        assert {row.name for row in matching_premieres(session, house, 2026)} == {"Start", "End", "Month", "Year"}
        assert add_matching_premieres(session, house, 2026, actor_id="editor") == 4
        session.commit()
        assert add_matching_premieres(session, house, 2026, actor_id="editor") == 0
        entries = session.exec(select(SeasonProduction)).all()
        by_id = {row.production_id: row for row in entries}
        assert by_id[existing.id].kind == "revival"
        assert by_id[next(row.id for row in fixtures if row.name == "Start")].date == dt.date(2026, 9, 1)
        assert by_id[next(row.id for row in fixtures if row.name == "Year")].date is None
        assert by_id[next(row.id for row in fixtures if row.name == "Month")].date is None
        assert original not in by_id
        assert len(session.exec(select(SCD2History)).all()) == 5


def test_organization_tabs_bulk_add_and_remove(seasons):
    engine, (house, _, _) = seasons
    year = config.CURRENT_SEASON_START_YEAR
    with Session(engine) as session:
        production = Production(name="Season premiere", organization_id=house, premiere=f"{year}-09-01")
        production_id = production.id
        session.add(production)
        session.commit()
    app = AppTest.from_file("../frontend/management/organizations.py")
    app.session_state["_principal"] = Principal(UUID(int=7), "Editor", is_admin=True)
    app.query_params["organization"] = str(house)
    app.run()
    assert not app.exception
    assert [tab.label for tab in app.tabs] == [
        "Allgemein",
        "Aktuelle Spielzeit :grey-badge[0]",
        "Weitere Namen :grey-badge[0]",
        "Leitung & Menschen :grey-badge[0]",
        "Datenqualität",
    ]
    assert app.text_input(key=f"edit_organization_{house}_field_name").value == "Theater"
    app.query_params["tab"] = "Aktuelle Spielzeit"
    app.run()
    assert not app.exception
    app.button(key=f"season_add_premieres_{house}_{year}").click().run()
    assert not app.exception
    assert not app.error
    assert app.tabs[1].label == "Aktuelle Spielzeit :grey-badge[1]"
    with Session(engine) as session:
        entry = session.exec(select(SeasonProduction)).one()
        assert entry.production_id == production_id
        entry_id = entry.id
    app.button(key=f"season_remove_{entry_id}").click().run()
    assert not app.exception
    assert app.tabs[1].label == "Aktuelle Spielzeit :grey-badge[0]"
    app.query_params["tab"] = "Leitung & Menschen"
    app.run()
    assert not app.exception
    assert len(app.dataframe) == 2
    app.query_params["tab"] = "Datenqualität"
    app.run()
    assert not app.exception
    assert any("Spielzeit" in button.label for button in app.button)


def test_organization_editor_adds_historical_and_alternative_names(seasons):
    engine, (house, _, _) = seasons
    app = AppTest.from_file("../frontend/management/organizations.py")
    app.session_state["_principal"] = Principal(UUID(int=7), "Editor", is_admin=True)
    app.query_params["organization"] = str(house)
    app.query_params["tab"] = "Weitere Namen"
    app.run()
    prefix = f"add_OrganizationName_{house}_field_"
    for name, kind in (("Landestheater", "historical"), ("BST", "alternative")):
        app.text_input(key=prefix + "name").set_value(name)
        app.selectbox(key=prefix + "kind").select(kind)
        if kind == "historical":
            app.text_input(key=prefix + "start_date").set_value("1747")
            app.text_input(key=prefix + "end_date").set_value("1850")
            app.text_input(key=prefix + "evidence").set_value("Archiv")
        next(button for button in app.button if button.label == "Add to Weitere Namen").click().run()
        assert not app.exception and not app.error
    with Session(engine) as session:
        names = {row.name: row for row in session.exec(select(OrganizationName)).all()}
        assert names["BST"].kind == "alternative"
        assert names["Landestheater"].kind == "historical"
        assert names["Landestheater"].start_date_precision == "year"
        assert names["Landestheater"].evidence == "Archiv"
    with pytest.raises(ValueError, match="Weitere Namen"):
        delete_entity(Organization, entity_id=str(house), actor_id="editor")


def test_migration_creates_season_tables():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        migration = user_management.alembic_config(connection)
        command.upgrade(migration, "0018")
        command.upgrade(migration, "0020")
        assert {"organizationseason", "seasonperson", "seasonproduction"} <= set(inspect(connection).get_table_names())
    engine.dispose()


def test_create_previous_season_add_revival_and_remove(seasons):
    engine, (house, _, original) = seasons
    with Session(engine) as session:
        past = Production(name="Past premiere", organization_id=house, premiere="2024-10-01")
        future = Production(name="Future premiere", organization_id=house, premiere="2025-08-31")
        session.add_all([past, future])
        session.commit()
        past_id, future_id = past.id, future.id
    app = AppTest.from_string("""
import streamlit as st
from frontend.management.seasons import render_season_editor
render_season_editor({"id": st.session_state.house})
""")
    app.session_state.house = str(house)
    app.session_state["_principal"] = Principal(UUID(int=7), "Editor", is_admin=True)
    app.run()
    assert app.selectbox(key=f"season_selected_{house}").value == config.CURRENT_SEASON_START_YEAR
    app.number_input[0].set_value(2024)
    next(button for button in app.button if button.label == "Spielzeit anlegen").click().run()
    assert not app.exception
    assert app.selectbox(key=f"season_selected_{house}").value == 2024
    with Session(engine) as session:
        assert 2024 in season_years(session, house)
        assert len(session.exec(select(OrganizationSeason)).all()) == 1
        create_season(session, house, 2024, actor_id="editor")
        session.commit()
        assert len(session.exec(select(OrganizationSeason)).all()) == 1
    fresh = AppTest.from_string("""
import streamlit as st
from frontend.management.seasons import render_season_editor
render_season_editor({"id": st.session_state.house})
""")
    fresh.session_state.house = str(house)
    fresh.session_state["_principal"] = Principal(UUID(int=7), "Editor", is_admin=True)
    fresh.run()
    assert "2024/25" in fresh.selectbox(key=f"season_selected_{house}").options
    assert fresh.selectbox(key=f"season_selected_{house}").value == config.CURRENT_SEASON_START_YEAR
    assert any("Past premiere" in item.value for item in app.text)
    app.button(key=f"season_add_premieres_{house}_2024").click().run()
    assert not app.exception
    with Session(engine) as session:
        entries = session.exec(select(SeasonProduction)).all()
        assert {entry.production_id for entry in entries} == {past_id, future_id}
        assert all(entry.season_start_year == 2024 for entry in entries)
        entry_id = next(entry.id for entry in entries if entry.production_id == past_id)
    app.button(key=f"season_remove_{entry_id}").click().run()
    app.text_input(key=f"season_production_search_{house}_2024").set_value("Hamlet").run()
    picker = next(widget for widget in app.selectbox if widget.label == "Produktion auswählen")
    picker.select(next(option for option in picker.options if option.startswith("Hamlet"))).run()
    next(widget for widget in app.selectbox if widget.label == "Art").select("Wiederaufnahme")
    next(button for button in app.button if button.label == "Produktion speichern").click().run()
    assert not app.exception
    with Session(engine) as session:
        entries = session.exec(select(SeasonProduction)).all()
        assert {entry.production_id for entry in entries} == {original, future_id}
        assert next(entry for entry in entries if entry.production_id == original).kind == "revival"
    app.selectbox(key=f"season_selected_{house}").select(season_label(config.CURRENT_SEASON_START_YEAR)).run()
    app.selectbox(key=f"season_selected_{house}").select("2024/25").run()
    assert not app.exception
    assert any(item.value == "Wiederaufnahme" for item in app.text)


def test_future_premieres_are_included_and_empty_seasons_survive_merge(seasons):
    engine, (house, _, _) = seasons
    year = config.CURRENT_SEASON_START_YEAR + 2
    with Session(engine) as session:
        target = session.get(Organization, house)
        assert target is not None
        other = Organization(name="Duplicate theatre")
        production = Production(name="Future", organization_id=house, premiere=f"{year}-10-01")
        session.add_all([other, production])
        session.flush()
        create_season(session, house, 2024, actor_id="editor")
        create_season(session, other.id, 2024, actor_id="editor")
        create_season(session, other.id, 2023, actor_id="editor")
        session.commit()
        assert [row.name for row in matching_premieres(session, house, year)] == ["Future"]
        writes = EntityWriter(session, "editor")
        merge_entity(writes, EntityType.ORGANIZATION, target, str(other.id))
        writes.finish()
        session.commit()
        assert season_years(session, house) == {2023, 2024}
        assert len(session.exec(select(OrganizationSeason)).all()) == 2
