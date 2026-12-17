import json
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, create_engine, select
from streamlit.testing.v1 import AppTest

from backend import entity_management, user_management
from backend.api import app as api
from backend.models import Organization, OrganizationVenue, Performance, Production, Venue
from backend.orif import orif_document
from backend.reconciliation import merge_entity
from backend.taxonomy import set_production_tags, sync_vocabulary
from backend.writes import EntityWriter


def test_touring_and_amateur_venues_are_independent_of_business_address(db) -> None:
    company = Organization(name="Touring", street_address="Office 1", address_locality="München")
    amateur = Organization(name="Amateurverein")
    host = Organization(name="Stadthalle", address_locality="Karlsruhe")
    venue = Venue(
        name="Großer Saal",
        organization_id=host.id,
        street_address="Bühnenplatz 1",
        postal_code="76133",
        address_locality="Karlsruhe",
    )
    second = Venue(name="Studio", organization_id=host.id, address_locality="Karlsruhe")
    production = Production(name="Tour", organization_id=company.id)
    company_id, amateur_id, host_id, venue_id, second_id, production_id = (
        company.id,
        amateur.id,
        host.id,
        venue.id,
        second.id,
        production.id,
    )
    with Session(db) as session:
        session.add_all([company, amateur, host, venue, second, production])
        session.commit()

    entity_management.create_entity(
        OrganizationVenue, payload={"organization_id": amateur_id, "venue_id": venue_id}, actor_id="editor"
    )
    for date, selected in (("2099-01-02T19:30", venue_id), ("2099-01-16T20:00", second_id)):
        entity_management.create_entity(
            Performance,
            payload={"production_id": production_id, "date": date, "venue_id": selected},
            actor_id="editor",
        )

    data = entity_management.get_entity_graph(Production, str(production_id))
    assert data["performance_dates"] == ["2099-01-02T19:30", "2099-01-16T20:00"]
    assert [row["venue"]["name"] for row in data["performances"]] == ["Großer Saal", "Studio"]
    assert {row["name"] for row in entity_management.get_organization_profile(str(company_id))["physical_venues"]} == {
        "Großer Saal",
        "Studio",
    }
    assert entity_management.get_organization_profile(str(amateur_id))["physical_venues"][0]["id"] == str(venue_id)

    events = orif_document(data["organization"], [data])["productions"][0]["events"]
    assert [event["location"][0]["name"] for event in events] == ["Großer Saal", "Studio"]
    assert events[0]["location"][0]["address"]["streetAddress"] == "Bühnenplatz 1"
    assert "address" not in events[1]["location"][0]
    without_venue = orif_document(data["organization"], [{**data, "performances": [], "performance_venues": {}}])[
        "productions"
    ][0]["events"]
    assert all("location" not in event for event in without_venue)
    with TestClient(api) as client:
        detail = client.get(f"/api/productions/{production_id}").json()
        assert detail["performances"][0]["venue"]["organization"]["name"] == "Stadthalle"
        host_detail = client.get(f"/api/organizations/{host_id}").json()
        assert {venue["name"] for venue in host_detail["hosted_venues"]} == {"Großer Saal", "Studio"}
        amateur_detail = client.get(f"/api/organizations/{amateur_id}").json()
        assert amateur_detail["venue_links"][0]["venue"]["name"] == "Großer Saal"
        for path in (f"/api/organizations/{company_id}/orif", f"/api/productions/{production_id}/orif"):
            response = client.get(path)
            assert response.status_code == 200
            assert response.json()["productions"][0]["events"] == events

    with pytest.raises(IntegrityError):
        entity_management.create_entity(
            Performance,
            payload={"production_id": production_id, "date": "2099-01-02T19:30", "venue_id": second_id},
            actor_id="editor",
        )
    with pytest.raises(ValueError, match="Spielstätten"):
        entity_management.delete_entity(Venue, entity_id=str(venue_id), actor_id="editor")
    with pytest.raises(IntegrityError):
        entity_management.create_entity(
            Venue,
            payload={"organization_id": host_id, "name": "Großer Saal"},
            actor_id="editor",
        )

    entity_management.update_entity(
        Production,
        entity_id=str(production_id),
        payload={"performance_dates": ["2099-01-16T20:00"]},
        actor_id="editor",
    )
    with Session(db) as session:
        assert [row.date for row in session.exec(select(Performance)).all()] == ["2099-01-16T20:00"]
        row = session.get(Production, production_id)
        assert row is not None
        writer = EntityWriter(session, "import")
        writer.update(row, {"performance_dates": []})
        writer.finish()
        session.commit()
        assert session.exec(select(Performance)).all() == []


def test_legacy_venues_migrate_without_copying_organization_address() -> None:
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE organization (id CHAR(32) PRIMARY KEY, venues JSON)"))
        connection.execute(text("CREATE TABLE production (id CHAR(32) PRIMARY KEY)"))
        identifier = uuid4().hex
        connection.execute(
            text("INSERT INTO organization VALUES (:id, :venues)"),
            {"id": identifier, "venues": json.dumps([{"Großer Saal": "500"}, {"Studio": ""}])},
        )
        config = user_management.alembic_config(connection)
        command.stamp(config, "0035")
        command.upgrade(config, "0036")
        rows = connection.execute(text("SELECT name, capacity, street_address FROM venue ORDER BY name")).all()
        assert rows == [("Großer Saal", 500, None), ("Studio", None, None)]
        command.downgrade(config, "0035")
        assert connection.execute(text("SELECT venues FROM organization")).scalar_one()
    engine.dispose()


def test_production_merge_preserves_venue_assignments_and_blocks_date_conflicts(db) -> None:
    venue = Venue(name="Stadthalle")
    target = Production(name="Tour")
    duplicate = Production(name="Tour duplicate")
    target_id, duplicate_id, venue_id = target.id, duplicate.id, venue.id
    with Session(db) as session:
        session.add_all([venue, target, duplicate])
        session.commit()
    for identifier, date in ((target_id, "2099-01-02"), (duplicate_id, "2099-01-16")):
        entity_management.create_entity(
            Performance,
            payload={"production_id": identifier, "date": date, "venue_id": venue_id},
            actor_id="editor",
        )
    with Session(db) as session:
        writer = EntityWriter(session, "editor")
        target = session.get(Production, target_id)
        assert target is not None
        merge_entity(writer, target._entity_type, target, str(duplicate_id))
        writer.finish()
        session.commit()
        assert target.performance_dates == ["2099-01-02", "2099-01-16"]
        assert {row.production_id for row in session.exec(select(Performance))} == {target_id}

    conflict = Production(name="Conflicting tour")
    conflict_id = conflict.id
    with Session(db) as session:
        session.add(conflict)
        session.commit()
    entity_management.create_entity(
        Performance,
        payload={"production_id": conflict_id, "date": "2099-01-02", "venue_id": venue_id},
        actor_id="editor",
    )
    with Session(db) as session:
        target = session.get(Production, target_id)
        assert target is not None
        with pytest.raises(ValueError, match="selben Termin"):
            merge_entity(EntityWriter(session, "editor"), target._entity_type, target, str(conflict_id))
        session.rollback()
        assert session.get(Production, conflict_id) is not None


def test_domain_writer_adds_and_moves_performance_dates(db) -> None:
    production = Production(name="Tour")
    venue = Venue(name="Stadthalle")
    with Session(db) as session:
        session.add_all([production, venue])
        session.flush()
        writer = EntityWriter(session, "editor")
        performance = writer.create(
            Performance,
            {"production_id": production.id, "date": "2099-01-02", "venue_id": venue.id},
        )
        writer.update(performance, {"date": "2099-01-03T19:30"})
        writer.finish()
        session.commit()
        assert production.performance_dates == ["2099-01-02", "2099-01-03T19:30"]


def test_focused_profile_excludes_venues_used_only_by_filtered_productions(db) -> None:
    company = Organization(name="Company")
    host = Organization(name="Host")
    included = Production(name="Play", organization_id=company.id)
    excluded = Production(name="Other", organization_id=company.id)
    venue = Venue(name="Play venue", organization_id=host.id)
    other_venue = Venue(name="Other venue", organization_id=host.id)
    company_id = company.id
    with Session(db) as session:
        sync_vocabulary(session)
        session.add_all([company, host, included, excluded, venue, other_venue])
        session.flush()
        set_production_tags(session, included.id, {"form.schauspiel"}, "editor")
        writer = EntityWriter(session, "editor")
        for production, place in ((included, venue), (excluded, other_venue)):
            writer.create(
                Performance,
                {"production_id": production.id, "date": "2099-01-02", "venue_id": place.id},
            )
        writer.finish()
        session.commit()
    profile = entity_management.get_organization_profile(str(company_id), focused=True)
    assert [place["name"] for place in profile["physical_venues"]] == ["Play venue"]
    assert profile["physical_venues"][0]["organization"] is None


def test_public_performance_list_shows_each_host_and_venue() -> None:
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from frontend.views.production import _render_performances\n"
        "_render_performances(st.session_state.data)"
    )
    app.session_state.data = {
        "performance_dates": ["2099-01-02T19:30", "2099-01-16T20:00"],
        "performances": [
            {
                "date": "2099-01-02T19:30",
                "venue": {
                    "name": "Großer Saal",
                    "address_locality": "München",
                    "organization": {"name": "Kammerspiele", "id": str(uuid4())},
                },
            },
            {"date": "2099-01-16T20:00", "venue": {"name": "Stadthalle", "address_locality": "Karlsruhe"}},
        ],
    }
    app.run()
    assert not app.exception
    content = " ".join(row.value for row in app.markdown)
    assert "Großer Saal" in content and "Kammerspiele" in content and "München" in content
    assert "Stadthalle" in content and "Karlsruhe" in content


def test_management_links_shared_venue_and_records_performance(db) -> None:
    company = Organization(name="Amateurverein")
    host = Organization(name="Stadthalle")
    production = Production(name="Gastspiel", organization_id=company.id)
    company_id, host_id, production_id = company.id, host.id, production.id
    with Session(db) as session:
        session.add_all([company, host, production])
        session.commit()

    root = Path(__file__).resolve().parents[1]
    organizations = AppTest.from_file(str(root / "frontend/management/organizations.py")).run()
    key = organizations.dataframe[0].proto.id.rsplit("-", 1)[1]
    index = organizations.dataframe[0].value["name"].tolist().index("Stadthalle")
    organizations.session_state[key] = {"edited_rows": {index: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    organizations.query_params["tab"] = "Betriebene Spielstätten"
    organizations.run()
    organizations.text_input(key=f"add_Venue_{host_id}_field_name").input("Großer Saal")
    organizations.text_input(key=f"add_Venue_{host_id}_field_address_locality").input("Karlsruhe")
    next(button for button in organizations.button if button.label == "Add to Betriebene Spielstätten").click().run()
    assert not organizations.exception and not organizations.error
    with Session(db) as session:
        venue = session.exec(select(Venue)).one()
        assert (venue.organization_id, venue.address_locality) == (host_id, "Karlsruhe")
        venue_id = venue.id

    organizations = AppTest.from_file(str(root / "frontend/management/organizations.py")).run()
    key = organizations.dataframe[0].proto.id.rsplit("-", 1)[1]
    index = organizations.dataframe[0].value["name"].tolist().index("Amateurverein")
    organizations.session_state[key] = {"edited_rows": {index: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    organizations.query_params["tab"] = "Genutzte Spielstätten"
    organizations.run()
    organizations.text_input(key=f"add_OrganizationVenue_{company_id}_fk_search_venue_id").input("Großer").run()
    picker = organizations.multiselect(key=f"add_OrganizationVenue_{company_id}_fk_pick_venue_id")
    picker.select(picker.options[0])
    next(button for button in organizations.button if button.label == "Add to Genutzte Spielstätten").click().run()
    assert not organizations.exception and not organizations.error

    productions = AppTest.from_file(str(root / "frontend/management/productions.py")).run()
    key = productions.dataframe[0].proto.id.rsplit("-", 1)[1]
    productions.session_state[key] = {"selection": {"rows": [0], "columns": []}}
    productions.query_params["tab"] = "Vorstellungen & Spielstätten"
    productions.run()
    productions.text_input(key=f"add_Performance_{production_id}_fk_search_venue_id").input("Großer").run()
    picker = productions.multiselect(key=f"add_Performance_{production_id}_fk_pick_venue_id")
    picker.select(picker.options[0])
    productions.text_input(key=f"add_Performance_{production_id}_field_date").input("2099-01-02T19:30")
    next(button for button in productions.button if button.label == "Add to Vorstellungen & Spielstätten").click().run()
    assert not productions.exception and not productions.error
    with Session(db) as session:
        assert session.exec(select(OrganizationVenue)).one().venue_id == venue_id
        performance = session.exec(select(Performance)).one()
        assert (performance.date, performance.venue_id) == ("2099-01-02T19:30", venue_id)
        saved = session.get(Production, production_id)
        assert saved is not None
        assert saved.performance_dates == ["2099-01-02T19:30"]
