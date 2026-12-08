import asyncio
import datetime as dt
import json
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from backend import user_management
from backend.ingestion import theatertexte
from backend.ingestion.theatertexte import import_works, parse_detail, parse_listing, parse_performance
from backend.models import (
    EntityType,
    LineageRelation,
    Organization,
    Person,
    Production,
    ProductionMembership,
    ReconciliationCase,
    SourceRecord,
    Text,
    TextContribution,
    TextLineage,
)
from backend.reconciliation import _preview, approve_case_in_session

URL = "https://www.theatertexte.de/nav/2/2/3/werk?verlag_id=example&wid=42"

HTML = """
<div id="linkespalte">
  <i>Beispiel, Ada</i>
  <p><span style="font-size:22px">Ein Stück</span><span>(The Play)</span></p>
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
    assert work.text.original_title == "The Play"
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


def test_detail_extracts_original_title_and_adapter_credits() -> None:
    html = HTML.replace(
        "Test, Berta<br>",
        "Test, Berta<br><b>Bearbeiter:in(nen):</b> Zadek, Peter / Greiffenhagen, Gottfried<br>",
    )
    work = parse_detail(html, URL)
    assert work.text.original_title == "The Play"
    assert work.text.adapters == ["Peter Zadek", "Gottfried Greiffenhagen"]
    assert work.text.translators == ["Berta Test"]


def test_hamlet_import_creates_original_and_separate_adaptation_and_translation() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        first_html = (
            HTML.replace("Beispiel, Ada", "Shakespeare, William")
            .replace("Ein Stück", "Hamlet")
            .replace("The Play", "Hamlet")
            .replace("Test, Berta", "Schlegel, A.W. / Eschenburg, J.J.")
            .replace(
                "Eschenburg, J.J.<br>",
                "Eschenburg, J.J.<br><b>Bearbeiter:in(nen):</b> Zadek, Peter / Greiffenhagen, Gottfried<br>",
            )
        )
        second_html = (
            HTML.replace("Beispiel, Ada", "Shakespeare, William")
            .replace("Ein Stück", "Hamlet")
            .replace("The Play", "Hamlet")
            .replace("Test, Berta", "Schöltke, Bettina / Hartmann, Matthias")
            .replace("publisher.example/works/42", "publisher.example/works/43")
        )
        first = parse_detail(first_html, URL)
        second = parse_detail(second_html, URL.replace("wid=42", "wid=43"))
        import_works(session, [first, second])
        texts = session.exec(select(Text)).all()
        edges = session.exec(select(TextLineage)).all()
        assert len(texts) == 3 and len(edges) == 2
        assert {edge.relation for edge in edges} == {LineageRelation.ADAPTATION, LineageRelation.TRANSLATION}
        assert len({edge.source_text_id for edge in edges}) == 1
        people = {person.id: person.name for person in session.exec(select(Person))}
        credits = session.exec(select(TextContribution)).all()
        root_id = edges[0].source_text_id
        assert [(people[c.person_id], c.role) for c in credits if c.text_id == root_id] == [
            ("William Shakespeare", "author")
        ]
        adaptation_id = next(edge.derived_text_id for edge in edges if edge.relation == LineageRelation.ADAPTATION)
        assert {(people[c.person_id], c.role) for c in credits if c.text_id == adaptation_id} == {
            ("A.W. Schlegel", "translator"),
            ("J.J. Eschenburg", "translator"),
            ("Peter Zadek", "adapter"),
            ("Gottfried Greiffenhagen", "adapter"),
        }
        import_works(session, [first, second])
        assert len(session.exec(select(TextLineage)).all()) == 2
        assert len(session.exec(select(Text)).all()) == 3
    engine.dispose()


def test_missing_original_or_different_title_requires_review() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        missing = parse_detail(HTML.replace("<span>(The Play)</span>", ""), URL)
        import_works(session, [missing])
        assert not session.exec(select(Text)).all()
        assert session.exec(select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.TEXT)).one()
    with Session(engine) as session:
        root = Text(title="Hamlet", languages=["en"])
        author = Person(name="William Shakespeare")
        session.add_all([root, author])
        session.flush()
        session.add(TextContribution(text_id=root.id, person_id=author.id, role="author"))
        work = parse_detail(
            HTML.replace("Beispiel, Ada", "Shakespeare, William")
            .replace("Ein Stück", "Die Tragödie von Hamlet")
            .replace("The Play", "The Tragedy of Hamlet, Prince of Denmark"),
            URL.replace("wid=42", "wid=44"),
        )
        import_works(session, [work])
        case = session.exec(select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.TEXT)).one()
        assert str(root.id) in case.context["candidate_ids"]
        assert "abweichendem Titel" in case.reason
        assert len(session.exec(select(Text)).all()) == 1
    engine.dispose()


def test_missing_original_does_not_match_same_title_by_different_author() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        root, author = Text(title="Ein Stück"), Person(name="Another Author")
        session.add_all([root, author])
        session.flush()
        session.add(TextContribution(text_id=root.id, person_id=author.id, role="author"))
        work = parse_detail(HTML.replace("<span>(The Play)</span>", ""), URL)
        import_works(session, [work])
        case = session.exec(select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.TEXT)).one()
        assert "Originaltitel fehlt" in case.reason
        assert len(session.exec(select(Text)).all()) == 1
        assert not session.exec(select(TextLineage)).all()
    engine.dispose()


def test_description_based_coauthor_roles_require_review() -> None:
    html = (
        HTML.replace("Beispiel, Ada", "Shakespeare, William / Zaimoglu, Feridun / Senkel, Günter")
        .replace("Übersetzer:in(nen):", "Angabe:")
        .replace("Beschreibung des Stücks", "Zaimoglu und Senkel haben Hamlet neu übersetzt und bearbeitet.")
    )
    work = parse_detail(html, URL)
    assert work.text.authors == ["William Shakespeare", "Feridun Zaimoglu", "Günter Senkel"]
    assert not work.text.translators and not work.text.adapters
    assert work.text.review_reason


def test_distinct_ambiguous_publisher_records_keep_separate_review_keys() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        root, author = Text(title="Hamlet"), Person(name="William Shakespeare")
        session.add_all([root, author])
        session.flush()
        session.add(TextContribution(text_id=root.id, person_id=author.id, role="author"))
        html = (
            HTML.replace("Beispiel, Ada", "Shakespeare, William")
            .replace("Ein Stück", "Die Tragödie von Hamlet")
            .replace("The Play", "The Tragedy of Hamlet, Prince of Denmark")
        )
        first = parse_detail(html, URL)
        second = parse_detail(html, URL.replace("wid=42", "wid=43"))
        import_works(session, [first, second])
        import_works(session, [first, second])
        cases = session.exec(select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.TEXT)).all()
        assert len(cases) == 2 and len({case.key for case in cases}) == 2
        assert all(str(root.id) in case.context["candidate_ids"] for case in cases)
    engine.dispose()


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


def test_import_skips_invalid_title_without_misaligning_performances(caplog, capsys) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    good = parse_detail(HTML, URL)
    bad = parse_detail(
        HTML.replace("Ein Stück", "---").replace("The Play", "Orphan original"),
        URL.replace("wid=42", "wid=43"),
    )
    with Session(engine) as session:
        assert import_works(session, [bad, good]) == (1, 2)
        session.commit()
        assert "Orphan original" not in {text.title for text in session.exec(select(Text))}
        productions = session.exec(
            select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.PRODUCTION)
        ).all()
        assert len(productions) == 2
        assert all(case.context["evidence_url"] == URL for case in productions)
    assert bad.text.url in caplog.text
    assert "Text title must not be empty" in caplog.text
    stderr = capsys.readouterr().err
    assert "Theatertexte import" in stderr and "Theatertexte performances" in stderr
    engine.dispose()


def test_import_cli_skips_invalid_snapshot_and_reports_counts(tmp_path, monkeypatch, caplog, capsys) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "init_db", lambda: None)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    works = tmp_path / "works"
    works.mkdir()
    work = parse_detail(HTML, URL)
    (works / "good.json").write_text(work.model_dump_json(), encoding="utf-8")
    (works / "bad.json").write_text('{"text": {"title": ""}}', encoding="utf-8")
    theatertexte.main(["import", "--directory", str(tmp_path)])
    output = capsys.readouterr()
    assert "Theatertexte snapshots" in output.err
    assert "Imported 1 texts; queued 2 performance proposals; skipped 1 works" in output.out
    assert str(works / "bad.json") in caplog.text
    with Session(engine) as session:
        assert len(session.exec(select(Text)).all()) == 2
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
