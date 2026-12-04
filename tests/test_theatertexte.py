import asyncio
import datetime as dt
import json
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from backend.ingestion import theatertexte
from backend.ingestion.theatertexte import import_works, parse_detail, parse_listing, parse_performance
from backend.models import EntityType, Organization, Production, ProductionMembership, ReconciliationCase, SourceRecord
from backend.reconciliation import _preview, approve_case_in_session

URL = "https://www.theatertexte.de/nav/2/2/3/werk?verlag_id=example&wid=42"

HTML = """
<div id="linkespalte">
  <i>Beispiel, Ada</i>
  <p><span style="font-size:22px">Ein Stück</span></p>
  <p><b>Originalsprache:</b> Englisch<br>
     <b>Übersetzer:in(nen):</b> Test, Berta<br></p>
  <p><b>Aufführungsgeschichte: </b><br>
    UA: 11.03.1972, Beispieltheater, R: Bernd Test<br>
    SEA: Stadttheater Beispiel, 22.04.1972<br>Regie: Ada Test<br></p>
</div>
<div id="hauptspalte">
  <div>Beschreibung des Stücks</div>
  <p><a href="https://publisher.example/works/42">Werk auf Homepage des Verlags</a></p>
  <p>Wenn Sie sich als Nutzer registrieren</p>
  <p><b>Vertrieb:</b></p><!-- comment -->
  Beispiel Verlag<br>Beispielstraße 15<br>Telefon: 123<br>
  <a href="mailto:contact@example.com">contact@example.com</a>
  <div>Bezugsbedingungen des Verlags</div>
</div>
"""


def test_detail_extracts_work_and_history_without_publisher_contact_or_registration() -> None:
    work = parse_detail(HTML, URL + "&ebex3=3")
    assert work.text.url == URL
    assert work.text.authors == ["Ada Beispiel"]
    assert work.text.translators == ["Berta Test"]
    assert work.text.original_language == "en"
    assert work.publisher == "Beispiel Verlag"
    assert work.publisher_url == "https://publisher.example/works/42"
    assert parse_performance(work.performance_history[0]) == {
        "premiere": "1972-03-11",
        "organization": "Beispieltheater",
        "director": "Bernd Test",
    }
    data = work.model_dump_json()
    assert all(value not in data for value in ("Nutzer registrieren", "Beispielstraße", "Telefon", "Bezugsbedingungen"))
    assert parse_performance("UA: Beispieltheater, 11.03.1972. R: Bernd Test") == {
        "premiere": "1972-03-11",
        "organization": "Beispieltheater",
        "director": "Bernd Test",
    }
    with pytest.raises(ValueError, match="Unexpected publisher or registration content"):
        parse_detail(HTML.replace("Beschreibung des Stücks", "Nutzer registrieren"), URL)


def test_listing_count_and_identity_validation() -> None:
    listing = (
        '<span>2</span> Neueintr <a href="/nav/2/2/3/werk?wid=42&verlag_id=example"></a>'
        '<a href="/nav/2/2/3/werk?verlag_id=example&wid=42&ebex3=3"></a>'
    )
    assert parse_listing(listing) == [URL]
    with pytest.raises(ValueError, match="count mismatch"):
        parse_listing(listing.replace("<span>2</span>", "<span>3</span>"))
    with pytest.raises(ValueError, match="Invalid theatertexte work URL"):
        parse_listing('<span>1</span> Neueintr <a href="https://other.example/werk?wid=42"></a>')


def test_performance_import_queues_separate_reviewable_productions_and_credits() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        organization = Organization(name="Beispieltheater")
        session.add(organization)
        session.flush()
        work = parse_detail(HTML, URL)
        assert import_works(session, [work]) == (1, 2)
        assert import_works(session, [work]) == (1, 2)
        productions = session.exec(
            select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.PRODUCTION)
        ).all()
        assert len(productions) == 2
        first = next(case for case in productions if case.incoming["premiere"].startswith("1972-03-11"))
        second = next(case for case in productions if case.incoming["premiere"].startswith("1972-04-22"))
        assert first.incoming["organization_id"] == str(organization.id)
        assert first.context["directors"] == ["Bernd Test"]
        assert second.context["directors"] == ["Ada Test"]
        director = session.get(ReconciliationCase, uuid.UUID(first.context["credits"][0]["case_id"]))
        assert director is not None and director.incoming["name"] == "Bernd Test"
        assert first.context["credits"][0]["role"] == "director"
        assert first.context["external_url"] is None
        assert len(session.exec(select(SourceRecord)).all()) == 2
        for case in productions:
            for dependency in case.context.get("dependencies", []):
                related = session.get(ReconciliationCase, uuid.UUID(dependency["case_id"]))
                assert related is not None
                preview = _preview(session, related, None)
                approve_case_in_session(
                    session, related.id, revision=preview["revision"], actor_id="test", allow_create=True
                )
            person = session.get(ReconciliationCase, uuid.UUID(case.context["credits"][0]["case_id"]))
            assert person is not None
            preview = _preview(session, person, None)
            approve_case_in_session(
                session, person.id, revision=preview["revision"], actor_id="test", allow_create=True
            )
            preview = _preview(session, case, None)
            approve_case_in_session(session, case.id, revision=preview["revision"], actor_id="test", allow_create=True)
        assert len(session.exec(select(Production)).all()) == 2
        assert len(session.exec(select(ProductionMembership)).all()) == 2
    engine.dispose()


def test_archive_download_is_resumable_and_checks_completeness(tmp_path, monkeypatch) -> None:
    class FakeFetcher:
        def __init__(self) -> None:
            self.urls = [URL]
            self.details = []

        async def fetch(self, session, url):
            if "/werk?" in url:
                self.details.append(url)
                return HTML
            links = "".join(f'<a href="{link}"></a>' for link in self.urls)
            return f"<span>{len(self.urls)}</span> Neueintr {links}"

    fetcher = FakeFetcher()
    monkeypatch.setattr(theatertexte, "FETCHER", fetcher)

    monkeypatch.setattr(theatertexte, "_catalogue_count", AsyncMock(side_effect=lambda session: len(fetcher.urls)))
    assert asyncio.run(theatertexte.download(tmp_path)) == 1
    assert fetcher.details == [URL]
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["complete"] is True
    assert manifest["last_success"] == dt.date.today().isoformat()
    fetcher.urls.append(URL.replace("wid=42", "wid=43"))
    assert asyncio.run(theatertexte.download(tmp_path)) == 2
    assert fetcher.details == [URL, fetcher.urls[1]]


def test_archive_mismatch_does_not_publish_baseline(tmp_path, monkeypatch) -> None:
    class FakeFetcher:
        async def fetch(self, session, url):
            return f'<span>1</span> Neueintr <a href="{URL}"></a>'

    monkeypatch.setattr(theatertexte, "FETCHER", FakeFetcher())
    monkeypatch.setattr(theatertexte, "_catalogue_count", AsyncMock(return_value=2))
    with pytest.raises(ValueError, match="catalogue search reports 2"):
        asyncio.run(theatertexte.download(tmp_path))
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["complete"] is False
    assert manifest.get("last_success") is None
