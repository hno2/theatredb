import datetime as dt
import json
from importlib import import_module
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import ColumnElement, event
from sqlmodel import Session, col, select, update
from streamlit.testing.v1 import AppTest

from backend.entity_management import create_entity
from backend.import_status import scrape_overview, theatre_status
from backend.ingestion.staged_to_db import import_staged_productions
from backend.models import (
    EntitySource,
    EntityType,
    ImportRun,
    Organization,
    OrganizationVenue,
    Performance,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    ReconciliationCase,
    SeasonProduction,
    Source,
    SourceRecord,
    Text,
    TextContribution,
    Venue,
)
from backend.people import names_match
from backend.production_import import (
    OPERATION,
    TITLE_THRESHOLD,
    _find_person,
    ingest_records,
    list_production_cases,
    production_review,
    reject_production_case,
    resolve_production_case,
    resolve_production_case_in_session,
    scrape_scope,
    title_similarity,
)
from backend.reconciliation import approve_case, ensure_credit, preview_case
from backend.scd2 import SCD2History
from backend.texts import CreditPeople, add_title, resolve_staged_text
from frontend.management import reconciliation as review_ui

CAPTURE = dt.datetime(2026, 6, 7, tzinfo=dt.UTC)
REVIEW_APP = Path(__file__).resolve().parents[1] / "frontend" / "management" / "reconciliation.py"


def test_equal_namesake_scores_choose_stable_person_id(db, theatre) -> None:
    people = [Person(name="Same Name"), Person(name="Same Name")]
    productions = [Production(name=f"Play {index}", organization_id=theatre.id) for index in range(len(people))]
    memberships = [
        ProductionMembership(person_id=person.id, production_id=production.id, role_name="actor")
        for person, production in zip(people, productions, strict=True)
    ]
    save(db, *people, *productions, *memberships)

    with Session(db) as session:
        found = _find_person(
            session,
            {"name": "Same Name", "urls": []},
            production=None,
            organization_id=theatre.id,
            source_id=None,
        )

    assert found is not None
    assert found.id == min((person.id for person in people), key=str)


def test_shared_staging_year_survives_upload(db, theatre) -> None:
    record = {"title": "Year only", "url": "https://theatre.example/year-only", "premiere_year": 2026}
    upload(theatre, record)
    production = rows(db, Production)[0]
    assert production.premiere == dt.datetime(2026, 1, 1)
    assert production.premiere_precision == "year"


@pytest.mark.parametrize(
    "titles",
    [
        ("Ein Sommernachtstraum", "Sommer-Nachts Traum"),
        ("Der Sturm", "Sturm!"),
        ("Die Lücke", "Luecke.;!*"),
    ],
)
def test_json_uploads_reuse_greedy_text_titles_with_same_author(db, theatre, titles) -> None:
    for index, title in enumerate(titles):
        upload(
            theatre,
            {
                "title": ("North staging", "South edition")[index],
                "url": f"https://theatre.example/title-{index}",
                "author": "William Shakespeare",
                "text": {"title": title, "authors": ["William Shakespeare"]},
            },
        )
    assert len(rows(db, Text)) == 1
    assert len(rows(db, Production)) == 2
    assert len({row.text_id for row in rows(db, ProductionText)}) == 1


def test_staged_upload_links_multiple_texts_to_one_production(db, theatre) -> None:
    record = {
        "title": "Doppelabend",
        "url": "https://theatre.example/double",
        "texts": [
            {"title": "Erstes Stück", "authors": ["Autor Eins"]},
            {"title": "Zweites Stück", "authors": ["Autor Zwei"]},
        ],
    }
    assert upload(theatre, record)["created"] == ["Doppelabend"]
    production = rows(db, Production)[0]
    linked_ids = {row.text_id for row in rows(db, ProductionText, ProductionText.production_id == production.id)}
    assert {row.title for row in rows(db, Text) if row.id in linked_ids} == {"Erstes Stück", "Zweites Stück"}
    assert upload(theatre, record)["unchanged"] == ["Doppelabend"]


def test_performance_dates_survive_uploads_and_review(db, theatre) -> None:
    production = save(db, Production(name="Play", organization_id=theatre.id, description="Existing"))[0]
    record = {
        "title": "Play",
        "url": "https://theatre.example/play",
        "description": "Different",
        "performance_dates": ["2026-05-01", "2026-05-02T19:30"],
        "performance_venues": {"2026-05-02T19:30": "Großes Haus"},
    }
    assert upload(theatre, record)["review"] == ["Play"]
    case = list_production_cases()[0]
    review = production_review(case["id"])
    resolve_production_case(case["id"], revision=review["revision"], actor_id="test")
    assert rows(db, Production)[0].performance_dates == record["performance_dates"]
    assert rows(db, Production)[0].performance_venues == record["performance_venues"]

    updated = {
        **record,
        "description": "Existing",
        "performance_dates": ["2026-05-02T19:30", "2026-05-03T20:00"],
        "performance_venues": {
            "2026-05-02T19:30": "Großes Haus",
            "2026-05-03T20:00": "Naturkundemuseum",
        },
    }
    assert upload(theatre, updated)["merged"] == ["Play"]
    assert rows(db, Production)[0].performance_dates == [*record["performance_dates"], "2026-05-03T20:00"]
    assert rows(db, Production)[0].performance_venues == updated["performance_venues"]
    assert upload(theatre, updated)["unchanged"] == ["Play"]
    assert rows(db, Production)[0].id == production.id


def test_import_links_only_unique_associated_venues_and_preserves_manual_links(db, theatre) -> None:
    other = save(db, Organization(name="Host"))[0]
    own = save(db, Venue(name="Main Stage", organization_id=theatre.id))[0]
    shared = save(db, Venue(name="Stadthalle", organization_id=other.id))[0]
    save(db, OrganizationVenue(organization_id=theatre.id, venue_id=shared.id))
    record = {
        "title": "Tour",
        "url": "https://theatre.example/tour",
        "performance_dates": ["2026-10-01", "2026-10-02", "2026-10-03"],
        "performance_venues": {
            "2026-10-01": "  MAIN stage ",
            "2026-10-02": "Stadthalle",
            "2026-10-03": "Unknown",
        },
    }
    assert upload(theatre, record)["created"] == ["Tour"]
    assert {row.date: row.venue_id for row in rows(db, Performance)} == {
        "2026-10-01": own.id,
        "2026-10-02": shared.id,
    }
    assert upload(theatre, record)["unchanged"] == ["Tour"]
    with Session(db) as session:
        performance = session.exec(select(Performance).where(Performance.date == "2026-10-01")).one()
        performance.venue_id = shared.id
        session.add(performance)
        session.commit()
    assert upload(theatre, record)["review"] == ["Tour"]
    assert rows(db, Performance, Performance.date == "2026-10-01")[0].venue_id == shared.id
    case = list_production_cases()[0]
    review = production_review(case["id"])
    assert review["venue_matches"][0]["existing_id"] == str(shared.id)
    resolve_production_case(case["id"], revision=review["revision"], actor_id="test")
    assert upload(theatre, record)["unchanged"] == ["Tour"]
    assert not list_production_cases()


def test_ambiguous_and_unassociated_venues_require_review_and_remember_decisions(db, theatre) -> None:
    host = save(db, Organization(name="Host"))[0]
    first = save(db, Venue(name="Hall", organization_id=theatre.id))[0]
    second = save(db, Venue(name="hall", organization_id=host.id, address_locality="Karlsruhe"))[0]
    foreign = save(db, Venue(name="Museum", organization_id=host.id))[0]
    save(db, OrganizationVenue(organization_id=theatre.id, venue_id=second.id))
    record = {
        "title": "Tour",
        "url": "https://theatre.example/tour",
        "performance_dates": ["2026-10-01", "2026-10-02"],
        "performance_venues": {"2026-10-01": "Hall", "2026-10-02": "Museum"},
    }
    assert upload(theatre, record)["review"] == ["Tour"]
    case = list_production_cases()[0]
    review = production_review(case["id"])
    assert {row["date"]: len(row["candidates"]) for row in review["venue_matches"]} == {
        "2026-10-01": 2,
        "2026-10-02": 1,
    }
    with pytest.raises(ValueError, match="not in the preview"):
        resolve_production_case(
            case["id"], revision=review["revision"], actor_id="test", venue_choices={"2026-10-02": str(first.id)}
        )
    resolve_production_case(
        case["id"],
        revision=review["revision"],
        actor_id="test",
        venue_choices={"2026-10-01": str(second.id)},
    )
    assert {row.date: row.venue_id for row in rows(db, Performance)} == {"2026-10-01": second.id}
    assert upload(theatre, record, captured_at=CAPTURE + dt.timedelta(days=1))["unchanged"] == ["Tour"]
    assert not list_production_cases()
    assert foreign.id != second.id


def test_venue_review_rejects_stale_preview_and_cancelled_dates(db, theatre) -> None:
    host = save(db, Organization(name="Host"))[0]
    venue = save(db, Venue(name="Hall", organization_id=host.id))[0]
    record = {
        "title": "Tour",
        "url": "https://theatre.example/tour",
        "performance_dates": ["2026-10-01"],
        "performance_venues": {"2026-10-01": "Hall"},
        "schedule": {
            "covered_months": ["2026-10"],
            "events": [{"identifier": "event", "start_date": "2026-10-01"}],
        },
    }
    assert upload(theatre, record)["review"] == ["Tour"]
    case = list_production_cases()[0]
    review = production_review(case["id"])
    with Session(db) as session:
        row = session.get(Venue, venue.id)
        assert row is not None
        row.address_locality = "Munich"
        session.add(row)
        session.commit()
    with pytest.raises(ValueError, match="Data changed"):
        resolve_production_case(case["id"], revision=review["revision"], actor_id="test")
    cancelled = {
        **record,
        "performance_dates": [],
        "performance_venues": {},
        "schedule": {
            "covered_months": ["2026-10"],
            "events": [{"identifier": "event", "start_date": "2026-10-01", "event_status": "EventCancelled"}],
        },
    }
    assert upload(theatre, cancelled, captured_at=CAPTURE + dt.timedelta(days=1))["merged"] == ["Tour"]
    assert not list_production_cases()
    assert not rows(db, Performance)


@pytest.mark.parametrize("remove", [False, True])
def test_changed_schedule_venue_requires_review_before_replacing_link(db, theatre, remove) -> None:
    first, second = save(
        db, Venue(name="First", organization_id=theatre.id), Venue(name="Second", organization_id=theatre.id)
    )
    record = {
        "title": "Tour",
        "url": "https://theatre.example/tour",
        "performance_dates": ["2026-10-01"],
        "performance_venues": {"2026-10-01": "First"},
        "schedule": {
            "covered_months": ["2026-10"],
            "events": [{"identifier": "event", "start_date": "2026-10-01"}],
        },
    }
    assert upload(theatre, record)["created"] == ["Tour"]
    assert rows(db, Performance)[0].venue_id == first.id
    updated = {**record, "performance_venues": {"2026-10-01": "Second"}}
    assert upload(theatre, updated, captured_at=CAPTURE + dt.timedelta(days=1))["review"] == ["Tour"]
    assert rows(db, Performance)[0].venue_id == first.id
    case = list_production_cases()[0]
    review = production_review(case["id"])
    resolve_production_case(
        case["id"],
        revision=review["revision"],
        actor_id="test",
        venue_choices={"2026-10-01": "remove" if remove else str(second.id)},
    )
    performances = rows(db, Performance)
    assert [row.venue_id for row in performances] == ([] if remove else [second.id])
    assert upload(theatre, updated, captured_at=CAPTURE + dt.timedelta(days=2))["unchanged"] == ["Tour"]
    assert [row.venue_id for row in rows(db, Performance)] == ([] if remove else [second.id])


def test_venue_review_follows_production_conflict_and_can_remove_a_link(db, theatre) -> None:
    host = save(db, Organization(name="Host"))[0]
    existing = save(db, Venue(name="Old", organization_id=theatre.id))[0]
    save(db, Venue(name="New", organization_id=host.id))
    production = save(db, Production(name="Tour", organization_id=theatre.id, description="Existing"))[0]
    create_entity(
        Performance,
        payload={"production_id": production.id, "date": "2026-10-01", "venue_id": existing.id},
        actor_id="test",
    )
    record = {
        "title": "Tour",
        "url": "https://theatre.example/tour",
        "description": "Different",
        "performance_dates": ["2026-10-01"],
        "performance_venues": {"2026-10-01": "New"},
    }
    assert upload(theatre, record)["review"] == ["Tour"]
    case = list_production_cases()[0]
    review = production_review(case["id"])
    resolve_production_case(case["id"], revision=review["revision"], actor_id="test")
    case = list_production_cases()[0]
    review = production_review(case["id"])
    assert review["venue_matches"][0]["existing_id"] == str(existing.id)
    resolve_production_case(
        case["id"], revision=review["revision"], actor_id="test", venue_choices={"2026-10-01": "remove"}
    )
    assert not rows(db, Performance)
    assert rows(db, Production)[0].performance_dates == ["2026-10-01"]
    assert not list_production_cases()


def test_venue_review_ui_can_choose_an_unassociated_venue(db, theatre) -> None:
    host = save(db, Organization(name="Host"))[0]
    venue = save(db, Venue(name="Hall", organization_id=host.id, address_locality="Karlsruhe"))[0]
    record = {
        "title": "Tour",
        "url": "https://theatre.example/tour",
        "performance_dates": ["2026-10-01"],
        "performance_venues": {"2026-10-01": "Hall"},
    }
    upload(theatre, record)
    app = AppTest.from_file(str(REVIEW_APP)).run()
    assert not app.exception
    selector = next(select for select in app.selectbox if select.label == "2026-10-01 · Hall")
    label = f"Hall · Host · Karlsruhe [{str(venue.id)[:8]}]"
    assert label in selector.options
    selector.select(label).run()
    next(button for button in app.button if button.label == "Spielstätten speichern").click().run()
    assert not app.exception
    assert rows(db, Performance)[0].venue_id == venue.id
    assert not list_production_cases()


def test_venue_matching_does_not_override_another_sources_schedule_label(db, theatre) -> None:
    first, _ = save(
        db, Venue(name="First", organization_id=theatre.id), Venue(name="Second", organization_id=theatre.id)
    )
    record = {
        "title": "Tour",
        "url": "https://first.example/tour",
        "performance_dates": ["2026-10-01"],
        "performance_venues": {"2026-10-01": "First"},
        "schedule": {
            "covered_months": ["2026-10"],
            "events": [{"identifier": "event", "start_date": "2026-10-01"}],
        },
    }
    upload(theatre, record, source="first")
    other = {**record, "url": "https://second.example/tour", "performance_venues": {"2026-10-01": "Second"}}
    upload(theatre, other, source="second")
    assert rows(db, Production)[0].performance_venues == {"2026-10-01": "First"}
    assert rows(db, Performance)[0].venue_id == first.id
    assert not list_production_cases()


def test_source_schedule_replaces_covered_dates_venues_and_season_entries(db, theatre) -> None:
    record = {
        "title": "Schedule play",
        "url": "https://theatre.example/schedule-play",
        "performance_dates": ["2026-10-03T19:30"],
        "performance_venues": {"2026-10-03T19:30": "Großes Haus"},
        "schedule": {
            "covered_months": ["2026-10"],
            "events": [{"identifier": "event-1", "start_date": "2026-10-03T19:30"}],
        },
        "season_entries": [{"season_start_year": 2026, "kind": "premiere", "date": "2026-10-03"}],
    }
    assert upload(theatre, record)["created"] == ["Schedule play"]
    production = rows(db, Production)[0]
    production_id = production.id
    venue = save(db, Venue(name="Großes Haus", organization_id=theatre.id))[0]
    create_entity(
        Performance,
        payload={"production_id": production_id, "date": "2026-10-03T19:30", "venue_id": venue.id},
        actor_id="test",
    )
    assert rows(db, SeasonProduction)[0].date == dt.date(2026, 10, 3)

    updated = {
        **record,
        "performance_dates": ["2026-10-03T20:00"],
        "performance_venues": {"2026-10-03T20:00": "Naturkundemuseum"},
        "schedule": {
            "covered_months": ["2026-10"],
            "events": [
                {
                    "identifier": "event-1",
                    "start_date": "2026-10-03T20:00",
                    "event_status": "EventRescheduled",
                    "previous_start_date": "2026-10-03T19:30",
                    "description": "Vorstellungsänderung",
                }
            ],
        },
        "season_entries": [{"season_start_year": 2026, "kind": "premiere", "date": "2026-10-04"}],
    }
    assert upload(theatre, updated)["merged"] == ["Schedule play"]
    production = rows(db, Production)[0]
    assert production.id == production_id
    assert production.performance_dates == ["2026-10-03T20:00"]
    assert production.performance_venues == {"2026-10-03T20:00": "Naturkundemuseum"}
    assert rows(db, Performance) == []
    assert rows(db, SeasonProduction)[0].date == dt.date(2026, 10, 4)

    cancelled = {
        **updated,
        "performance_dates": [],
        "performance_venues": {},
        "schedule": {
            "covered_months": ["2026-10"],
            "events": [
                {
                    "identifier": "event-1",
                    "start_date": "2026-10-03T20:00",
                    "event_status": "EventCancelled",
                    "description": "Vorstellungsausfall",
                }
            ],
        },
    }
    assert upload(theatre, cancelled)["merged"] == ["Schedule play"]
    production = rows(db, Production)[0]
    assert production.performance_dates == []
    assert production.performance_venues == {}


def test_orif_performances_are_persisted_idempotently(db, theatre) -> None:
    document = {
        "@context": "https://schema.org",
        "version": "v2",
        "productions": [
            {
                "name": "Play",
                "events": [
                    {
                        "startDate": "2026-07-01T18:00:00Z",
                        "url": "https://theatre.example/play",
                        "location": [{"@type": "Place", "name": "Museum"}],
                    },
                    {"startDate": "2026-07-02T19:30:00+02:00", "eventType": ["Premiere"]},
                ],
            }
        ],
    }

    def ingest():
        return ingest_records(document, organization_id=theatre.id, source_name="theatre.example", actor_id="test")

    assert ingest()["created"] == ["Play"]
    production = rows(db, Production)[0]
    assert production.performance_dates == ["2026-07-01T20:00", "2026-07-02T19:30"]
    assert production.performance_venues == {"2026-07-01T20:00": "Museum"}
    assert production.premiere == dt.datetime(2026, 7, 2, 19, 30)
    assert ingest()["unchanged"] == ["Play"]


def test_database_rejects_invalid_performance_dates(db) -> None:
    with Session(db) as session:
        session.add(Production(name="Play", performance_dates=["2026"]))
        with pytest.raises(ValueError, match="Performance dates"):
            session.commit()


def save[*Entities](db, *entities: *Entities) -> tuple[*Entities]:
    with Session(db) as session:
        for entity in entities:
            session.add(entity)
            session.flush()
        session.commit()
        for entity in entities:
            session.refresh(entity)
    return entities


def rows(db, model, *where: ColumnElement[bool] | bool) -> list:
    with Session(db) as session:
        return list(session.exec(select(model).where(*where)).all())


@pytest.fixture
def theatre(db) -> Organization:
    return save(db, Organization(name="Staatstheater", address_locality="Karlsruhe"))[0]


def upload(theatre, *records: dict, source="theatre.example", captured_at=CAPTURE):
    return ingest_records(
        list(records), organization_id=theatre.id, source_name=source, actor_id="test", captured_at=captured_at
    )


@pytest.mark.parametrize(
    ("tags", "genre", "expected"),
    [
        (["Schauspiel"], None, "actor"),
        (["Performance"], None, "actor"),
        (["Junges Staatstheater"], None, "actor"),
        (["Jugend"], None, "actor"),
        (["Oper"], None, "singer"),
        (["Konzert"], None, "singer"),
        (["Musical"], None, "singer"),
        (["Schauspiel", "Oper"], None, "singer"),
        (["Junges Staatstheater"], "musical", "singer"),
        ([], None, "singer"),
    ],
)
def test_chorus_type_depends_on_production_category(db, theatre, tags, genre, expected) -> None:
    record = {
        "title": "Play",
        "url": "https://theatre.example/chorus",
        "tags": tags,
        "memberships": [{"name": "Performer", "type": "singer", "role_name": "Chor"}],
    }
    if genre:
        record["text"] = {"title": "Work", "genre": genre}
    upload(theatre, record)
    person = rows(db, Person)[0]
    membership = rows(db, ProductionMembership)[0]
    assert person.type == [expected]
    assert membership.role_name == expected
    assert membership.character_name == ("Chor" if expected == "actor" else None)


def test_chorus_reclassification_preserves_other_and_existing_person_types(db, theatre) -> None:
    save(db, Person(name="Performer", type=["director", "singer"]))
    upload(
        theatre,
        {
            "title": "Play",
            "url": "https://theatre.example/chorus",
            "tags": ["Schauspiel"],
            "memberships": [{"name": "Performer", "type": ["musician", "director"], "role_name": "Chor"}],
        },
    )
    assert set(rows(db, Person)[0].type) == {"actor", "director", "singer"}
    assert rows(db, ProductionMembership)[0].role_name == "actor"


def test_chorus_director_is_not_reclassified(db, theatre) -> None:
    upload(
        theatre,
        {
            "title": "Play",
            "url": "https://theatre.example/choir-director",
            "tags": ["Schauspiel"],
            "memberships": [{"name": "Director", "role_name": "Chorleitung"}],
        },
    )
    assert rows(db, Person)[0].type == ["choir_director"]


HAMLET = {
    "title": "Hamlet",
    "url": "https://theatre.example/p/hamlet",
    "description": "Official text",
    "premiere": "2026-02-14",
    "tags": ["drama"],
    "author": "William Shakespeare",
    "memberships": [
        {"name": "Director One", "type": "director", "role_name": "Regie"},
        {"name": "Actor One", "type": "actor", "role_name": "Hamlet"},
    ],
}


def existing_hamlet(db, theatre) -> Production:
    other = save(db, Source(name="theapolis"))[0]
    director, author = save(db, Person(name="Director One"), Person(name="William Shakespeare"))
    text = save(db, Text(title="Hamlet"))[0]
    save(db, TextContribution(text_id=text.id, person_id=author.id, role="author"))
    production = save(db, Production(name="Hamlet", organization_id=theatre.id, tags=["classic"]))[0]
    save(
        db,
        ProductionText(production_id=production.id, text_id=text.id),
        ProductionMembership(production_id=production.id, person_id=director.id, role_name="director"),
        EntitySource(source_id=other.id, entity_type="production", entity_id=production.id, external_url="https://x"),
    )
    return production


def test_title_similarity_threshold() -> None:
    assert title_similarity("Hamlet", "hamlet!") == 1
    assert title_similarity("Die Räuber", "Die Räuberin") >= TITLE_THRESHOLD
    assert title_similarity("Hamlet", "Hamlet: Prinz von Dänemark") >= TITLE_THRESHOLD
    assert title_similarity("Hamlet", "Macbeth") < TITLE_THRESHOLD
    assert title_similarity("Die", "Die Räuber") < TITLE_THRESHOLD


@pytest.mark.parametrize(
    ("left", "right", "distinct"),
    [
        ("1. Sinfoniekonzert", "2. Sinfoniekonzert", True),
        ("01. Sinfoniekonzert", "2.Sinfoniekonzert", True),
        ("1. Sinfoniekonzert", "01. Sinfoniekonzert: Beethoven", False),
        ("1. Sinfoniekonzert", "Sinfoniekonzert", False),
        ("Jazz & Literatur 1", "Jazz & Literatur 2", True),
        ("Jazz & Literatur 01", "Jazz & Literatur 1", False),
        ("Jazz & Literatur", "Jazz & Literatur 1", False),
        ("Jazz & Literatur 1", "Jazz & Literatur 1: Beethoven", False),
    ],
)
def test_numbered_titles_distinguish_ordinals(left, right, distinct) -> None:
    assert (title_similarity(left, right) < TITLE_THRESHOLD) is distinct


@pytest.mark.parametrize(
    ("first_title", "second_title"),
    [("1. Sinfoniekonzert", "2. Sinfoniekonzert"), ("Jazz & Literatur 1", "Jazz & Literatur 2")],
)
def test_numbered_concerts_import_separately_and_reuse_same_source(db, theatre, first_title, second_title) -> None:
    first = {"title": first_title, "url": "https://theatre.example/concert-1"}
    second = {"title": second_title, "url": "https://theatre.example/concert-2"}
    assert upload(theatre, first, second)["created"] == [first["title"], second["title"]]
    assert upload(theatre, first, second)["unchanged"] == [first["title"], second["title"]]
    assert {row.name for row in rows(db, Production)} == {first["title"], second["title"]}
    assert not list_production_cases()


def test_same_numbered_concert_with_title_variant_still_needs_review(db, theatre) -> None:
    save(db, Production(name="1. Sinfoniekonzert", organization_id=theatre.id))
    result = upload(theatre, {"title": "1. Sinfoniekonzert: Beethoven", "url": "https://theatre.example/concert"})
    assert result["review"] == ["1. Sinfoniekonzert: Beethoven"]


def test_existing_numbered_concert_case_stays_for_manual_review(db, theatre, monkeypatch) -> None:
    save(db, Production(name="1. Sinfoniekonzert", organization_id=theatre.id))
    record = {"title": "2. Sinfoniekonzert", "url": "https://theatre.example/concert"}
    with monkeypatch.context() as patch:
        patch.setattr("backend.production_import.title_similarity", lambda *_: 0.9)
        assert upload(theatre, record)["review"] == [record["title"]]
    case = list_production_cases()[0]
    assert upload(theatre, record)["created"] == [record["title"]]
    assert list_production_cases()[0]["id"] == case["id"]


def test_same_title_without_conflict_is_merged_with_people_text_and_second_source(db, theatre) -> None:
    production = existing_hamlet(db, theatre)
    save(db, Person(name="Actor One"))
    assert upload(theatre, HAMLET)["merged"] == ["Hamlet"]
    merged = rows(db, Production)
    assert len(merged) == 1
    assert merged[0].description == "Official text"
    assert merged[0].premiere.date() == dt.date(2026, 2, 14)
    assert merged[0].tags == ["classic", "drama"]
    assert len(rows(db, EntitySource, EntitySource.entity_id == production.id)) == 2
    assert len(rows(db, Person)) == 3  # director, author and actor were all reused
    assert len(rows(db, Text)) == 1
    roles = {(m.role_name, m.character_name) for m in rows(db, ProductionMembership)}
    assert roles == {("director", None), ("actor", "Hamlet"), ("author", None)}
    assert not rows(db, ReconciliationCase)
    assert upload(theatre, HAMLET)["unchanged"] == ["Hamlet"]
    assert len(rows(db, ProductionMembership)) == 3


@pytest.mark.parametrize("existing", [False, True])
def test_application_audits_final_graph_once_and_skips_unchanged_reimport(db, theatre, existing) -> None:
    if existing:
        save(db, Production(name="Hamlet", organization_id=theatre.id))
    record = {
        **HAMLET,
        "memberships": [
            {"name": "One Person", "type": "director"},
            {"name": "One Person", "type": "actor"},
        ],
    }
    upload(theatre, record)
    production = rows(db, Production)[0]
    assert len(rows(db, ProductionText, ProductionText.production_id == production.id)) == 1
    history = rows(db, SCD2History, SCD2History.entity_id == str(production.id))
    assert len(history) == 1
    assert history[0].operation == ("update" if existing else "insert")
    assert history[0].snapshot == production.model_dump(mode="json")
    assert history[0].actor_id == "test"
    person = next(row for row in rows(db, Person) if row.name == "One Person")
    person_history = rows(db, SCD2History, SCD2History.entity_id == str(person.id))
    assert len(person_history) == 1
    assert person_history[0].operation == "insert"
    assert person_history[0].snapshot == person.model_dump(mode="json")
    total = len(rows(db, SCD2History))
    assert upload(theatre, record)["unchanged"] == ["Hamlet"]
    assert len(rows(db, SCD2History)) == total


@pytest.mark.parametrize("captured_at", [None, CAPTURE - dt.timedelta(days=1)])
def test_stale_upload_fills_gaps_without_regressing_source_evidence(db, theatre, captured_at) -> None:
    upload(theatre, {**HAMLET, "description": None})
    with Session(db) as session:
        record = session.exec(select(SourceRecord).where(SourceRecord.entity_type == EntityType.PRODUCTION)).one()
        record.external_id = "retained-id"
        record.payload = {**record.payload, "merged_sources": [{"external_id": "archived"}]}
        session.add(record)
        session.commit()
    assert upload(theatre, HAMLET, captured_at=captured_at)["merged"] == ["Hamlet"]
    production = rows(db, Production)[0]
    assert production.description == HAMLET["description"]
    record = rows(db, SourceRecord, SourceRecord.entity_type == EntityType.PRODUCTION)[0]
    link = rows(db, EntitySource, EntitySource.entity_type == EntityType.PRODUCTION)[0]
    assert record.captured_at == CAPTURE
    assert link.sourced_at == CAPTURE
    assert record.payload["incoming"]["description"] is None
    assert record.payload["merged_sources"] == [{"external_id": "archived"}]
    upload(theatre, HAMLET, captured_at=CAPTURE + dt.timedelta(days=1))
    record = rows(db, SourceRecord, SourceRecord.entity_type == EntityType.PRODUCTION)[0]
    assert record.payload["incoming"]["description"] == HAMLET["description"]
    assert record.payload["merged_sources"] == [{"external_id": "archived"}]
    assert record.external_id == "retained-id"


def test_session_bound_upload_review_rolls_back_entities_evidence_and_decision(db, theatre) -> None:
    production = save(db, Production(name="Hamlet", organization_id=theatre.id, description="Curated"))[0]
    upload(theatre, HAMLET)
    case = rows(db, ReconciliationCase)[0]
    review = production_review(case.id)
    with Session(db) as session:
        result = resolve_production_case_in_session(
            session, case.id, revision=review["revision"], actor_id="test", choices={"description": "incoming"}
        )
        assert result == production.id
        pending = session.get(ReconciliationCase, case.id)
        assert pending is not None and pending.status == "approved"
        assert session.exec(select(SCD2History)).all()
        session.rollback()
    assert rows(db, Production)[0].description == "Curated"
    assert rows(db, ReconciliationCase)[0].status == "pending"
    assert not rows(db, Person)
    assert not rows(db, Text)
    assert not rows(db, EntitySource)
    assert not rows(db, SourceRecord)
    assert not rows(db, SCD2History)


def test_legacy_null_lists_do_not_block_merge(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id), Person(name="Director One"))
    with Session(db) as session:  # rows created before the list columns had defaults
        session.exec(update(Production).values({"tags": None, "critics": None}))
        session.exec(update(Person).values({"type": None, "urls": None}))
        session.commit()
    assert rows(db, Production)[0].tags is None
    record = {key: value for key, value in HAMLET.items() if key != "tags"}
    assert upload(theatre, record)["merged"] == ["Hamlet"]
    production = rows(db, Production)[0]
    assert production.description == "Official text"
    assert not production.tags
    assert rows(db, Person, Person.name == "Director One")[0].type == ["director"]


def test_unknown_title_is_created_and_reupload_is_idempotent(db, theatre) -> None:
    other = save(db, Organization(name="Other theatre"))[0]
    save(db, Production(name="Hamlet", organization_id=other.id))
    assert upload(theatre, HAMLET, {**HAMLET, "url": "https://theatre.example/p/2", "title": "Woyzeck"}) == {
        "merged": [],
        "unchanged": [],
        "created": ["Hamlet", "Woyzeck"],
        "review": [],
    }
    assert len(rows(db, Production, Production.organization_id == theatre.id)) == 2
    assert len(rows(db, Person)) == 3
    assert sorted(text.title for text in rows(db, Text)) == ["Hamlet", "Woyzeck"]
    assert len(rows(db, TextContribution)) == 2
    assert upload(theatre, HAMLET)["unchanged"] == ["Hamlet"]
    assert len(rows(db, Production)) == 3


def test_staged_text_metadata_imports_text_credits_and_keeps_production_adapters(db, theatre) -> None:
    record = {
        **HAMLET,
        "text": {
            "title": "Hamlet (German translation)",
            "original_title": "Hamlet",
            "original_language": "en",
            "language": "de",
            "authors": ["William Shakespeare"],
            "translators": ["Anna Translator"],
        },
        "memberships": [
            *HAMLET["memberships"],
            {"name": "Anna Translator", "type": "translator", "role_name": "translator"},
            {"name": "Adam Adapter", "type": "adapter", "role_name": "adapter"},
        ],
    }

    assert upload(theatre, record)["created"] == ["Hamlet"]
    text = rows(db, Text, Text.title == "Hamlet (German translation)")[0]
    assert text.title == "Hamlet (German translation)"
    assert text.languages == ["de"]
    people = {row.id: row.name for row in rows(db, Person)}
    contributions = {(people[row.person_id], row.role) for row in rows(db, TextContribution)}
    assert contributions == {("William Shakespeare", "author"), ("Anna Translator", "translator")}
    assert ("translator", None) in {(row.role_name, row.character_name) for row in rows(db, ProductionMembership)}
    assert ("adapter", None) in {(row.role_name, row.character_name) for row in rows(db, ProductionMembership)}
    assert upload(theatre, record)["unchanged"] == ["Hamlet"]
    assert len(rows(db, Text)) == 2


def test_ambiguous_staged_text_waits_for_link_review_with_production_context(db, theatre) -> None:
    author = save(db, Person(name="William Shakespeare"))[0]
    with Session(db) as session:
        for _ in range(2):
            text = Text(title="Hamlet")
            session.add(text)
            session.flush()
            add_title(session, text, "Hamlet")
            session.add(TextContribution(text_id=text.id, person_id=author.id, role="author"))
        session.commit()

    assert upload(theatre, HAMLET)["created"] == ["Hamlet"]
    production = rows(db, Production)[0]
    assert not rows(db, ProductionText, ProductionText.production_id == production.id)
    case = next(row for row in rows(db, ReconciliationCase) if row.operation == "link_text")
    assert case.context["production_id"] == str(production.id)
    assert case.incoming["title"] == "Hamlet"
    assert upload(theatre, {**HAMLET, "premiere": "2027-02-14"})["created"] == ["Hamlet"]
    case = next(row for row in rows(db, ReconciliationCase) if row.operation == "link_text")
    assert set(case.context["production_ids"]) == {str(row.id) for row in rows(db, Production)}


@pytest.mark.parametrize("explicit_title", [False, True])
def test_author_only_upload_keeps_specific_translation_with_different_production_title(
    db, theatre, explicit_title
) -> None:
    with Session(db) as session:
        translated = resolve_staged_text(
            session,
            {
                "title": "German play title",
                "original_title": "Original play title",
                "original_language": "en",
                "language": "de",
                "authors": ["Original Author"],
                "translators": ["Known Translator"],
            },
        )
        assert isinstance(translated, Text)
        translated_id = translated.id
        production = Production(name="Theatre display title", organization_id=theatre.id)
        session.add_all([production, ProductionText(production_id=production.id, text_id=translated_id)])
        session.commit()
        production_id = production.id
    metadata: dict = {
        "title": "Theatre display title",
        "url": "https://theatre.example/specific",
        "author": "Original Author",
    }
    if explicit_title:
        metadata["text"] = {"title": "German play title", "authors": ["Original Author"]}

    assert upload(theatre, metadata)["merged"] == ["Theatre display title"]
    assert upload(theatre, metadata)["unchanged"] == ["Theatre display title"]
    assert [row.text_id for row in rows(db, ProductionText, ProductionText.production_id == production_id)] == [
        translated_id
    ]
    assert len(rows(db, Text)) == 2
    assert not rows(db, ReconciliationCase)


def test_translator_refinement_without_text_metadata_uses_current_text_title(db, theatre) -> None:
    with Session(db) as session:
        text = resolve_staged_text(session, {"title": "Play text title", "authors": ["Original Author"]})
        assert isinstance(text, Text)
        production = Production(name="Theatre display title", organization_id=theatre.id)
        session.add_all([production, ProductionText(production_id=production.id, text_id=text.id)])
        session.commit()
        production_id = production.id
    metadata = {
        "title": "Theatre display title",
        "url": "https://theatre.example/refine",
        "author": "Original Author",
        "memberships": [{"name": "New Translator", "role_name": "translator", "type": "translator"}],
    }

    assert upload(theatre, metadata)["merged"] == ["Theatre display title"]
    translated_id = rows(db, ProductionText, ProductionText.production_id == production_id)[0].text_id
    assert rows(db, Text, Text.id == translated_id)[0].title == "Play text title"
    assert len(rows(db, Text)) == 2
    assert upload(theatre, metadata)["unchanged"] == ["Theatre display title"]
    assert [row.text_id for row in rows(db, ProductionText, ProductionText.production_id == production_id)] == [
        translated_id
    ]
    assert not rows(db, ReconciliationCase)


@pytest.mark.parametrize("title", ["Hamlet", "Hamlet: Prinz von Dänemark"])
@pytest.mark.parametrize("precision", ["year", "day"])
def test_different_premiere_year_is_created_without_review(db, theatre, title, precision) -> None:
    original = save(
        db,
        Production(
            name=title,
            organization_id=theatre.id,
            premiere=dt.datetime(2025, 1, 1),
            premiere_precision=precision,
        ),
    )[0]
    record = {**HAMLET, "premiere": "2026", "premiere_precision": "year"}
    assert upload(theatre, record)["created"] == ["Hamlet"]
    assert len(rows(db, Production)) == 2
    assert rows(db, Production, Production.id == original.id)[0].premiere.year == 2025
    assert not rows(db, ReconciliationCase)
    assert upload(theatre, record)["unchanged"] == ["Hamlet"]
    assert len(rows(db, Production)) == 2


def test_reused_source_page_keeps_different_year_productions_separate(db, theatre) -> None:
    for year, outcome in [(2025, "created"), (2026, "created"), (2025, "unchanged")]:
        record = {**HAMLET, "premiere": f"{year}-02-14"}
        assert upload(theatre, record)[outcome] == ["Hamlet"]
    assert {row.premiere.year for row in rows(db, Production)} == {2025, 2026}
    assert len(rows(db, ProductionMembership)) == 6
    assert not rows(db, ReconciliationCase)


@pytest.mark.parametrize(
    ("existing_date", "incoming_date"),
    [(dt.datetime(2026, 1, 1), "2026-02-14"), (None, "2026-02-14"), (dt.datetime(2025, 1, 1), None)],
)
def test_same_or_unknown_year_still_checks_conflicts(db, theatre, existing_date, incoming_date) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, premiere=existing_date, description="Old"))
    assert upload(theatre, {**HAMLET, "premiere": incoming_date})["review"] == ["Hamlet"]
    assert len(rows(db, Production)) == 1
    assert len(list_production_cases()) == 1


def test_same_title_matches_current_year_instead_of_older_production(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, premiere=dt.datetime(2025, 2, 14)))
    current = save(db, Production(name="Hamlet", organization_id=theatre.id, premiere=dt.datetime(2026, 2, 14)))[0]
    assert upload(theatre, HAMLET)["merged"] == ["Hamlet"]
    assert rows(db, Production, Production.id == current.id)[0].description == HAMLET["description"]
    assert len(rows(db, Production)) == 2
    assert not rows(db, ReconciliationCase)


def test_conflict_is_reviewed_side_by_side_and_resolved_in_backend(db, theatre) -> None:
    production = existing_hamlet(db, theatre)
    with Session(db) as session:
        row = session.get(Production, production.id)
        assert row is not None
        row.description = "Old text"
        session.add(row)
        session.commit()
    assert upload(theatre, HAMLET)["review"] == ["Hamlet"]
    assert rows(db, Production)[0].description == "Old text"
    case = list_production_cases()[0]
    assert case["theatre"] == "Staatstheater"
    review = production_review(case["id"])
    assert review["target"]["id"] == str(production.id)
    assert review["target"]["label"] == "Hamlet · Staatstheater"
    assert review["incoming_label"] == "Hamlet · Premiere 14.02.2026 · Staatstheater"
    assert review["conflicts"] == ["description"]
    status = {row["field"]: row["status"] for row in review["fields"]}
    assert status["premiere"] == "new"
    assert status["tags"] == "extended"
    assert status["description"] == "conflict"
    people = {row["name"]: row["status"] for row in review["people"]}
    assert people == {"Director One": "same", "Actor One": "new_person", "William Shakespeare": "new_known"}
    with pytest.raises(ValueError, match="Data changed"):
        resolve_production_case(case["id"], revision="stale", actor_id="test")
    resolve_production_case(
        case["id"], revision=review["revision"], actor_id="test", choices={"description": "incoming"}
    )
    merged = rows(db, Production)
    assert len(merged) == 1
    assert merged[0].description == "Official text"
    assert len(rows(db, Person)) == 3
    assert len(rows(db, EntitySource, EntitySource.entity_id == production.id)) == 2
    assert not list_production_cases()


def test_conflict_keeps_existing_value_by_default(db, theatre) -> None:
    existing_hamlet(db, theatre)
    upload(theatre, {**HAMLET, "memberships": [{"name": "Someone Else", "role_name": "Regie"}]})
    case = list_production_cases()[0]
    review = production_review(case["id"])
    assert review["conflicts"] == ["director"]
    resolve_production_case(case["id"], revision=review["revision"], actor_id="test")
    directors = rows(db, ProductionMembership, ProductionMembership.role_name == "director")
    assert len(directors) == 1
    assert rows(db, Person, Person.id == directors[0].person_id)[0].name == "Director One"


def test_similar_title_can_be_created_or_merged_into_other_production_of_same_theatre(db, theatre) -> None:
    hamlet = save(db, Production(name="Hamlet!", organization_id=theatre.id))[0]
    other = save(db, Production(name="Ham", organization_id=theatre.id))[0]
    foreign = save(db, Production(name="Hamlet", organization_id=save(db, Organization(name="X"))[0].id))[0]
    upload(theatre, {**HAMLET, "title": "Hamlet (Neu)"})
    case = list_production_cases()[0]
    assert case["reason"].startswith("Ähnlicher Titel")
    review = production_review(case["id"])
    assert review["target"]["id"] == str(hamlet.id)
    assert {row["id"] for row in review["candidates"]} == {str(hamlet.id), str(other.id)}
    with pytest.raises(ValueError, match="same theatre"):
        production_review(case["id"], target_id=foreign.id)
    other_review = production_review(case["id"], target_id=other.id)
    assert other_review["target"]["label"] == "Ham · Staatstheater"
    new = production_review(case["id"], create=True)
    assert new["target"] is None
    created = resolve_production_case(case["id"], revision=new["revision"], actor_id="test", create=True)
    assert rows(db, Production, Production.id == created)[0].organization_id == theatre.id
    assert len(rows(db, Production, Production.organization_id == theatre.id)) == 3


def test_rejected_case_is_not_requeued(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Other"))
    upload(theatre, HAMLET)
    reject_production_case(list_production_cases()[0]["id"], actor_id="test")
    assert upload(theatre, HAMLET)["unchanged"] == ["Hamlet"]
    assert not list_production_cases()


def test_theatre_is_required(db) -> None:
    with pytest.raises(ValueError, match="Theatre not found"):
        ingest_records([HAMLET], organization_id=Source().id, source_name="s", actor_id="t")
    assert not rows(db, Source)


@pytest.mark.parametrize("person_type", [None, "actor", ["actor"], "theatre_educator"])
def test_vermittlung_imports_as_educator_even_from_legacy_actor_snapshot(db, theatre, person_type) -> None:
    member = {"name": "Example Educator", "role_name": "Vermittlung"}
    if person_type is not None:
        member["type"] = person_type
    upload(
        theatre,
        {
            "title": "Education",
            "url": "https://theatre.example/p/education",
            "memberships": [member],
        },
    )
    person = rows(db, Person, Person.name == "Example Educator")[0]
    assert person.type == ["theatre_educator"]
    membership = rows(db, ProductionMembership, ProductionMembership.person_id == person.id)[0]
    assert membership.role_name == "theatre_educator"
    assert membership.character_name is None


@pytest.mark.parametrize(
    ("role", "expected_role", "expected_type"),
    [
        ("Gesang (weibliche Solopartien)", "singer", "singer"),
        ("Sopran", "sopran", "singer"),
        ("sonstige Schauspiel", "actor", "actor"),
        ("Schauspiel (diverse Rollen)", "actor", "actor"),
        ("Tanz (weibliche Rollen)", "dancer", "dancer"),
        ("Puppenspiel / Figurentheater", "puppeteer", "puppeteer"),
        ("Choreografie / Direktion", "choreografie / direktion", "choreographer"),
        ("Autor*in", "author", "author"),
        ("Assistenz Musiktheaterregie", "assistenz musiktheaterregie", "assistant_director"),
        ("Musiktheaterregie", "musiktheaterregie", "director"),
    ],
)
def test_singing_and_music_theatre_credits_in_theatre_uploads(db, theatre, role, expected_role, expected_type) -> None:
    upload(
        theatre,
        {
            "title": "Opera",
            "url": "https://theatre.example/p/opera",
            "memberships": [{"name": "Example", "type": "actor", "role_name": role}],
        },
    )
    person = rows(db, Person, Person.name == "Example")[0]
    membership = rows(db, ProductionMembership, ProductionMembership.person_id == person.id)[0]
    assert person.type == [expected_type]
    assert membership.role_name == expected_role
    assert membership.character_name is None


def test_singer_character_is_preserved_in_upload_and_cast_coverage(db, theatre) -> None:
    upload(
        theatre,
        {
            "title": "Opera",
            "url": "https://theatre.example/p/opera",
            "memberships": [{"name": "Singer", "role_name": "Sopran", "character_name": "Sophie"}],
        },
    )
    membership = rows(db, ProductionMembership)[0]
    assert (membership.role_name, membership.character_name) == ("sopran", "Sophie")
    assert theatre_status(theatre.id)["fields"]["cast"] == 1


@pytest.mark.parametrize(
    "character",
    [
        " Spiel ",
        "ENSEMBLE",
        "diverse Rollen",
        "verschiedene",
        "verschiedene Rollen",
        "Hauptrolle",
        "Diverse",
        "Schauspiel",
    ],
)
def test_generic_characters_are_cleared_before_import_deduplication(db, theatre, character) -> None:
    record = {
        "title": "Cast",
        "url": "https://theatre.example/cast",
        "memberships": [{"name": "Actor", "role_name": "actor", "character_name": character}],
    }
    upload(theatre, record)
    membership = rows(db, ProductionMembership)[0]
    assert membership.role_name == "actor"
    assert membership.character_name is None
    with Session(db) as session:
        production = session.get(Production, membership.production_id)
        assert production is not None
        assert not ensure_credit(session, production, membership.person_id, "actor", character, None)
    assert len(rows(db, ProductionMembership)) == 1


@pytest.mark.parametrize(
    "character",
    [
        " Spiel ",
        "ENSEMBLE",
        "diverse Rollen",
        "verschiedene",
        "verschiedene Rollen",
        "Hauptrolle",
        "Diverse",
        "Schauspiel",
    ],
)
def test_character_write_gate_and_existing_data_backfill(db, theatre, character) -> None:
    person, production = save(db, Person(name="Actor"), Production(name="Cast", organization_id=theatre.id))
    with Session(db) as session:
        membership = ProductionMembership(
            person_id=person.id, production_id=production.id, role_name="Spiel", character_name=" Ensemble "
        )
        session.add(membership)
        session.commit()
        session.refresh(membership)
        assert membership.character_name is None
        assert membership.role_name == "Spiel"
        membership.character_name = character
        session.commit()
        session.refresh(membership)
        assert membership.character_name is None
        membership.character_name = "Hamlet"
        session.commit()
        session.refresh(membership)
        assert membership.character_name == "Hamlet"
        preserved = ProductionMembership(
            person_id=person.id, production_id=production.id, role_name="actor", character_name="Ophelia"
        )
        session.add(preserved)
        session.commit()
        preserved_id = preserved.id
    # Bypass the ORM gate to represent existing imported data.
    with db.begin() as connection:
        connection.execute(
            update(ProductionMembership)
            .where(col(ProductionMembership.id) != preserved_id)
            .values(character_name=character)
        )
        with Operations.context(MigrationContext.configure(connection)):
            for name in ("0021_generic_character_names", "0022_more_generic_character_names"):
                migration = import_module(f"backend.migrations.versions.{name}")
                migration.upgrade()
                migration.upgrade()
    membership = rows(db, ProductionMembership, ProductionMembership.id != preserved_id)[0]
    assert membership.character_name is None
    assert membership.role_name == "Spiel"
    assert rows(db, ProductionMembership, ProductionMembership.id == preserved_id)[0].character_name == "Ophelia"


@pytest.mark.parametrize(
    ("title", "previous_type"),
    [
        ("Performance", "actor"),
        ("sonstige Musiktheater", "composer"),
        ("Assistenz Dramaturgie", "dramaturg"),
        ("Leitung Musiktheaterregie", "director"),
    ],
)
def test_unmapped_titles_survive_uploads(db, theatre, title, previous_type) -> None:
    upload(
        theatre,
        {
            "title": "Production",
            "url": "https://theatre.example/p/production",
            "memberships": [{"name": "Example", "type": previous_type, "role_name": title}],
        },
    )
    person = rows(db, Person, Person.name == "Example")[0]
    membership = rows(db, ProductionMembership, ProductionMembership.person_id == person.id)[0]
    assert person.type == [previous_type]
    assert membership.role_name == title.casefold()


def test_person_and_production_fields_survive_import(db, theatre) -> None:
    upload(
        theatre,
        {
            "title": "Current fields",
            "url": "https://theatre.example/p/current",
            "tags": ["drama"],
            "critics": ["https://reviews.example/current"],
            "memberships": [
                {
                    "name": "Multi-role Person",
                    "type": ["actor", "director"],
                    "role_name": "Regie",
                    "url": "https://theatre.example/people/1",
                    "urls": ["https://profile.example/1"],
                    "born": "1980-01-02",
                    "nationality": "Example",
                },
                {"name": "Actor", "type": "actor", "role_name": "source label", "character_name": "Hamlet"},
            ],
        },
    )
    person = rows(db, Person, Person.name == "Multi-role Person")[0]
    assert person.type == ["actor", "director"]
    assert person.born == dt.datetime(1980, 1, 2)
    assert person.born_precision == "day"
    assert person.urls == ["https://theatre.example/people/1", "https://profile.example/1"]
    assert rows(db, ProductionMembership, ProductionMembership.person_id == person.id)[0].role_name == "director"
    assert rows(db, ProductionMembership, ProductionMembership.role_name == "actor")[0].character_name == "Hamlet"
    production = rows(db, Production)[0]
    assert (production.tags, production.critics) == (["drama"], ["https://reviews.example/current"])
    # The person page URL identifies the person again, even with a changed spelling.
    upload(
        theatre,
        {
            "title": "Other",
            "url": "https://theatre.example/p/other",
            "memberships": [
                {"name": "Multi Role Person", "url": "https://theatre.example/people/1", "role_name": "Regie"}
            ],
        },
    )
    assert len(rows(db, Person)) == 2


def test_invalid_upload_writes_nothing(db, theatre) -> None:
    with pytest.raises(ValueError):
        upload(
            theatre,
            {"title": "Valid", "url": "https://theatre.example/1"},
            {"title": "Bad", "url": "https://theatre.example/2", "memberships": [{"name": "P", "url": "javascript:x"}]},
        )
    assert not rows(db, Source)
    assert not rows(db, Production)


@pytest.mark.parametrize(
    "prefix", ["nach ", "frei nach ", "  FREI \t NACH  ", "frei nach dem Buch/Film von ", "nach dem Roman von ", "von "]
)
def test_prefixed_people_reuse_existing_author_in_json(db, theatre, prefix) -> None:
    author = save(db, Person(name="Berthold Brecht", type=["author"]))[0]
    record = {
        "title": "Brecht play",
        "url": "https://theatre.example/brecht",
        "author": f"{prefix}Berthold Brecht",
        "memberships": [{"name": f"{prefix}Berthold Brecht", "type": "author", "role_name": "author"}],
        "text": {"title": "Brecht play", "authors": [f"{prefix}Berthold Brecht"]},
    }
    assert upload(theatre, record)["created"] == ["Brecht play"]
    assert upload(theatre, record)["unchanged"] == ["Brecht play"]
    assert [person.id for person in rows(db, Person)] == [author.id]
    assert [credit.person_id for credit in rows(db, ProductionMembership)] == [author.id]
    assert [credit.person_id for credit in rows(db, TextContribution)] == [author.id]


def test_person_name_gate_normalizes_validated_and_direct_writes(db) -> None:
    assert Person.model_validate({"name": "frei nach Berthold Brecht"}).name == "Berthold Brecht"
    person = save(db, Person(name="nach Berthold Brecht"))[0]
    assert person.name == "Berthold Brecht"
    with Session(db) as session:
        stored = session.get(Person, person.id)
        assert stored is not None
        stored.name = "FREI NACH Hans von Brandenburg"
        session.commit()
        session.refresh(stored)
        assert stored.name == "Hans von Brandenburg"
    for name in ("nach", "frei nach", "  "):
        with pytest.raises(ValueError, match="Person name must not be empty"):
            Person.model_validate({"name": name})
        with Session(db) as session:
            session.add(Person(name=name))
            with pytest.raises(ValueError, match="Person name must not be empty"):
                session.flush()
    assert len(rows(db, Person)) == 1


@pytest.mark.parametrize("cli", [False, True])
def test_theatre_import_name_gate_and_author_split(db, theatre, tmp_path, cli) -> None:
    record = {
        "title": "Play",
        "url": "https://theatre.example/name-gate",
        "author": "von Heiner Müller, nach Shakespeare",
        "memberships": [
            {
                "name": "von Heiner Müller, nach Shakespeare",
                "role_name": "author",
                "url": "https://theatre.example/combined-credit",
            },
            {"name": "Actor*", "role_name": "actor"},
            {"name": "*Unknown", "role_name": "director"},
        ],
        "text": {
            "title": "Play",
            "authors": ["von Heiner Müller, nach Shakespeare"],
            "translators": ["Translator*"],
        },
    }

    def run_import():
        if cli:
            path = tmp_path / "20260607_productions.json"
            path.write_text(json.dumps([record]), encoding="utf-8")
            return import_staged_productions(json_path=path, actor_id="test", organization_name=theatre.name)
        return upload(theatre, record)

    assert run_import()["created"] == ["Play"]
    assert run_import()["unchanged"] == ["Play"]
    people = {person.name: person.id for person in rows(db, Person)}
    assert set(people) == {"Heiner Müller", "Shakespeare", "Actor", "*Unknown", "Translator"}
    memberships = {(row.person_id, row.role_name) for row in rows(db, ProductionMembership)}
    assert (people["Heiner Müller"], "author") in memberships
    assert (people["Shakespeare"], "author") in memberships
    assert {row.person_id for row in rows(db, TextContribution) if row.role == "author"} == {
        people["Heiner Müller"],
        people["Shakespeare"],
    }
    source_record = rows(db, SourceRecord, SourceRecord.entity_type == EntityType.PRODUCTION)[0]
    assert source_record.payload["split_author_evidence"][0]["url"] == "https://theatre.example/combined-credit"
    assert all(not person.urls for person in rows(db, Person))
    cases = rows(db, ReconciliationCase, ReconciliationCase.operation == "person_name_review")
    assert len(cases) == 1
    assert cases[0].target_id == people["*Unknown"]
    preview = preview_case(cases[0].id)
    approve_case(cases[0].id, revision=preview["revision"], actor_id="test")
    assert rows(db, ReconciliationCase, ReconciliationCase.id == cases[0].id)[0].status == "approved"
    assert run_import()["unchanged"] == ["Play"]
    assert len(rows(db, ReconciliationCase, ReconciliationCase.operation == "person_name_review")) == 1


def test_theatre_import_flags_names_only_in_text_metadata(db, theatre) -> None:
    upload(
        theatre,
        {
            "title": "Text only",
            "url": "https://theatre.example/text-only",
            "text": {"title": "Text only", "authors": ["*Author"], "translators": ["*Translator"]},
        },
    )
    people = {person.name: person.id for person in rows(db, Person)}
    cases = rows(db, ReconciliationCase, ReconciliationCase.operation == "person_name_review")
    assert {case.target_id for case in cases} == {people["*Author"], people["*Translator"]}


def test_leading_star_case_is_visible_in_review_queue(db, theatre) -> None:
    upload(
        theatre,
        {
            "title": "Play",
            "url": "https://theatre.example/star-review",
            "memberships": [{"name": "*Unknown", "role_name": "actor"}],
        },
    )
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Personen (1)"
    app.run()
    assert not app.exception
    assert not app.error
    assert any("Personenname beginnt mit *" in element.value for element in app.markdown)


def test_review_does_not_restore_corrected_starred_name(db, theatre) -> None:
    upload(
        theatre,
        {
            "title": "Play",
            "url": "https://theatre.example/correct-name",
            "memberships": [{"name": "*Unknown", "role_name": "actor"}],
        },
    )
    case = rows(db, ReconciliationCase, ReconciliationCase.operation == "person_name_review")[0]
    with Session(db) as session:
        person = session.get(Person, case.target_id)
        assert person is not None
        person.name = "Known"
        session.commit()
    preview = preview_case(case.id)
    approve_case(case.id, revision=preview["revision"], actor_id="test")
    assert rows(db, Person, Person.id == case.target_id)[0].name == "Known"


def test_theatre_import_rejects_empty_split_name_without_writes(db, theatre) -> None:
    with pytest.raises(ValueError, match="Person name must not be empty"):
        upload(theatre, {"title": "Play", "url": "https://theatre.example/invalid", "author": "Person, "})
    assert not rows(db, Person)
    assert not rows(db, Source)


def test_author_phrase_and_aliases_share_the_persistence_gate(db) -> None:
    person = save(
        db,
        Person(
            name="frei nach dem Buch/Film von Bla",
            alt_names=["Nach Johann W. Goethe", "frei nach Johann W. Goethe"],
        ),
    )[0]
    assert person.name == "Bla"
    assert person.alt_names == ["Johann W. Goethe"]


@pytest.mark.parametrize("variant", ["jean paul beard", "JeanPaulBeard", "Jean-Paul Beard", "Jean\u2014Paul Beard"])
def test_spelling_variants_reuse_author_text_and_keep_alias(db, theatre, variant) -> None:
    record = {
        "title": "Shared work",
        "url": "https://theatre.example/shared",
        "author": "Jean-Paul Béard",
        "text": {"title": "Shared work", "authors": ["Jean-Paul Béard"]},
    }
    upload(theatre, record)
    person = rows(db, Person)[0]
    text = rows(db, Text)[0]
    incoming = {**record, "author": variant, "text": {"title": "Shared work", "authors": [variant]}}
    assert upload(theatre, incoming)["merged"] == ["Shared work"]
    assert upload(theatre, incoming)["unchanged"] == ["Shared work"]
    assert [(row.id, row.alt_names) for row in rows(db, Person)] == [(person.id, [variant])]
    assert [row.id for row in rows(db, Text)] == [text.id]
    assert len(rows(db, ProductionMembership)) == 1


@pytest.mark.parametrize("same_production", [True, False])
def test_middle_initial_match_is_limited_to_same_production(db, theatre, same_production) -> None:
    original = {
        "title": "Original",
        "url": "https://theatre.example/original",
        "memberships": [{"name": "Simon J. Klug", "type": "director", "role_name": "Regie"}],
    }
    upload(theatre, original)
    person = rows(db, Person)[0]
    incoming = {
        **original,
        "memberships": [{"name": "Simon Klug", "type": "director", "role_name": "Regie"}],
    }
    if not same_production:
        incoming.update(title="Different", url="https://theatre.example/different")
    result = upload(theatre, incoming)
    assert not result["review"]
    assert len(rows(db, Person)) == (1 if same_production else 2)
    if same_production:
        assert rows(db, Person)[0].id == person.id
        assert rows(db, Person)[0].alt_names == ["Simon Klug"]
        assert len(rows(db, ProductionMembership)) == 1


def test_ambiguous_middle_initials_do_not_choose_a_person(db, theatre) -> None:
    record = {
        "title": "Ensemble",
        "url": "https://theatre.example/ensemble",
        "memberships": [{"name": name, "type": "actor"} for name in ("Simon J. Klug", "Simon K. Klug")],
    }
    upload(theatre, record)
    upload(theatre, {**record, "memberships": [{"name": "Simon Klug", "type": "actor"}]})
    assert {person.name for person in rows(db, Person)} == {"Simon J. Klug", "Simon K. Klug", "Simon Klug"}


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("Simon J. Klug", "Simon Josef Klug", True),
        ("Simon J. Klug", "Simon K. Klug", False),
        ("Simon Josef Klug", "Simon Klug", False),
        ("Simon J. Klug", "S. Klug", False),
        ("Simon J. Klug Jr.", "Simon Klug", False),
    ],
)
def test_initial_matching_keeps_other_name_distinctions(left, right, expected) -> None:
    assert names_match(left, right, allow_initials=True) is expected


def test_accented_alias_is_found_in_other_productions(db, theatre) -> None:
    person = save(db, Person(name="Primary Name", alt_names=["Jean-Paul Béard"]))[0]
    upload(
        theatre,
        {
            "title": "Alias",
            "url": "https://theatre.example/alias",
            "memberships": [{"name": "JeanPaulBeard", "type": "actor"}],
        },
    )
    assert [row.id for row in rows(db, Person)] == [person.id]
    assert rows(db, Person)[0].alt_names == ["Jean-Paul Béard", "JeanPaulBeard"]


def test_cli_import_requires_existing_theatre_and_infers_capture_date(db, theatre, tmp_path) -> None:
    path = tmp_path / "20260607_productions.json"
    path.write_text('[{"title": "Work", "url": "https://theatre.example/1"}]')
    with pytest.raises(ValueError, match="exactly one theatre"):
        import_staged_productions(json_path=path, actor_id="test", organization_name="Unknown")
    assert import_staged_productions(json_path=path, actor_id="test", organization_name="staatstheater")["created"]
    with Session(db) as session:
        record = session.exec(select(SourceRecord)).one()
        assert record.captured_at is not None
        assert record.captured_at.date() == dt.date(2026, 6, 7)


def test_conflict_ui_shows_both_sides_and_merges(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    upload(theatre, HAMLET)
    app = AppTest.from_file(str(REVIEW_APP)).run()
    assert not app.exception
    assert app.tabs[0].label == "Produktionen (1)"
    target_expander = next(item for item in app.expander if item.label == "Andere Produktion auswählen")
    assert target_expander.selectbox[0].label == "Links · Bestehende Produktion"
    markdown = " ".join(element.value for element in app.markdown)
    assert "Hamlet · Staatstheater" in markdown
    assert "Hamlet · Premiere 14.02.2026 · Staatstheater" in markdown
    shown = " ".join(" ".join(element.options) for element in app.selectbox) + markdown
    assert str(theatre.id) not in shown
    next(button for button in app.button if button.label == "Zusammenführen · Upload bevorzugen").click().run()
    assert not app.exception
    assert rows(db, Production)[0].description == "Official text"
    assert len(rows(db, Production)) == 1
    assert app.tabs[0].label == "Produktionen (0)"


@pytest.mark.parametrize("create", [False, True])
def test_conflict_ui_omits_incoming_people_without_deleting_existing_credits(db, theatre, create) -> None:
    production = existing_hamlet(db, theatre)
    production.description = "Old text"
    save(db, production)
    known = save(db, Person(name="Known Actor"))[0]
    record = {
        **HAMLET,
        "memberships": [*HAMLET["memberships"], {"name": known.name, "type": "actor", "role_name": "actor"}],
    }
    upload(theatre, record)
    app = AppTest.from_file(str(REVIEW_APP)).run()
    assert not app.exception
    assert not any(box.label == "Beteiligte nicht übernehmen" for box in app.multiselect)
    editor = app.dataframe[1]
    assert editor.value["Person"].tolist() == ["Actor One", "Known Actor", "William Shakespeare"]
    assert editor.proto.editing_mode == editor.proto.EditingMode.DYNAMIC
    assert app.dataframe[2].value["Person"].tolist() == ["Director One"]
    editor_key = editor.proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {"edited_rows": {}, "added_rows": [], "deleted_rows": [0, 1]}
    app.run()
    assert app.dataframe[1].value["Person"].tolist() == ["William Shakespeare"]
    app.run()
    assert app.dataframe[1].value["Person"].tolist() == ["William Shakespeare"]
    button_label = "Beide behalten" if create else "Zusammenführen · Upload bevorzugen"
    next(button for button in app.button if button.label == button_label).click().run()
    assert not app.exception
    assert "Actor One" not in {person.name for person in rows(db, Person)}
    assert rows(db, Person, Person.id == known.id)
    memberships = rows(db, ProductionMembership)
    assert known.id not in {membership.person_id for membership in memberships}
    assert len([membership for membership in memberships if membership.production_id == production.id]) == (
        1 if create else 2
    )
    assert len(rows(db, Production)) == (2 if create else 1)
    decision = rows(db, ReconciliationCase, ReconciliationCase.operation == OPERATION)[0].context["decision"]
    assert decision["omitted_credits"] == [1, 2]


def test_omitted_author_is_not_recreated_by_text_metadata(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    upload(theatre, {**HAMLET, "text": {"title": "Hamlet", "authors": [HAMLET["author"]]}})
    case = list_production_cases()[0]
    review = production_review(case["id"])
    author_index = next(row["credit_index"] for row in review["people"] if row["role"] == "author")
    resolve_production_case(case["id"], revision=review["revision"], actor_id="test", omitted_credits=[author_index])
    assert HAMLET["author"] not in {person.name for person in rows(db, Person)}
    assert not rows(db, TextContribution)


@pytest.mark.parametrize("create", [False, True])
def test_review_splits_author_into_two_live_matched_credits(db, theatre, create) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    alice, bob = save(db, Person(name="Alice", type=["author"]), Person(name="Bob", type=["author"]))
    upload(
        theatre,
        {
            **HAMLET,
            "author": "Alice und Bob",
            "memberships": [],
            "text": {"title": "Hamlet", "authors": ["Alice und Bob"]},
        },
    )
    app = AppTest.from_file(str(REVIEW_APP)).run()
    editor_key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {
        "edited_rows": {0: {"Person": "Alice"}},
        "added_rows": [{"Person": "Bob", "Funktion": "author", "Figur": ""}],
        "deleted_rows": [],
    }
    app.run()
    assert not app.exception
    assert not app.error
    assert app.dataframe[1].value["Person"].tolist() == ["Alice", "Bob"]
    assert app.dataframe[1].value["Ergebnis"].tolist() == [
        "🆕 wird verknüpft (Person existiert)",
        "🆕 wird verknüpft (Person existiert)",
    ]
    assert "Alice, Bob" in app.dataframe[0].value.iloc[-1]["Upload"]
    assert len(rows(db, Person)) == 2
    assert not rows(db, ProductionMembership)
    assert not rows(db, TextContribution)
    app.run()
    assert app.dataframe[1].value["Person"].tolist() == ["Alice", "Bob"]
    label = "Beide behalten" if create else "Zusammenführen · Upload bevorzugen"
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception
    assert not app.error
    assert {credit.person_id for credit in rows(db, ProductionMembership)} == {alice.id, bob.id}
    assert {credit.person_id for credit in rows(db, TextContribution)} == {alice.id, bob.id}
    assert len(rows(db, Person)) == 2
    decision = rows(db, ReconciliationCase, ReconciliationCase.operation == OPERATION)[0].context["decision"]
    assert decision["added_credits"] == [{"name": "Bob", "role": "author", "character": ""}]


def test_review_result_updates_after_each_confirmed_edit(db, theatre) -> None:
    production = existing_hamlet(db, theatre)
    production.description = "Old text"
    save(db, production)
    upload(theatre, {**HAMLET, "memberships": [HAMLET["memberships"][1]]})
    app = AppTest.from_file(str(REVIEW_APP)).run()
    assert app.dataframe[1].value.iloc[0]["Ergebnis"] == "🆕 Person wird neu angelegt"
    key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[key] = {
        "edited_rows": {0: {"Person": "Director One", "Funktion": "director", "Figur": ""}},
        "added_rows": [],
        "deleted_rows": [],
    }
    app.run()
    assert not app.exception
    assert app.dataframe[1].value.iloc[0]["Ergebnis"] == "✅ in beiden"
    key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[key] = {"edited_rows": {0: {"Person": "Brand New"}}, "added_rows": [], "deleted_rows": []}
    app.run()
    assert not app.exception
    assert app.dataframe[1].value.iloc[0]["Ergebnis"] == "🆕 Person wird neu angelegt"
    assert app.dataframe[1].value.iloc[0]["Funktion"] == "director"
    assert not app.dataframe[1].value.iloc[0]["Figur"]
    assert "Brand New" not in {person.name for person in rows(db, Person)}


def test_review_can_add_and_delete_people_when_upload_has_no_people(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    upload(theatre, {**HAMLET, "author": None, "memberships": []})
    app = AppTest.from_file(str(REVIEW_APP)).run()
    assert not app.exception
    assert app.dataframe[1].value.empty
    key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[key] = {
        "edited_rows": {},
        "added_rows": [
            {"Person": "Omit author", "Funktion": "author"},
            {"Person": "New author", "Funktion": "author"},
        ],
        "deleted_rows": [],
    }
    app.run()
    assert not app.exception
    assert not app.error
    assert app.dataframe[1].value["Person"].tolist() == ["Omit author", "New author"]
    assert not rows(db, Person)
    key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[key] = {"edited_rows": {}, "added_rows": [], "deleted_rows": [0]}
    app.run()
    app.run()
    assert app.dataframe[1].value["Person"].tolist() == ["New author"]
    next(button for button in app.button if button.label == "Zusammenführen · Upload bevorzugen").click().run()
    assert not app.exception
    assert not app.error
    author = rows(db, Person)[0]
    assert author.name == "New author"
    assert author.type == ["author"]
    assert [credit.person_id for credit in rows(db, TextContribution)] == [author.id]


@pytest.mark.parametrize("added", [{"name": "frei nach", "role": "author"}, {"name": "Person", "role": "invalid"}])
def test_added_credit_validation_is_shared_by_preview_and_save(db, theatre, added) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    upload(theatre, HAMLET)
    case = list_production_cases()[0]
    review = production_review(case["id"])
    with pytest.raises(ValueError):
        production_review(case["id"], added_credits=[added])
    with pytest.raises(ValueError):
        resolve_production_case(case["id"], revision=review["revision"], actor_id="test", added_credits=[added])
    assert not rows(db, Person)
    assert rows(db, ReconciliationCase, ReconciliationCase.operation == OPERATION)[0].status == "pending"


def test_draft_preview_keeps_original_revision_and_credit_indices(db, theatre) -> None:
    production = existing_hamlet(db, theatre)
    production.description = "Old text"
    save(db, production)
    upload(theatre, HAMLET)
    case = list_production_cases()[0]
    original = production_review(case["id"])
    draft = production_review(
        case["id"],
        omitted_credits=[1],
        edited_credits={2: {"name": "New author"}},
        added_credits=[{"name": "New actor", "role": "actor"}],
    )
    assert draft["revision"] == original["revision"]
    assert {row["credit_index"]: row["name"] for row in draft["people"] if "credit_index" in row} == {
        0: "Director One",
        2: "New author",
        3: "New actor",
    }
    assert production_review(case["id"]) == original
    assert {person.name for person in rows(db, Person)} == {"William Shakespeare", "Director One"}


def test_draft_preview_indexes_names_once_and_reuses_cast(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    save(db, *(Person(name=f"Person {index}") for index in range(30)))
    upload(
        theatre,
        {
            **HAMLET,
            "author": None,
            "memberships": [{"name": f"Person {index}", "role_name": "actor"} for index in range(30)],
        },
    )
    case = list_production_cases()[0]
    statements = []

    @event.listens_for(db, "before_cursor_execute")
    def count_queries(_connection, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    draft = production_review(case["id"], edited_credits={0: {"name": "New person"}})
    assert draft["people"][0]["status"] == "new_person"
    assert all(row["status"] == "new_known" for row in draft["people"][1:])
    assert (
        sum(
            statement.splitlines()[0].strip() == "SELECT person.id, person.name, person.alt_names"
            for statement in statements
        )
        == 1
    )
    assert not any("search_fold" in statement for statement in statements)
    assert sum("FROM productionmembership JOIN person" in statement for statement in statements) <= 4
    assert len(statements) <= 75


def test_preview_name_index_preserves_alias_cast_and_source_matching(db, theatre) -> None:
    production = save(db, Production(name="Hamlet", organization_id=theatre.id))[0]
    alias, cast, namesake, source_person = save(
        db,
        Person(name="Primary Name", alt_names=["Bérénice-Jean"]),
        Person(name="Rainer Maria Rilke"),
        Person(name="Same Name"),
        Person(name="Same Name"),
    )
    source = save(db, Source(name="theatre.example"))[0]
    profile = "https://theatre.example/person"
    save(
        db,
        ProductionMembership(production_id=production.id, person_id=cast.id, role_name="actor"),
        ProductionMembership(production_id=production.id, person_id=namesake.id, role_name="actor"),
        EntitySource(source_id=source.id, entity_type="person", entity_id=source_person.id, external_url=profile),
    )
    with Session(db) as session:
        lookup = CreditPeople(session)
        for name, urls, expected in (
            ("BereniceJean", [], alias.id),
            ("Rainer M. Rilke", [], cast.id),
            ("Same Name", [], namesake.id),
            ("Same Name", [profile], source_person.id),
            ("Missing person", [], None),
        ):
            credit = {"name": name, "urls": urls}
            options = {"production": production, "organization_id": theatre.id, "source_id": source.id}
            original = _find_person(session, credit, **options)
            indexed = _find_person(session, credit, people_lookup=lookup, **options)
            assert (original.id if original else None) == (indexed.id if indexed else None) == expected


def test_preview_name_index_is_fresh_and_save_rejects_stale_matching(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    upload(theatre, {**HAMLET, "author": None, "memberships": [{"name": "Unknown person", "role_name": "actor"}]})
    case = list_production_cases()[0]
    original = production_review(case["id"])
    assert original["people"][0]["status"] == "new_person"
    save(db, Person(name="Known person", alt_names=["Unknown person"]))
    updated = production_review(case["id"])
    assert updated["people"][0]["status"] == "new_known"
    with pytest.raises(ValueError, match="Data changed"):
        resolve_production_case(case["id"], revision=original["revision"], actor_id="test")
    assert not rows(db, ProductionMembership)
    assert rows(db, ReconciliationCase, ReconciliationCase.operation == OPERATION)[0].status == "pending"


@pytest.mark.parametrize("create", [False, True])
def test_conflict_ui_edits_person_role_and_character_while_omitting_another_row(db, theatre, create) -> None:
    production = existing_hamlet(db, theatre)
    production.description = "Old text"
    save(db, production)
    known = save(db, Person(name="Known Performer", type=["actor"]))[0]
    record = {
        **HAMLET,
        "memberships": [
            HAMLET["memberships"][0],
            {
                **HAMLET["memberships"][1],
                "url": "https://theatre.example/original-actor",
                "born": "1980-01-02",
                "description": "Original actor biography",
            },
            {"name": "Omitted Actor", "type": "actor", "role_name": "actor"},
        ],
    }
    upload(theatre, record)
    app = AppTest.from_file(str(REVIEW_APP)).run()
    assert not app.exception
    editor = app.dataframe[1]
    columns = json.loads(editor.proto.columns)
    assert columns["Ergebnis"]["disabled"]
    assert not columns.get("Person", {}).get("disabled", False)
    assert not columns.get("Funktion", {}).get("disabled", False)
    assert not columns.get("Figur", {}).get("disabled", False)
    editor_key = editor.proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {
        "edited_rows": {0: {"Person": known.name, "Funktion": "singer", "Figur": "Ophelia"}},
        "added_rows": [],
        "deleted_rows": [1],
    }
    app.run()
    label = "Beide behalten" if create else "Zusammenführen · Upload bevorzugen"
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception
    assert not app.error
    assert not {person.name for person in rows(db, Person)} & {"Actor One", "Omitted Actor"}
    performer = rows(db, Person, Person.id == known.id)[0]
    assert performer.name == known.name
    assert "singer" in performer.type
    assert performer.urls == []
    assert performer.born is None and performer.description is None
    membership = rows(db, ProductionMembership, ProductionMembership.person_id == known.id)[0]
    assert membership.role_name == "singer"
    assert membership.character_name == "Ophelia"
    assert (membership.production_id != production.id) == create
    decision = rows(db, ReconciliationCase, ReconciliationCase.operation == OPERATION)[0].context["decision"]
    assert decision["edited_credits"]["1"] == {"name": known.name, "role": "singer", "character": "Ophelia"}
    assert decision["omitted_credits"] == [2]


@pytest.mark.parametrize("role", ["author", "actor"])
def test_edited_author_updates_text_metadata_without_recreating_original(db, theatre, role) -> None:
    author = save(db, Person(name="Berthold Brecht", type=["author"]))[0]
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    record = {**HAMLET, "text": {"title": "Hamlet", "authors": [HAMLET["author"]]}}
    upload(theatre, record)
    case = list_production_cases()[0]
    review = production_review(case["id"])
    index = next(row["credit_index"] for row in review["people"] if row["role"] == "author")
    resolve_production_case(
        case["id"],
        revision=review["revision"],
        actor_id="test",
        edited_credits={index: {"name": "nach Berthold Brecht", "role": role, "character": "Hamlet"}},
    )
    assert HAMLET["author"] not in {person.name for person in rows(db, Person)}
    membership = rows(db, ProductionMembership, ProductionMembership.person_id == author.id)[0]
    assert membership.role_name == role
    assert membership.character_name == ("Hamlet" if role == "actor" else None)
    contributions = rows(db, TextContribution)
    assert [credit.person_id for credit in contributions] == ([author.id] if role == "author" else [])


@pytest.mark.parametrize(
    ("index", "changes"),
    [(0, {"name": "Other Director"}), (1, {"name": ""}), (1, {"role": "invalid"}), (1, {"Ergebnis": "same"})],
)
def test_credit_edits_reject_protected_rows_and_invalid_fields(db, theatre, index, changes) -> None:
    production = existing_hamlet(db, theatre)
    production.description = "Old text"
    save(db, production)
    upload(theatre, HAMLET)
    case = list_production_cases()[0]
    review = production_review(case["id"])
    with pytest.raises(ValueError):
        resolve_production_case(
            case["id"], revision=review["revision"], actor_id="test", edited_credits={index: changes}
        )
    assert rows(db, ReconciliationCase, ReconciliationCase.operation == OPERATION)[0].status == "pending"
    assert "Actor One" not in {person.name for person in rows(db, Person)}


def test_conflict_ui_reports_invalid_person_edit_without_saving(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    upload(theatre, HAMLET)
    app = AppTest.from_file(str(REVIEW_APP)).run()
    editor_key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {
        "edited_rows": {0: {"Person": "frei nach"}},
        "added_rows": [],
        "deleted_rows": [],
    }
    next(button for button in app.button if button.label == "Zusammenführen · Upload bevorzugen").click().run()
    assert not app.exception
    assert any("Person name must not be empty" in error.value for error in app.error)
    assert rows(db, ReconciliationCase, ReconciliationCase.operation == OPERATION)[0].status == "pending"
    assert not rows(db, Person)


@pytest.mark.parametrize("prefer_upload", [False, True])
def test_editing_role_rechecks_new_direction_conflict(db, theatre, prefer_upload) -> None:
    production = existing_hamlet(db, theatre)
    production.description = "Old text"
    save(db, production)
    upload(theatre, {**HAMLET, "memberships": [HAMLET["memberships"][1]]})
    app = AppTest.from_file(str(REVIEW_APP)).run()
    editor_key = app.dataframe[1].proto.id.split("-", 2)[2]
    app.session_state[editor_key] = {
        "edited_rows": {0: {"Funktion": "director"}},
        "added_rows": [],
        "deleted_rows": [],
    }
    label = "Zusammenführen · Upload bevorzugen" if prefer_upload else "Zusammenführen · Bestand bevorzugen"
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception
    assert not app.error
    membership = rows(db, ProductionMembership, ProductionMembership.role_name == "director")[0]
    person = rows(db, Person, Person.id == membership.person_id)[0]
    assert person.name == ("Actor One" if prefer_upload else "Director One")
    assert membership.character_name is None
    assert len(rows(db, ProductionMembership, ProductionMembership.role_name == "director")) == 1


def test_edited_author_updates_nested_source_text_authors(db, theatre) -> None:
    author = save(db, Person(name="Berthold Brecht", type=["author"]))[0]
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    record = {
        **HAMLET,
        "text": {
            "title": "Hamlet",
            "authors": [HAMLET["author"]],
            "based_on": {"title": "Source work", "authors": [HAMLET["author"]]},
        },
    }
    upload(theatre, record)
    case = list_production_cases()[0]
    review = production_review(case["id"])
    index = next(row["credit_index"] for row in review["people"] if row["role"] == "author")
    resolve_production_case(
        case["id"], revision=review["revision"], actor_id="test", edited_credits={index: {"name": author.name}}
    )
    assert HAMLET["author"] not in {person.name for person in rows(db, Person)}
    contributions = rows(db, TextContribution)
    assert len(contributions) == 2
    assert {credit.person_id for credit in contributions} == {author.id}


def test_character_only_edit_preserves_independent_text_authors(db, theatre) -> None:
    author = save(db, Person(name="Berthold Brecht", type=["author"]))[0]
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    upload(theatre, {**HAMLET, "text": {"title": "Hamlet", "authors": [author.name]}})
    case = list_production_cases()[0]
    review = production_review(case["id"])
    index = next(row["credit_index"] for row in review["people"] if row["role"] == "author")
    resolve_production_case(
        case["id"], revision=review["revision"], actor_id="test", edited_credits={index: {"character": "Not a figure"}}
    )
    assert [credit.person_id for credit in rows(db, TextContribution)] == [author.id]


@pytest.mark.parametrize("omitted", [[-1], [False], [0]])
def test_omissions_reject_unknown_or_existing_credits(db, theatre, omitted) -> None:
    production = existing_hamlet(db, theatre)
    production.description = "Old text"
    save(db, production)
    upload(theatre, HAMLET)
    case = list_production_cases()[0]
    review = production_review(case["id"])
    with pytest.raises(ValueError, match="Only incoming-only credits"):
        resolve_production_case(case["id"], revision=review["revision"], actor_id="test", omitted_credits=omitted)
    assert rows(db, ReconciliationCase, ReconciliationCase.operation == OPERATION)[0].status == "pending"
    assert "Actor One" not in {person.name for person in rows(db, Person)}


def test_omitting_incoming_director_keeps_existing_direction(db, theatre) -> None:
    production = existing_hamlet(db, theatre)
    upload(
        theatre,
        {**HAMLET, "memberships": [{"name": "Other Director", "type": "director", "role_name": "director"}]},
    )
    case = list_production_cases()[0]
    review = production_review(case["id"])
    resolve_production_case(
        case["id"],
        revision=review["revision"],
        actor_id="test",
        choices={"director": "incoming"},
        omitted_credits=[0],
    )
    memberships = rows(
        db,
        ProductionMembership,
        ProductionMembership.production_id == production.id,
        ProductionMembership.role_name == "director",
    )
    assert len(memberships) == 1
    assert rows(db, Person, Person.id == memberships[0].person_id)[0].name == "Director One"


def test_production_review_links_to_editor_without_inline_editing(db, theatre) -> None:
    production = save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))[0]
    upload(theatre, HAMLET)
    app = AppTest.from_file(str(REVIEW_APP)).run()
    assert not app.exception
    assert any(f"./productions?production={production.id}" in item.value for item in app.markdown)
    assert not any(button.label in {"Bearbeiten", "Upload verwerfen"} for button in app.button)
    assert rows(db, Production)[0].description == "Old text"


def test_review_tabs_render_only_active_panel(db, monkeypatch) -> None:
    calls: list[str | None] = []
    for name in ("_import_tab", "_duplicates_tab"):
        monkeypatch.setattr(review_ui, name, lambda name=name: calls.append(name))
    monkeypatch.setattr(review_ui, "render_review_queue", lambda kind=None: calls.append(kind))
    monkeypatch.setattr(review_ui, "list_cases", lambda: pytest.fail("Badge must not load case payloads"))
    app = AppTest.from_string("from frontend.management.reconciliation import render\nrender()").run()
    assert not app.exception
    assert calls == ["production"]
    app.session_state["show_import_tab"] = True
    app.run()
    assert not app.exception
    assert calls == ["production", "_import_tab"]
    assert app.session_state["reconciliation_tab"] == "Theater-JSON hochladen"
    assert app.query_params["tab"] == "Theater-JSON hochladen"


def test_conflict_ui_adds_false_positive_upload_anyway(db, theatre) -> None:
    original = save(db, Production(name="Fallen", organization_id=theatre.id))[0]
    record = {**HAMLET, "title": "Mann kann auch in Höhe Fallen", "url": "https://theatre.example/p/hoehe-fallen"}
    assert upload(theatre, record)["review"] == [record["title"]]
    app = AppTest.from_file(str(REVIEW_APP)).run()
    assert not app.exception
    next(button for button in app.button if button.label == "Beide behalten").click().run()
    assert not app.exception
    assert {row.name for row in rows(db, Production)} == {"Fallen", record["title"]}
    assert rows(db, Production, Production.id == original.id)[0].description is None
    created = rows(db, Production, Production.name == record["title"])[0]
    assert created.description == HAMLET["description"]
    assert len(rows(db, ProductionMembership, ProductionMembership.production_id == created.id)) == 3
    assert rows(db, EntitySource, EntitySource.entity_id == created.id)
    assert app.tabs[0].label == "Produktionen (0)"
    assert upload(theatre, record)["unchanged"] == [record["title"]]
    assert len(rows(db, Production)) == 2


def test_upload_ui_updates_conflict_count_without_reload(db, theatre) -> None:
    save(db, Production(name="Hamlet", organization_id=theatre.id, description="Old text"))
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Theater-JSON hochladen"
    app.run()
    assert app.tabs[0].label == "Produktionen (0)"
    app.selectbox(key="upload_theatre").set_value(str(theatre.id))
    app.file_uploader[0].upload("20260607_productions.json", json.dumps([HAMLET]).encode(), "application/json")
    app.run()
    next(button for button in app.button if button.label == "Importieren").click().run()
    assert not app.exception
    assert app.tabs[0].label == "Produktionen (1)"
    assert any("Import für Staatstheater abgeschlossen" in element.value for element in app.success)


FULL_SCRAPE = "20260607_120000_000000_all-people-3c26446d1d4f_productions.json"


def test_scrape_scope_from_snapshot_filename() -> None:
    assert scrape_scope(FULL_SCRAPE) == "all"
    assert scrape_scope("20261105_161042_783216_limit-1-no-people-3c26446d1d4f_productions.json") == "limit-1"
    assert scrape_scope("20260607_productions.json") is None
    assert scrape_scope(None) is None


def test_theatre_status_reports_latest_upload_coverage_and_fields(db, theatre) -> None:
    existing_hamlet(db, theatre)  # linked to another source only
    save(db, Production(name="Ohne Quelle", organization_id=theatre.id))
    macbeth = {"title": "Macbeth", "url": "https://www.theatre.example/p/macbeth", "description": "Neu"}
    ingest_records(
        [HAMLET, macbeth],
        organization_id=theatre.id,
        source_name="theatre.example",
        actor_id="test",
        captured_at=CAPTURE,
        file_name=FULL_SCRAPE,
    )
    status = theatre_status(theatre.id, now=CAPTURE + dt.timedelta(days=10))
    latest = status["latest"]
    assert (latest["scope"], latest["total"], latest["merged"], latest["created"]) == ("all", 2, 1, 1)
    assert latest["data_date"] == CAPTURE
    assert latest["age_days"] == 10
    assert latest["source"] == "theatre.example"
    assert status["own_hosts"] == ["theatre.example"]  # no website stored: the scraped site counts
    assert (status["productions"], status["scraped"], status["own_website"]) == (3, 2, 2)
    assert status["fields"] == {"description": 2, "premiere": 1, "director": 1, "cast": 1, "text": 2}
    assert rows(db, ImportRun)[0].file_name == FULL_SCRAPE


def test_own_website_uses_stored_theatre_url(db, theatre) -> None:
    with Session(db) as session:
        stored = session.get(Organization, theatre.id)
        assert stored is not None
        stored.url = "https://www.other-site.example/"
        session.add(stored)
        session.commit()
    upload(theatre, HAMLET)
    status = theatre_status(theatre.id)
    assert status["own_hosts"] == ["other-site.example"]
    assert (status["scraped"], status["own_website"]) == (1, 0)


def test_overview_counts_theatres_with_recent_uploads(db, theatre) -> None:
    stale, never = save(db, Organization(name="Altes Theater"), Organization(name="Nie hochgeladen"))
    save(db, Production(name="Alt", organization_id=never.id))
    upload(theatre, HAMLET, captured_at=CAPTURE)
    upload(stale, {**HAMLET, "url": "https://old.example/p/hamlet"}, captured_at=CAPTURE - dt.timedelta(days=200))
    overview = scrape_overview(recent_days=90, now=CAPTURE + dt.timedelta(days=5))
    assert (overview["theatres"], overview["uploaded"], overview["recent"]) == (3, 2, 1)
    assert [row["theatre"] for row in overview["rows"]] == ["Altes Theater", "Staatstheater"]


def test_overview_uses_latest_data_date_without_loading_history(db, theatre) -> None:
    old, new = save(db, Source(name="Previous source"), Source(name="Current source"))
    save(
        db,
        ImportRun(organization_id=theatre.id, source_id=old.id, imported_at=CAPTURE, website="previous.example"),
        ImportRun(
            organization_id=theatre.id,
            source_id=new.id,
            imported_at=CAPTURE + dt.timedelta(days=1),
            website="current.example",
        ),
        ImportRun(
            organization_id=theatre.id,
            source_id=old.id,
            imported_at=CAPTURE + dt.timedelta(days=2),
            captured_at=CAPTURE - dt.timedelta(days=1),
            website="archive.theapolis.de",
        ),
    )
    now = CAPTURE + dt.timedelta(days=91)
    overview = scrape_overview(now=now)
    detail = theatre_status(theatre.id, now=now)
    assert (overview["theatres"], overview["uploaded"], overview["recent"]) == (1, 1, 1)
    (row,) = overview["rows"]
    assert row == {key: value for key, value in detail.items() if key != "runs"}
    assert row["latest"]["source"] == "Current source"
    assert not row["latest"]["captured_known"]
    assert row["own_hosts"] == ["current.example", "previous.example"]
    assert row["productions"] == row["scraped"] == row["own_website"] == 0
    assert [run["source"] for run in detail["runs"]] == ["Previous source", "Current source", "Previous source"]


def test_status_counts_distinct_productions_and_scoped_pending_conflicts(db, theatre) -> None:
    source, person, other = save(db, Source(name="Uploads"), Person(name="Player"), Organization(name="Other"))
    production, linked = save(
        db,
        Production(name="One", organization_id=theatre.id, description="\t\u2003\n"),
        Production(name="Two", organization_id=theatre.id, description=" Details "),
    )
    save(
        db,
        ImportRun(organization_id=theatre.id, source_id=source.id, website="example.org"),
        *(
            SourceRecord(
                source_id=source.id,
                entity_type=EntityType.PRODUCTION,
                entity_id=production.id,
                record_key=key,
                external_url="https://someone@WWW.Example.org:443/show",
            )
            for key in ("first", "second")
        ),
        EntitySource(
            source_id=source.id,
            entity_type=EntityType.PRODUCTION,
            entity_id=linked.id,
            external_url="//example.org/other",
        ),
        *(
            ProductionMembership(production_id=production.id, person_id=person.id, role_name=role)
            for role in ("\tREGIE\u2003", "director", "actor", "ACTOR")
        ),
        *(
            ReconciliationCase(
                key=key,
                entity_type=EntityType.PRODUCTION,
                operation=operation,
                status=status,
                context=context,
                reason="Conflict",
            )
            for key, operation, status, context in (
                ("scoped", OPERATION, "pending", {"organization_id": str(theatre.id)}),
                ("other", OPERATION, "pending", {"organization_id": str(other.id)}),
                ("approved", OPERATION, "approved", {"organization_id": str(theatre.id)}),
                ("other-operation", "different", "pending", {"organization_id": str(theatre.id)}),
                ("missing-context", OPERATION, "pending", {}),
            )
        ),
    )
    (row,) = scrape_overview()["rows"]
    assert (row["productions"], row["scraped"], row["own_website"], row["open_conflicts"]) == (2, 1, 2, 1)
    assert row["fields"] == {"description": 1, "premiere": 0, "director": 1, "cast": 1, "text": 0}


def test_upload_tab_shows_theatre_status_and_overview(db, theatre) -> None:
    upload(theatre, HAMLET, captured_at=dt.datetime.now(dt.UTC))
    app = AppTest.from_file(str(REVIEW_APP))
    app.session_state["reconciliation_tab"] = "Theater-JSON hochladen"
    app.run()
    app.selectbox(key="upload_theatre").set_value(str(theatre.id)).run()
    assert not app.exception
    markdown = " ".join(element.value for element in app.markdown)
    assert "**Staatstheater** · Stand" in markdown
    assert "Quelle theatre.example" in markdown
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["mit Upload-Quelle"] == "1 (100%)"
    assert metrics["Aktuell (≤ 90 Tage)"] == "1 (100%)"
