import uuid

import pytest
from sqlmodel import Session, SQLModel, create_engine, select
from streamlit.testing.v1 import AppTest

from backend import user_management
from backend.ingestion.theatertexte import Work, import_works
from backend.models import EntityType, Organization, OrganizationName, ReconciliationCase, Source, SourceRecord
from backend.reconciliation import _dependencies, propose_record
from backend.theatertexte_mapping import apply_mappings, organization_groups, organization_key, organization_mappings
from backend.writes import entity_snapshot
from frontend.auth import Principal
from frontend.management import theatertexte_mapping as ui


@pytest.fixture
def db(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mapping.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    ui._refresh()
    yield engine
    ui._refresh()
    engine.dispose()


def _legacy(session, source, name, city=None, status="pending"):
    key = f"performance:{uuid.uuid4()}"
    case = propose_record(
        EntityType.ORGANIZATION,
        {"name": name, **({"address_locality": city} if city else {})},
        source_id=source.id,
        record_key=key + ":organization",
        external_id=key + ":organization",
        context={"evidence_url": "https://www.theatertexte.de/example"},
        session=session,
    )
    case.status = status
    session.add(case)
    production = propose_record(
        EntityType.PRODUCTION,
        {"name": "Aufführung"},
        source_id=source.id,
        record_key=key,
        context={"dependencies": [{"case_id": str(case.id), "field": "organization_id"}]},
        session=session,
    )
    return case, production


def _choice(group, target):
    return {"key": group["key"], "revision": group["revision"], "target": entity_snapshot(target)}


def test_groups_keep_city_and_decisions_separate_and_only_preselect_unique_name_and_city(db):
    with Session(db) as session:
        source = Source(name="theatertexte.de")
        other = Source(name="Other")
        target = Organization(name="Bühne", address_locality="Berlin")
        session.add_all(
            [
                source,
                other,
                target,
                Organization(name="Doppel", address_locality="Berlin"),
                Organization(name="Doppel", address_locality="Berlin"),
            ]
        )
        session.flush()
        _legacy(session, source, "Bühne", "Berlin")
        _legacy(session, source, "BÜHNE!", "BERLIN")
        _legacy(session, source, "Bühne", "Potsdam")
        _legacy(session, source, "Bühne")
        _legacy(session, source, "Doppel", "Berlin")
        _legacy(session, source, "Erledigt", status="approved")
        _legacy(session, source, "Abgelehnt", status="rejected")
        _legacy(session, other, "Fremde Quelle")
        groups = organization_groups(session)
        assert len(groups) == 4
        assert groups[0]["performance_count"] == 2
        assert len(groups[0]["case_ids"]) == 2
        assert groups[0]["suggestion"]["id"] == str(target.id)
        assert all(group["suggestion"] is None for group in groups[1:])
        session.add(Organization(name="Bühne", address_locality="Potsdam"))
        session.flush()
        refreshed = organization_groups(session)
        assert sum(group["suggestion"] is not None for group in refreshed) == 2


def test_group_mapping_preserves_metadata_history_and_decisions_and_unblocks_dependencies(db):
    with Session(db) as session:
        source = Source(name="theatertexte.de")
        target = Organization(name="Heutiges Theater", address_locality="Chemnitz")
        session.add_all([source, target])
        session.flush()
        first, production = _legacy(session, source, "Historisches Theater", "Karl-Marx-Stadt")
        second, _ = _legacy(session, source, "Historisches Theater", "Karl-Marx-Stadt")
        rejected, _ = _legacy(session, source, "Historisches Theater", "Karl-Marx-Stadt", status="rejected")
        before = entity_snapshot(target)
        group = organization_groups(session)[0]
        assert apply_mappings(session, [_choice(group, target)], actor_id="admin") == 2
        session.commit()
        session.refresh(target)
        assert entity_snapshot(target) == before
        assert first.status == second.status == "approved"
        assert first.target_id == second.target_id == target.id
        assert first.actor_id == second.actor_id == "admin"
        assert first.context["decision"]["fields"] == []
        assert rejected.status == "rejected"
        incoming, blocked = _dependencies(session, production)
        assert incoming["organization_id"] == str(target.id) and not blocked
        assert production.status == "pending"
        assert not organization_groups(session)
        assert organization_mappings(session, source.id)[group["key"]].id == target.id
        assert len(session.exec(select(Organization)).all()) == 1


@pytest.mark.parametrize("change", ["case", "target", "mapping", "namesake"])
def test_changed_previews_and_conflicting_aliases_roll_back_whole_batch(db, change):
    with Session(db) as session:
        source = Source(name="theatertexte.de")
        target = Organization(name="First", address_locality="Berlin")
        other = Organization(name="Other")
        session.add_all([source, target, other])
        session.flush()
        first, _ = _legacy(session, source, "First", "Berlin")
        second, _ = _legacy(session, source, "Second")
        groups = {group["incoming"]["name"]: group for group in organization_groups(session)}
        choices = [_choice(groups[name], target) for name in ("First", "Second")]
        if change == "case":
            second.incoming = {**second.incoming, "address_locality": "New city"}
            session.add(second)
        elif change == "target":
            target.name = "Renamed"
            session.add(target)
        elif change == "namesake":
            session.add(Organization(name="First", address_locality="Berlin"))
        else:
            session.add(
                SourceRecord(
                    source_id=source.id,
                    entity_type=EntityType.ORGANIZATION,
                    entity_id=other.id,
                    record_key=groups["Second"]["key"],
                )
            )
        session.commit()
        with pytest.raises(ValueError):
            apply_mappings(session, choices, actor_id="admin")
        session.rollback()
        assert first.status == second.status == "pending"
        assert first.target_id is second.target_id is None


def test_import_shares_org_cases_remembers_alias_and_preserves_performance_identity(db):
    works = [
        Work(
            text={
                "title": "Ein Stück",
                "authors": ["Ada Beispiel"],
                "url": f"https://www.theatertexte.de/nav/2/2/3/werk?verlag_id=example&wid={index}",
            },
            publisher="Example",
            performance_history=["UA: 17.11.1956 Oldtown, Historische Bühne"],
        )
        for index in range(3)
    ]
    with Session(db) as session:
        import_works(session, works[:2])
        groups = organization_groups(session)
        assert len(groups) == 1
        assert len(groups[0]["case_ids"]) == 1
        assert groups[0]["performance_count"] == 2
        target = Organization(name="Heutige Bühne", address_locality="Newtown")
        session.add(target)
        session.flush()
        apply_mappings(session, [_choice(groups[0], target)], actor_id="admin")
        session.commit()
        count = len(session.exec(select(ReconciliationCase)).all())
        import_works(session, works[:2])
        assert len(session.exec(select(ReconciliationCase)).all()) == count
        import_works(session, works[2:])
        assert len(session.exec(select(ReconciliationCase)).all()) == count + 1
        newest = next(
            case
            for case in session.exec(
                select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.PRODUCTION)
            )
            if case.incoming.get("organization_id") == str(target.id)
        )
        assert newest.incoming["organization_id"] == str(target.id)
        assert not organization_groups(session)
        source = session.exec(select(Source).where(Source.name == "theatertexte.de")).one()
        assert organization_key("Historische Bühne", "Oldtown") in organization_mappings(session, source.id)


def _app():
    app = AppTest.from_string("from frontend.management.theatertexte_mapping import render\nrender()")
    app.session_state["_principal"] = Principal(uuid.uuid4(), "Admin", True)
    return app


def test_admin_ui_accepts_safe_groups_in_one_click_and_leaves_uncertain_groups(db):
    with Session(db) as session:
        source = Source(name="theatertexte.de")
        target = Organization(name="Bühne", address_locality="Berlin")
        held_target = Organization(name="Zurückgestellt", address_locality="Hamburg")
        session.add_all([source, target, held_target])
        session.flush()
        first, _ = _legacy(session, source, "Bühne", "Berlin")
        second, _ = _legacy(session, source, "Bühne", "Berlin")
        uncertain, _ = _legacy(session, source, "Unbekannt")
        held, _ = _legacy(session, source, "Zurückgestellt", "Hamburg")
        session.commit()
        ids = first.id, second.id, uncertain.id, held.id
    app = _app().run()
    assert not app.exception
    app.session_state[app.dataframe[0].proto.id.rsplit("-", 1)[1]] = {
        "edited_rows": {1: {"Übernehmen": False}},
        "added_rows": [],
        "deleted_rows": [],
    }
    app.run()
    assert app.button(key="tt_mapping_apply_safe").label == "Sichere Auswahl übernehmen (1 Theater)"
    app.button(key="tt_mapping_apply_safe").click().run()
    assert not app.exception
    assert any("1 Theatergruppen zugeordnet" in item.value for item in app.success)
    assert app.button(key="tt_mapping_apply").disabled
    with Session(db) as session:
        cases = [session.get(ReconciliationCase, identifier) for identifier in ids]
        assert all(case is not None for case in cases)
        assert [case.status for case in cases if case is not None] == ["approved", "approved", "pending", "pending"]


def test_admin_ui_refresh_finds_later_imported_theatres_without_reimport(db):
    with Session(db) as session:
        source = Source(name="theatertexte.de")
        session.add(source)
        session.flush()
        _legacy(session, source, "Bühne", "Berlin")
        session.commit()
    app = _app().run()
    assert not app.exception
    assert app.button(key="tt_mapping_apply").disabled
    with Session(db) as session:
        session.add(Organization(name="Bühne", address_locality="Berlin"))
        session.commit()
    app.button(key="tt_mapping_refresh").click().run()
    assert not app.exception
    assert not app.button(key="tt_mapping_apply_safe").disabled
    assert not app.button(key="tt_mapping_apply").disabled


def test_admin_ui_search_requires_explicit_choice_then_remembers_whole_group(db):
    with Session(db) as session:
        source = Source(name="theatertexte.de")
        target = Organization(name="Moderne Bühne", address_locality="Berlin")
        session.add_all([source, target])
        session.flush()
        _legacy(session, source, "Historische Bühne")
        session.commit()
        target_id = str(target.id)
    app = _app().run()
    assert not app.exception
    key = organization_key("Historische Bühne")
    assert app.button(key="tt_mapping_apply").disabled
    app.text_input(key=f"tt_mapping_search_{key}").set_value("Moderne").run()
    assert not app.exception
    assert app.button(key="tt_mapping_apply").disabled
    app.selectbox[1].set_value(target_id).run()
    app.button(key="tt_mapping_apply").click().run()
    assert not app.exception
    assert any("Kein Reset oder Reimport nötig" in item.value for item in app.info)
    with Session(db) as session:
        assert not organization_groups(session)


def test_admin_ui_maps_and_saves_historical_name_with_dates(db):
    with Session(db) as session:
        source = Source(name="theatertexte.de")
        target = Organization(name="Moderne Bühne", address_locality="Berlin")
        session.add_all([source, target])
        session.flush()
        case, _ = _legacy(session, source, "Historische Bühne")
        session.commit()
        target_id, case_id = str(target.id), case.id
    app = _app().run()
    key = organization_key("Historische Bühne")
    app.text_input(key=f"tt_mapping_search_{key}").set_value("Moderne").run()
    app.selectbox[1].set_value(target_id).run()
    app.checkbox(key=f"name_capture_tt_{key}").check().run()
    app.text_input(key=f"name_start_tt_{key}").set_value("1747")
    app.text_input(key=f"name_end_tt_{key}").set_value("1850")
    app.text_input(key=f"name_evidence_tt_{key}").set_value("Archiv")
    app.button(key="tt_mapping_apply").click().run()
    assert not app.exception and not app.error
    with Session(db) as session:
        name = session.exec(select(OrganizationName)).one()
        assert name.name == "Historische Bühne" and name.kind == "historical"
        assert name.start_date_precision == name.end_date_precision == "year"
        assert name.evidence == "Archiv" and str(name.organization_id) == target_id
        case = session.get(ReconciliationCase, case_id)
        target = session.get(Organization, uuid.UUID(target_id))
        assert case and case.status == "approved"
        assert target and target.name == "Moderne Bühne"


def test_invalid_historical_name_rolls_back_group_mapping(db):
    with Session(db) as session:
        source = Source(name="theatertexte.de")
        target = Organization(name="Modern")
        session.add_all([source, target])
        session.flush()
        case, _ = _legacy(session, source, "Historical")
        session.commit()
        group = organization_groups(session)[0]
        choice = {
            **_choice(group, target),
            "organization_name": {"kind": "historical", "start_date": "1900", "end_date": "1800"},
        }
        with pytest.raises(ValueError):
            apply_mappings(session, [choice], actor_id="admin")
        session.rollback()
        saved = session.get(ReconciliationCase, case.id)
        assert saved and saved.status == "pending"
        assert not session.exec(select(OrganizationName)).all()
        assert not session.exec(select(SourceRecord)).all()


@pytest.mark.parametrize("user", [None, Principal(uuid.uuid4(), "Reader", False)])
def test_mapping_ui_denies_non_admins(db, user):
    app = AppTest.from_string("from frontend.management.theatertexte_mapping import render\nrender()")
    app.session_state["_principal"] = user
    app.run()
    assert not app.exception
    assert any("Nur Administratoren" in item.value for item in app.error)
    assert not app.button
