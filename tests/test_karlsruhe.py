import asyncio
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError

from backend.ingestion.configurable import ConfigurableScraper, ScraperConfig, load_config
from backend.ingestion.karlsruhe import DEPARTMENTS, parse_calendar, parse_programme
from backend.ingestion.staging import validate_records

BASE = "https://www.staatstheater-karlsruhe.de/"
HEADER = f'<base href="{BASE}"><p id="offcanvasNavbarLabel">Spielzeit 2026/27</p>'


def event(
    identifier: int,
    production: int,
    time: str = "19:30",
    notice: str = "",
    tag: str = "Oper",
    venue: str = "Insel Großes Haus",
) -> str:
    return (
        f'<div class="row row-divider" id="id{identifier}"><div>'
        f'<p class="sp_uhrzeit">19:00 Einführung</p><p class="sp_uhrzeit"><b>{time}</b></p>'
        f'<p class="sp_orte">{venue}</p><p>{tag}</p></div>'
        f'<div><h3 class="recife"><a href="programm/info/{production}/">Production</a></h3>'
        f'<p><span class="merkmal">{notice}</span></p></div></div>'
    )


def calendar(body: str, month: str = "Oktober", day: str = "Samstag, 3.10.") -> str:
    return HEADER + f'<main><h1>{month}</h1><div class="sticky-date"><h2>{day}</h2></div>{body}</main>'


def test_config_covers_all_karlsruhe_programme_departments() -> None:
    config = load_config("karlsruhe")
    departments = {urlsplit(url).path.split("/")[2] for url in config.listing.urls}
    assert config.adapter == "karlsruhe"
    assert departments == set(DEPARTMENTS)


def test_calendar_cancellations_changes_venues_and_excluded_departments() -> None:
    html = calendar(
        event(1, 1, "<s>19:30 - 22:00</s>", "Vorstellungsausfall")
        + event(2, 2, "<s>19:30</s>20:00 - ca. 22:00", "Vorstellungsänderung", venue="Insel Großes Haus")
        + event(3, 3, tag="Extras")
        + event(4, 4, tag="Kunst + Vermittlung")
        + event(5, 5, tag="Digitaltheater", venue="Externes Theater"),
    )
    records = {}
    parse_calendar(html, BASE, records, 2026, 10)
    assert set(records) == {BASE + f"programm/info/{number}/" for number in (1, 2, 5)}
    cancelled = records[BASE + "programm/info/1/"]
    assert cancelled["performance_dates"] == []
    assert cancelled["_events"] == [
        {
            "identifier": "id1",
            "start_date": "2026-10-03T19:30",
            "event_status": "EventCancelled",
            "description": "Vorstellungsausfall",
        }
    ]
    changed = records[BASE + "programm/info/2/"]
    assert changed["performance_dates"] == ["2026-10-03T20:00"]
    assert changed["performance_venues"] == {"2026-10-03T20:00": "Insel Großes Haus"}
    assert changed["_events"][0]["event_status"] == "EventRescheduled"
    assert changed["_events"][0]["previous_start_date"] == "2026-10-03T19:30"
    assert records[BASE + "programm/info/5/"]["performance_venues"] == {"2026-10-03T19:30": "Externes Theater"}


def test_calendar_year_rollover_date_only_and_unresolved_changes() -> None:
    records = {}
    html = calendar(
        event(1, 1).replace('<p class="sp_uhrzeit"><b>19:30</b></p>', ""),
        "Januar",
        "Freitag, 1.1.",
    )
    parse_calendar(html, BASE, records, 2026, 1)
    assert records[BASE + "programm/info/1/"]["performance_dates"] == ["2027-01-01"]
    with pytest.raises(ValueError, match="Missing current performance time"):
        parse_calendar(
            calendar(event(2, 2, "<s>19:30</s>", "Vorstellungsänderung")),
            BASE,
            {},
            2026,
            10,
        )
    with pytest.raises(ValueError, match="Spielzeit changed"):
        parse_calendar(html.replace("2026/27", "2027/28"), BASE, {}, 2026, 1)
    with pytest.raises(ValueError, match="Wrong calendar month"):
        parse_calendar(html, BASE, {}, 2026, 10)
    with pytest.raises(ValueError, match="Missing venue for performance"):
        parse_calendar(calendar(event(3, 3, venue="")), BASE, {}, 2026, 10)


def programme(premiere: int = 1, revival: int = 2) -> str:
    return (
        HEADER + '<main><h2>Premieren</h2><div class="divider"><p class="mb-2"><b>4.10.2026</b> Premiere</p>'
        f'<h3 class="recife"><a href="programm/info/{premiere}/">New production</a></h3></div>'
        '<h2>Wiederaufnahmen</h2><div class="divider"><p class="mb-2"><b>7.1.2027</b> Wiederaufnahme</p>'
        f'<h3 class="recife"><a href="programm/info/{revival}/">Old production</a></h3></div></main>'
    )


def test_programme_tags_multiple_departments_and_season_categories() -> None:
    records = {}
    for tag in ("Oper", "Ballett", "Schauspiel", "Junges Staatstheater", "Digitaltheater", "Gastspiel"):
        parse_programme(programme(), BASE, records, tag, 2026)
    assert records[BASE + "programm/info/1/"]["season_entries"] == [
        {"season_start_year": 2026, "kind": "premiere", "date": "2026-10-04"}
    ]
    assert records[BASE + "programm/info/2/"]["season_entries"] == [
        {"season_start_year": 2026, "kind": "revival", "date": "2027-01-07"}
    ]
    assert records[BASE + "programm/info/2/"]["tags"] == [
        "Oper",
        "Ballett",
        "Schauspiel",
        "Junges Staatstheater",
        "Digitaltheater",
        "Gastspiel",
    ]


def test_programme_department_classifies_cast_but_not_ensembles() -> None:
    scraper = ConfigurableScraper(load_config("karlsruhe"))
    url = BASE + "programm/info/1/"
    scraper._programme[url] = {"tags": ["Oper"]}
    html = (
        "<h1 class='h2'>Production</h1><h3 id='besetzung'></h3><div><table>"
        '<tr><th>Mit</th><td><a href="ensemble/id/1/">Soloist</a>, '
        '<a href="ensemble/id/2/">Badische Staatskapelle</a></td></tr>'
        "</table></div>"
    )
    record = scraper.parse_page(html, url, "production")
    assert [(member["name"], member["type"], member["role_name"]) for member in record["memberships"]] == [
        ("Soloist", "singer", ""),
        ("Badische Staatskapelle", "other", ""),
    ]


def test_credit_table_section_rows_without_a_name_cell_are_ignored() -> None:
    scraper = ConfigurableScraper(load_config("karlsruhe"))
    html = (
        "<h1 class='h2'>Production</h1><h3 id='besetzung'></h3><div><table>"
        '<tr><th>Mit</th><td><a href="ensemble/id/1/">First</a></td></tr>'
        '<tr><th colspan="2">Besetzung</th></tr>'
        '<tr><th></th><td><a href="ensemble/id/2/">Second</a></td></tr>'
        "</table></div>"
    )
    record = scraper.parse_page(html, BASE + "programm/info/1/", "production")
    assert [member["name"] for member in record["memberships"]] == ["First", "Second"]


def test_discovery_checks_all_months_even_with_production_limit(monkeypatch) -> None:
    config = load_config("karlsruhe").model_dump(mode="json")
    config["production"] = {"title": {"selector": "h1", "required": True}}
    config["credits"] = []
    config["listing"]["urls"] = [BASE + "programm/oper/"]
    scraper = ConfigurableScraper(ScraperConfig.model_validate(config))
    navigation = '<a href="spielplan/september/">September</a><a href="spielplan/januar/">Januar</a>'
    pages = {
        BASE + "spielplan/september/": navigation + calendar(event(1, 1), "September", "Dienstag, 1.9."),
        BASE + "spielplan/januar/": calendar(event(2, 1), "Januar", "Freitag, 1.1."),
        BASE + "spielplan/oktober/": calendar(event(3, 1)),
        BASE + "spielplan/november/": HEADER + "<main><h1>November</h1></main>",
        BASE + "spielplan/dezember/": HEADER + "<main><h1>Dezember</h1></main>",
        BASE + "programm/oper/": programme().replace("</main>", '<a href="programm/oper/more/">More</a></main>'),
        BASE + "programm/oper/more/": HEADER + "<main></main>",
        BASE + "programm/info/1/": "<h1>Production</h1>",
    }
    fetched = []

    async def fetch(session, url):  # ruff: ignore[unused-async]
        fetched.append(url)
        return pages[url]

    monkeypatch.setattr(scraper, "fetch", fetch)
    result = asyncio.run(scraper.scrape(limit=1, enrich_people=False))
    assert result[0]["performance_dates"] == [
        "2026-09-01T19:30",
        "2026-10-03T19:30",
        "2027-01-01T19:30",
    ]
    assert result[0]["performance_venues"] == {
        "2026-09-01T19:30": "Insel Großes Haus",
        "2026-10-03T19:30": "Insel Großes Haus",
        "2027-01-01T19:30": "Insel Großes Haus",
    }
    assert result[0]["schedule"]["covered_months"] == [
        "2026-09",
        "2026-10",
        "2026-11",
        "2026-12",
        "2027-01",
    ]
    assert BASE + "programm/oper/more/" in fetched


def test_staged_schedule_rejects_inconsistent_evidence() -> None:
    record = {
        "title": "Production",
        "url": BASE + "programm/info/1/",
        "performance_dates": ["2026-10-03T19:30"],
        "schedule": {
            "covered_months": ["2026-10"],
            "events": [{"identifier": "id1", "start_date": "2026-10-03T19:30", "event_status": "EventCancelled"}],
        },
    }
    with pytest.raises(ValidationError, match="must match active schedule"):
        validate_records([record])
    record["schedule"]["events"][0]["event_status"] = "EventRescheduled"
    with pytest.raises(ValidationError, match="previous_start_date is required"):
        validate_records([record])
    record["schedule"]["events"][0]["event_status"] = "EventScheduled"
    record["schedule"]["covered_months"] = ["2026-09"]
    with pytest.raises(ValidationError, match="outside schedule coverage"):
        validate_records([record])
    record["schedule"]["covered_months"] = ["2026-10"]
    with pytest.raises(ValidationError, match="multiple production owners"):
        validate_records([record, {**record, "url": BASE + "programm/info/2/"}])
