import asyncio
import datetime as dt
import json
from unittest.mock import AsyncMock

import aiohttp
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from backend.ingestion import theaterkompass
from backend.models import Critique, Organization, ReconciliationCase, Source, Venue


def _org_detail_html() -> str:
    return """
    <html><body>
      <h1>Kleine Bühne</h1>
      <div class="prose"><p>Freies Theater in Mayen.</p></div>
      <p><strong>Typ:</strong> Freies Theater</p>
      <p><strong>Gegründet:</strong> 1982</p>
      <p><strong>Rechtsform:</strong> e.V.</p>
      <p><strong>Website:</strong> https://kleine-buehne.example</p>
      <a href="https://kleine-buehne.example/start">Website</a>
      <h2>Adressen</h2>
      <div>Stehbach 31<br>56727 Mayen<br>DE</div>
      <h3>Großer Saal</h3>
      <p>Gesamtkapazität: 250</p>
      <h2>Personen</h2>
      <div>
        <div><strong>Dr. Maria Muster</strong><span>Intendanz</span></div>
        <div><strong>Max Beispiel</strong><a href="/p/2">Regie</a></div>
      </div>
    </body></html>
    """


def _critique_list_html(items: list[tuple[str, str, str | None, str | None]]) -> str:
    cards = []
    for href, title, author, date in items:
        author_html = f'<a href="/suche?q=author:{author}">{author}</a>' if author else ""
        date_html = f'<time datetime="{date}">{date}</time>' if date else ""
        cards.append(
            f'<article data-href="{href}"><h3><a href="{href}">{title}</a></h3>{author_html}{date_html}</article>'
        )
    return "<html><body>" + "".join(cards) + "</body></html>"


def test_organization_feed_deduplicates_and_maps_fields():
    raw = json.dumps(
        [
            {"uid": 702, "name": "Kleine Bühne"},
            {
                "uid": 702,
                "name": "Kleine Bühne",
                "displayName": "Kleine Bühne",
                "slug": "702",
                "type": "Freies Theater",
                "foundedYear": 1982,
                "dissolvedYear": 2020,
                "lat": 50.3275,
                "lng": 7.2285,
                "address": {"street": "Stehbach 31", "zip": "56727", "city": "Mayen", "country": "DE"},
                "venues": ["Kleine Bühne im Alten Arresthaus"],
            },
        ]
    )
    stubs = theaterkompass.parse_organization_feed(raw)
    assert len(stubs) == 1
    stub = stubs[0]
    assert stub["external_id"] == "702"
    assert stub["source_url"] == "https://theaterkompass.de/theaterverzeichnisse/organisation/702"
    assert stub["founded"] == "1982"
    assert stub["closed"] == "2020"
    assert stub["venues"] == {"Kleine Bühne im Alten Arresthaus": None}


def test_organization_detail_merges_and_validates_current_model():
    stubs = theaterkompass.parse_organization_feed(
        json.dumps(
            [
                {
                    "uid": 702,
                    "name": "Kleine Bühne",
                    "foundedYear": 1982,
                    "lat": 50.3275,
                    "lng": 7.2285,
                    "address": {"country": "DE"},
                    "venues": ["Studio"],
                }
            ]
        )
    )
    org = theaterkompass.parse_organization_detail(_org_detail_html(), stubs[0])
    assert org.external_id == "702"
    assert org.source_url == "https://theaterkompass.de/theaterverzeichnisse/organisation/702"
    assert org.url == "https://kleine-buehne.example/start"
    assert org.street_address == "Stehbach 31"
    assert org.postal_code == "56727"
    assert org.address_locality == "Mayen"
    assert org.address_country == "Deutschland"
    assert org.founded == dt.datetime(1982, 1, 1, 0, 0)
    assert org.founded_precision == "year"
    assert org.venues == {"Studio": None, "Großer Saal": 250}
    assert org.source_metadata["rechtsform"] == "e.V."
    assert [(m.name, m.role_name, m.type) for m in org.memberships] == [
        ("Maria Muster", "Intendanz", "other"),
        ("Max Beispiel", "Regie", "director"),
    ]


def test_organization_detail_falls_back_when_html_missing():
    stubs = theaterkompass.parse_organization_feed(
        json.dumps([{"uid": 8, "name": "Theater im Heizhaus", "address": {"city": "Berlin", "country": "DE"}}])
    )
    org = theaterkompass.parse_organization_detail(None, stubs[0])
    assert org.name == "Theater im Heizhaus"
    assert org.address_locality == "Berlin"
    assert org.address_country == "Deutschland"
    assert org.url is None


def test_critique_list_and_detail_parsing():
    html = _critique_list_html([("/beitraege/stueck-62346", "Stück", "Alexander Walther", "2026-03-23")])
    items = theaterkompass.parse_critique_list(html)
    assert len(items) == 1
    assert items[0]["external_id"] == "62346"
    assert items[0]["url"] == "https://theaterkompass.de/beitraege/stueck-62346"

    critique = theaterkompass.parse_critique_detail("<article><h1>Stück</h1><p>Kritiktext.</p></article>", items[0])
    assert critique.external_id == "62346"
    assert critique.authors == ["Alexander Walther"]
    assert critique.published_at == dt.datetime(2026, 3, 23, 0, 0, tzinfo=dt.UTC)
    assert "Kritiktext." in critique.body

    with pytest.raises(ValueError, match="no text"):
        theaterkompass.parse_critique_detail("<article></article>", items[0])


def test_download_orgs_and_critiques_stops_on_repeated_page_and_404(tmp_path, monkeypatch):
    feed_json = json.dumps(
        [
            {"uid": 1, "name": "Haus Eins", "address": {"city": "Berlin", "country": "DE"}},
            {"uid": 2, "name": "Haus Zwei", "address": {"city": "Wien", "country": "AT"}},
        ]
    )
    page1 = _critique_list_html([("/beitraege/kritik-101", "Kritik 1", "Autor A", "2026-05-01")])

    def fake_fetch(_session, url):
        if url == theaterkompass.ORG_FEED_URL:
            return feed_json
        if url.endswith("/organisation/1"):
            return _org_detail_html()
        if url.endswith("/organisation/2"):
            raise aiohttp.ClientResponseError(None, (), status=404)  # type: ignore[arg-type]
        if url == theaterkompass.CRITIQUES_LIST_URL:
            return page1
        if url == f"{theaterkompass.CRITIQUES_LIST_URL}/2":
            return page1
        if url.endswith("/kritik-101"):
            return "<article><p>Volltext der Kritik.</p></article>"
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(theaterkompass._Fetcher, "fetch", AsyncMock(side_effect=fake_fetch))
    outputs = asyncio.run(theaterkompass.download(tmp_path, concurrency=2))

    orgs = json.loads(outputs["organizations"].read_text(encoding="utf-8"))
    assert [o["external_id"] for o in orgs] == ["1", "2"]
    assert orgs[0]["url"] == "https://kleine-buehne.example/start"
    assert orgs[1]["address_country"] == "Österreich"

    critiques = json.loads(outputs["critiques"].read_text(encoding="utf-8"))
    assert len(critiques) == 1
    assert critiques[0]["external_id"] == "101"
    assert critiques[0]["body"] == "Volltext der Kritik."


@pytest.mark.parametrize("dataset", ["organizations", "critiques"])
@pytest.mark.parametrize("failure", ["timeout", "504"])
def test_download_resumes_successes_and_continues_after_slow_page(tmp_path, monkeypatch, dataset, failure):
    requested = []
    failing = True

    def fake_fetch(_session, url):
        if url == theaterkompass.ORG_FEED_URL:
            return json.dumps([{"uid": identity, "name": f"Haus {identity}"} for identity in (1, 2, 3)])
        if url == theaterkompass.CRITIQUES_LIST_URL:
            return _critique_list_html(
                [(f"/beitraege/kritik-{identity}", f"Kritik {identity}", None, None) for identity in (1, 2, 3)]
            )
        if url == f"{theaterkompass.CRITIQUES_LIST_URL}/2":
            raise aiohttp.ClientResponseError(None, (), status=404)  # type: ignore[arg-type]
        identity = url[-1]
        requested.append(identity)
        if identity == "2" and failing:
            if failure == "timeout":
                raise TimeoutError("slow page")
            raise aiohttp.ClientResponseError(None, (), status=504)  # type: ignore[arg-type]
        return "<article><p>Kritiktext.</p></article>" if dataset == "critiques" else _org_detail_html()

    monkeypatch.setattr(theaterkompass._Fetcher, "fetch", AsyncMock(side_effect=fake_fetch))
    with pytest.raises(aiohttp.ClientError, match=f"1 {dataset} downloads failed"):
        asyncio.run(theaterkompass.download(tmp_path, datasets=[dataset], concurrency=1))
    assert requested == ["1", "2", "3"]
    assert not list(tmp_path.glob(f"*_{dataset}.json"))

    failing = False
    outputs = asyncio.run(theaterkompass.download(tmp_path, datasets=[dataset], concurrency=1))
    assert requested == ["1", "2", "3", "2"]
    records = json.loads(outputs[dataset].read_text())
    assert [record["external_id"] for record in records] == ["1", "2", "3"]
    asyncio.run(theaterkompass.download(tmp_path, datasets=[dataset], limit=1, concurrency=1))
    asyncio.run(theaterkompass.download(tmp_path, datasets=[dataset], concurrency=1))
    assert requested == ["1", "2", "3", "2"]


def test_download_reuses_organizations_from_older_snapshots(tmp_path, monkeypatch):
    records = [
        theaterkompass.parse_organization_detail(None, stub).model_dump(mode="json")
        for stub in theaterkompass.parse_organization_feed(
            json.dumps([{"uid": identity, "name": f"Haus {identity}"} for identity in (1, 2)])
        )
    ]
    (tmp_path / "20260101_organizations.json").write_text(json.dumps(records))
    (tmp_path / "20260102_organizations.json").write_text(json.dumps(records[:1]))

    def fake_fetch(_session, url):
        if url == theaterkompass.ORG_FEED_URL:
            return json.dumps([{"uid": identity, "name": f"Haus {identity}"} for identity in (1, 2, 3)])
        assert url.endswith("/organisation/3")
        return _org_detail_html()

    fetch = AsyncMock(side_effect=fake_fetch)
    monkeypatch.setattr(theaterkompass._Fetcher, "fetch", fetch)
    outputs = asyncio.run(theaterkompass.download(tmp_path, datasets=["organizations"]))
    assert fetch.await_count == 2
    assert len(json.loads(outputs["organizations"].read_text())) == 3


def test_download_keeps_completed_details_on_cancellation(tmp_path, monkeypatch):
    requested = []
    interrupted = True

    def fake_fetch(_session, url):
        if url == theaterkompass.ORG_FEED_URL:
            return json.dumps([{"uid": identity, "name": f"Haus {identity}"} for identity in (1, 2)])
        identity = url[-1]
        requested.append(identity)
        if identity == "2" and interrupted:
            raise asyncio.CancelledError
        return _org_detail_html()

    monkeypatch.setattr(theaterkompass._Fetcher, "fetch", AsyncMock(side_effect=fake_fetch))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(theaterkompass.download(tmp_path, datasets=["organizations"], concurrency=1))
    interrupted = False
    asyncio.run(theaterkompass.download(tmp_path, datasets=["organizations"], concurrency=1))
    assert requested == ["1", "2", "2"]


def test_ingest_organizations_creates_fills_blanks_and_queues_conflicts_and_ambiguities():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    existing = Organization(
        name="Schauspielhaus",
        address_locality="Berlin",
        type="Staatstheater",
        venues={"Großes Haus": 500},
    )
    ambiguous_a = Organization(name="Kleines Theater", address_locality="München")
    ambiguous_b = Organization(name="Kleines Theater", address_locality="München")

    records = [
        theaterkompass.StagedOrganization.model_validate(
            {
                "external_id": "10",
                "source_url": "https://theaterkompass.de/theaterverzeichnisse/organisation/10",
                "name": "Schauspielhaus",
                "type": "Privattheater",  # conflicts with Staatstheater -> queued, not overwritten
                "address_locality": "Berlin",
                "postal_code": "10117",  # blank -> filled
                "venues": {"Großes Haus": 500, "Studio": 120},  # Studio added
            }
        ),
        theaterkompass.StagedOrganization.model_validate(
            {
                "external_id": "11",
                "source_url": "https://theaterkompass.de/theaterverzeichnisse/organisation/11",
                "name": "Neues Theater",
                "address_locality": "Karlsruhe",
                "address_country": "Deutschland",
            }
        ),
        theaterkompass.StagedOrganization.model_validate(
            {
                "external_id": "12",
                "source_url": "https://theaterkompass.de/theaterverzeichnisse/organisation/12",
                "name": "Kleines Theater",
                "address_locality": "München",
            }
        ),
    ]

    with Session(engine) as session:
        session.add_all([existing, ambiguous_a, ambiguous_b])
        session.commit()

        counts = theaterkompass.ingest_organizations(session, records)
        session.commit()
        assert counts == {"created": 1, "updated": 1, "unchanged": 0, "conflicts": 1, "queued": 1}

        refreshed = session.get(Organization, existing.id)
        assert refreshed is not None
        assert refreshed.type == "Staatstheater"
        assert refreshed.postal_code == "10117"
        assert refreshed.venues == {"Großes Haus": 500, "Studio": 120}
        venues = session.exec(select(Venue).where(Venue.organization_id == existing.id).order_by(Venue.name)).all()
        assert [(venue.name, venue.capacity, venue.address_locality) for venue in venues] == [
            ("Großes Haus", 500, None),
            ("Studio", 120, None),
        ]

        cases = session.exec(select(ReconciliationCase)).all()
        assert {case.reason for case in cases} == {"Theaterkompass Konflikt", "Theaterkompass Mehrdeutig"}

        # Re-import is idempotent
        second = theaterkompass.ingest_organizations(session, records)
        session.commit()
        assert second == {"created": 0, "updated": 0, "unchanged": 2, "conflicts": 1, "queued": 1}
        assert len(session.exec(select(Venue)).all()) == 2
        assert len(session.exec(select(ReconciliationCase)).all()) == 2
    engine.dispose()


def test_venue_import_keeps_editorial_capacity_and_queues_conflict():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    record = theaterkompass.StagedOrganization.model_validate(
        {
            "external_id": "10",
            "source_url": "https://theaterkompass.de/theaterverzeichnisse/organisation/10",
            "name": "Theater",
            "venues": {"Saal": 100},
        }
    )
    with Session(engine) as session:
        theaterkompass.ingest_organizations(session, [record])
        session.commit()
        venue = session.exec(select(Venue)).one()
        venue.capacity = 200
        session.add(venue)
        session.commit()
        updated = record.model_copy(update={"venues": {"Saal": 100, "Studio": 50}})
        result = theaterkompass.ingest_organizations(session, [updated])
        session.commit()
        assert result["conflicts"] == 1
        assert [(venue.name, venue.capacity) for venue in session.exec(select(Venue).order_by(Venue.name))] == [
            ("Saal", 200),
            ("Studio", 50),
        ]
    engine.dispose()


def test_ingest_critiques_is_idempotent_preserves_review_and_skips_missing_date():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    now = dt.datetime(2026, 6, 5, 12, 0, tzinfo=dt.UTC)
    dated = theaterkompass.StagedCritique.model_validate(
        {
            "external_id": "62346",
            "url": "https://theaterkompass.de/beitraege/stueck-62346",
            "title": "Stück",
            "authors": ["Alexander Walther"],
            "published_at": "2026-03-23T00:00:00Z",
            "downloaded_at": now,
            "body": "Erster Text.",
        }
    )
    undated = theaterkompass.StagedCritique.model_validate(
        {
            "external_id": "62347",
            "url": "https://theaterkompass.de/beitraege/ohne-datum-62347",
            "title": "Ohne Datum",
            "downloaded_at": now,
            "body": "Text ohne Datum.",
        }
    )
    with Session(engine) as session:
        counts = theaterkompass.ingest_critiques(session, [dated, undated])
        session.commit()
        assert counts == {"created": 1, "updated": 0, "skipped": 1}
        critique = session.exec(select(Critique)).one()
        assert critique.is_review is None
        critique.is_review = True
        session.add(critique)
        session.commit()

        updated_record = dated.model_copy(update={"body": "Geänderter Text."})
        counts2 = theaterkompass.ingest_critiques(session, [updated_record])
        session.commit()
        assert counts2 == {"created": 0, "updated": 1, "skipped": 0}
        refreshed = session.exec(select(Critique)).one()
        assert refreshed.is_review is True
        assert refreshed.body == "Geänderter Text."
        assert session.exec(select(Source)).one().name == "theaterkompass.de"
    engine.dispose()
