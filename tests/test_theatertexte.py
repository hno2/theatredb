import asyncio
import datetime as dt
import json
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from backend import user_management
from backend.ingestion import theatertexte
from backend.ingestion.publishers import ingest_text_metadata, save_publisher_observation
from backend.ingestion.staging import StagedText
from backend.ingestion.theatertexte import import_works, parse_detail, parse_listing, parse_performance
from backend.models import (
    EntitySource,
    EntityType,
    LineageRelation,
    Organization,
    Person,
    Production,
    ProductionMembership,
    ProductionTag,
    ReconciliationCase,
    Source,
    SourceRecord,
    Text,
    TextContribution,
    TextLineage,
)
from backend.reconciliation import _preview, approve_case_in_session
from backend.taxonomy import sync_vocabulary
from backend.texts import resolve_text_case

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
        "tags": ["UA"],
    }
    data = work.model_dump_json()
    assert all(value not in data for value in ("Nutzer registrieren", "Beispielstraße", "Telefon", "Bezugsbedingungen"))
    assert parse_performance("UA: Beispieltheater, 11.03.1972. R: Bernd Test") == {
        "premiere": "1972-03-11",
        "organization": "Beispieltheater",
        "director": "Bernd Test",
        "tags": ["UA"],
    }
    with pytest.raises(ValueError, match="Unexpected publisher or registration content"):
        parse_detail(HTML.replace("Beschreibung des Stücks", "Nutzer registrieren"), URL)


@pytest.mark.parametrize(
    ("line", "organization", "director", "tag", "city"),
    [
        (
            "UA: UA: Städtische Bühnen Karl-Marx-Stadt (Chemnitz) 17.11.1956 Regie: Benno Besson",
            "Städtische Bühnen Karl-Marx-Stadt (Chemnitz)",
            "Benno Besson",
            "UA",
            None,
        ),
        (
            "DSE: DSE:   Burgtheater (Akademietheater) Wien 17.11.1956",
            "Burgtheater (Akademietheater) Wien",
            None,
            "DSE",
            None,
        ),
        (
            "U: 17.11.1956 Neues Theater Hannover (Regie: Benno Besson)",
            "Neues Theater Hannover",
            "Benno Besson",
            "UA",
            None,
        ),
        ("UA: 17.11.1956 Wien, Akademietheater", "Akademietheater", None, "UA", "Wien"),
        (
            "UA: U: 17.11.1956 Stockholms Stadsteater (R: Benno Besson)",
            "Stockholms Stadsteater",
            "Benno Besson",
            "UA",
            None,
        ),
    ],
)
def test_performance_separates_premiere_type_direction_and_city(line, organization, director, tag, city) -> None:
    parsed = parse_performance(line)
    assert parsed is not None
    assert parsed["premiere"] == "1956-11-17"
    assert parsed["organization"] == organization
    assert parsed["director"] == director
    assert parsed["tags"] == [tag]
    assert parsed.get("address_locality") == city


@pytest.mark.parametrize(
    "line",
    [
        "UA: Theater 31.02.1956",
        "UA: Theater ohne Datum",
        "UA: Theater 17.11.1956 / 18.11.1956",
        "UA: 17.11.1956 Theater DSE: Anderes Theater 1957",
        "UA: 17.11.1956 Theater Regie:",
    ],
)
def test_performance_keeps_invalid_or_ambiguous_dates_unparsed(line) -> None:
    assert parse_performance(line) is None


def test_trusted_titles_and_shared_first_names_do_not_queue_reviews() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    works = [
        theatertexte.Work(
            text={"title": title, "authors": [author], "url": URL.replace("wid=42", f"wid={index}")},
            publisher="Example",
        )
        for index, (title, author) in enumerate(
            [("The long journey", "Ada One"), ("The long journeys", "Ada One"), ("The long journey", "Ada Two")]
        )
    ]
    with Session(engine) as session:
        assert import_works(session, works) == (3, 0)
        assert import_works(session, works) == (3, 0)
        assert len(session.exec(select(Text)).all()) == 3
        assert {person.name for person in session.exec(select(Person))} == {"Ada One", "Ada Two"}
        assert len(session.exec(select(TextContribution)).all()) == 3
        assert not session.exec(select(ReconciliationCase)).all()
    engine.dispose()


@pytest.mark.parametrize("rowohlt_first", [False, True])
def test_rowohlt_publisher_link_reuses_text_in_both_import_orders(rowohlt_first) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    publisher_url = "https://www.rowohlt-theaterverlag.de/theaterstueck/play-123"
    record = {"title": "Play", "url": publisher_url, "external_id": "123"}
    work = theatertexte.Work(
        text={"title": "Play", "authors": ["Ada Author"], "url": URL},
        publisher="Rowohlt Theater Verlag",
        publisher_url=publisher_url,
    )
    with Session(engine) as session:
        if rowohlt_first:
            ingest_text_metadata(session, "Rowohlt", [record])
        import_works(session, [work])
        if not rowohlt_first:
            ingest_text_metadata(session, "Rowohlt", [record])
        import_works(session, [work])
        text = session.exec(select(Text)).one()
        assert session.exec(select(Person)).one().name == "Ada Author"
        sources = {source.id: source.name for source in session.exec(select(Source))}
        records = session.exec(select(SourceRecord)).all()
        assert {sources[row.source_id] for row in records} == {"Rowohlt", "theatertexte.de"}
        assert all(row.entity_id == text.id for row in records)
        assert not session.exec(select(ReconciliationCase)).all()
    engine.dispose()


def test_rowohlt_link_conflicting_metadata_requires_review() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    publisher_url = "https://www.rowohlt-theaterverlag.de/theaterstueck/play-123"
    with Session(engine) as session:
        text = ingest_text_metadata(
            session, "Rowohlt", [{"title": "Original title", "url": publisher_url, "external_id": "123"}]
        )[0]
        assert isinstance(text, Text)
        work = theatertexte.Work(
            text={"title": "Different title", "url": URL},
            publisher="Rowohlt Theater Verlag",
            publisher_url=publisher_url,
        )
        import_works(session, [work])
        case = session.exec(select(ReconciliationCase)).one()
        assert case.context["candidate_ids"] == [str(text.id)]
        assert case.record_key == URL
        assert len(session.exec(select(Text)).all()) == 1
        resolve_text_case(session, case.id, target_id=text.id, actor_id="test")
        import_works(session, [work])
        assert len(session.exec(select(Text)).all()) == 1
    engine.dispose()


def test_existing_rowohlt_and_theatertexte_duplicates_are_queued_not_merged() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    publisher_url = "https://www.rowohlt-theaterverlag.de/theaterstueck/play-123"
    with Session(engine) as session:
        text = ingest_text_metadata(
            session, "Rowohlt", [{"title": "Rowohlt title", "url": publisher_url, "external_id": "123"}]
        )[0]
        assert isinstance(text, Text)
        work = theatertexte.Work(text={"title": "Other title", "url": URL}, publisher="Rowohlt Theater Verlag")
        import_works(session, [work])
        session.commit()
        work.publisher_url = publisher_url
        import_works(session, [work])
        session.rollback()
        assert not session.exec(select(ReconciliationCase).where(ReconciliationCase.operation == "merge")).all()
        import_works(session, [work])
        import_works(session, [work])
        cases = session.exec(select(ReconciliationCase).where(ReconciliationCase.operation == "merge")).all()
        assert len(cases) == 1
        assert len(session.exec(select(Text)).all()) == 2
        assert text.id in {cases[0].target_id, cases[0].duplicate_id}
        assert len(session.exec(select(SourceRecord)).all()) == 2
        preview = _preview(session, cases[0], None)
        approve_case_in_session(session, cases[0].id, revision=preview["revision"], actor_id="test", fields=[])
        import_works(session, [work])
        assert len(session.exec(select(Text)).all()) == 1
    engine.dispose()


def test_conflicting_legacy_rowohlt_links_are_queued_without_creating_a_third_text() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    publisher_url = "https://www.rowohlt-theaterverlag.de/theaterstueck/play-123"
    with Session(engine) as session:
        for name, title in (("Rowohlt", "First title"), ("Rowohlt Theater Verlag", "Second title")):
            source, text = Source(name=name), Text(title=title)
            session.add_all([source, text])
            session.flush()
            save_publisher_observation(
                session, text, {"source_id": str(source.id), "title": title, "url": publisher_url}
            )
        work = theatertexte.Work(
            text={"title": "Third title", "url": URL},
            publisher="Rowohlt Theater Verlag",
            publisher_url=publisher_url,
        )
        import_works(session, [work])
        assert len(session.exec(select(Text)).all()) == 2
        cases = session.exec(select(ReconciliationCase)).all()
        assert {case.operation for case in cases} == {"merge", "link_text"}
        link = next(case for case in cases if case.operation == "link_text")
        assert set(link.context["candidate_ids"]) == {str(text.id) for text in session.exec(select(Text))}
    engine.dispose()


def test_same_batch_conflicting_rowohlt_links_are_queued() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    publisher_url = "https://www.rowohlt-theaterverlag.de/theaterstueck/play-123"
    works = [
        theatertexte.Work(
            text={"title": title, "url": URL.replace("wid=42", f"wid={number}")},
            publisher="Rowohlt Theater Verlag",
            publisher_url=publisher_url,
        )
        for number, title in ((1, "First title"), (2, "Second title"))
    ]
    with Session(engine) as session:
        import_works(session, works)
        assert len(session.exec(select(Text)).all()) == 2
        assert len(session.exec(select(ReconciliationCase).where(ReconciliationCase.operation == "merge")).all()) == 1
    engine.dispose()


def test_legacy_rowohlt_publisher_link_is_reused() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    publisher_url = "https://www.rowohlt-theaterverlag.de/theaterstueck/play-123"
    with Session(engine) as session:
        source, text = Source(name="Rowohlt Theater Verlag"), Text(title="Play")
        session.add_all([source, text])
        session.flush()
        save_publisher_observation(session, text, {"source_id": str(source.id), "title": "Play", "url": publisher_url})
        work = theatertexte.Work(
            text={"title": "Play", "authors": ["Ada Author"], "url": URL},
            publisher="Rowohlt Theater Verlag",
            publisher_url=publisher_url,
        )
        import_works(session, [work])
        assert session.exec(select(Text)).one().id == text.id
        assert session.exec(select(Person)).one().name == "Ada Author"
        assert {source.name for source in session.exec(select(Source))} == {
            "Rowohlt",
            "Rowohlt Theater Verlag",
            "theatertexte.de",
        }
    engine.dispose()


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


@pytest.mark.parametrize(
    "creator",
    [
        "<i>Beispiel, Ada (Komponist:in)</i>",
        "<i>Komponist:in: Beispiel, Ada</i>",
        "<i>Beispiel, Ada</i><i>(Komponist:in)</i>",
        "<i>Beispiel, Ada</i><i>(Komponist:innen)</i>",
    ],
)
def test_composer_marker_preserves_separate_author_credits(creator) -> None:
    html = HTML.replace("<i>Beispiel, Ada</i>", creator + "<br><i>Libretto, Berta</i><i>(Autor:in)</i>")
    work = parse_detail(html, URL)
    assert work.text.composers == ["Ada Beispiel"]
    assert work.text.authors == ["Berta Libretto"]
    assert "Komponist" not in " ".join(work.text.composers + work.text.authors)


@pytest.mark.parametrize(
    ("sidebar_fields", "keywords", "genres"),
    [
        ("<b>Mundart:</b> Bayerisch<br>", ["Mundart", "Mundart: Bayerisch"], ["Komödie"]),
        ("<b>Mundart:</b> <i>Bayerisch</i><br>", ["Mundart", "Mundart: Bayerisch"], ["Komödie"]),
        ("<b>Mundart:</b><br>", ["Mundart"], ["Komödie"]),
        ("<b>Musik/Instrumentierung:</b> Klavier<br>", [], ["Komödie", "Musiktheater"]),
        ("<b>Musik:</b> Ada Beispiel<br>", [], ["Komödie", "Musiktheater"]),
        ("<b>Instrumentierung:</b><br>", [], ["Komödie", "Musiktheater"]),
        ("<b>Orchestrierung:</b> Klavier<br>", [], ["Komödie", "Musiktheater"]),
        (
            "<b>Mundart:</b> Niederdeutsch<br><b>Instrumentierung:</b> Rockband<br>",
            ["Mundart", "Mundart: Niederdeutsch"],
            ["Komödie", "Musiktheater"],
        ),
        ("", [], ["Komödie"]),
    ],
)
def test_sidebar_tags_keep_dialect_type_and_existing_genre_labels(sidebar_fields, keywords, genres) -> None:
    html = HTML.replace(
        "<p><b>Originalsprache:",
        f"<p><span>Sprechtheater</span><span>Komödie</span></p><p>{sidebar_fields}</p><p><b>Originalsprache:",
    )
    work = parse_detail(html, URL)
    assert work.text.keywords == keywords
    assert work.text.genre_labels == genres
    assert work.text.authors == ["Ada Beispiel"]
    assert work.text.translators == ["Berta Test"]
    assert work.text.original_language == "en"


def test_detail_retains_full_work_metadata_and_explicit_credits() -> None:
    html = HTML.replace(
        "<p><b>Originalsprache:",
        "<p><span>Musiktheater</span><span>Musical</span><span>ab 8 Jahre</span></p>"
        "<p><b>Sprache:</b> Deutsch, Französisch<br>"
        "<b>Werkangaben:</b> Nach dem Roman „Die Quelle“ von Ada Urtext / Songtexte von Berta Lied<br>"
        "<b>Dauer:</b> 120 min, abendfüllend<br><b>Dekorationshinweis:</b> 2 Bilder<br>"
        "<b>Instrumentierung:</b> Klavier und Flöte<br><b>Publikation:</b> Ausgabe 1988<br>"
        "<b>Zusatzinformation:</b> Fassung 1990<br>Herausgeber: Editor, Ada<br>"
        "<b>Rechtevertretung:</b> Beispiel Rechteagentur<br>"
        "<b>Bstnr/Signatur:</b> AB 123<br><b>In TTX seit:</b> 01.02.2001<br></p>"
        "<p><b>Originalsprache:",
    ).replace("Englisch", "Altgriechisch")
    text = parse_detail(html, URL).text
    assert text.languages == ["de", "fr"]
    assert text.original_languages == ["grc"]
    assert text.genre == "musical"
    assert text.suggested_min_age == 8
    assert text.duration_minutes == 120
    assert text.duration_note == "120 min, abendfüllend"
    assert text.scenery_note == "2 Bilder"
    assert text.instrumentation == "Instrumentierung: Klavier und Flöte"
    assert text.publication_note == "Ausgabe 1988"
    assert text.additional_note == "Fassung 1990 Herausgeber: Editor, Ada"
    assert text.editors == ["Ada Editor"]
    assert text.rights_note == "Beispiel Rechteagentur"
    assert text.publisher_catalogue_number == "AB 123"
    assert text.lyricists == ["Berta Lied"]
    assert isinstance(text.based_on, StagedText)
    assert text.based_on.title == "Die Quelle"
    assert text.based_on.authors == ["Ada Urtext"]
    assert text.based_on.genre == "novel"
    assert text.published is None
    assert text.source_metadata["fields"]["In TTX seit"] == "01.02.2001"


@pytest.mark.parametrize(
    ("cast", "expected"),
    [
        (
            "0D, 3H (3 Darst.)",
            {"women_min": 0, "women_max": 0, "men_min": 3, "men_max": 3, "total_cast_min": 3, "total_cast_max": 3},
        ),
        ("2-4D, 1 bis 3H", {"women_min": 2, "women_max": 4, "men_min": 1, "men_max": 3}),
        (
            "Damen/Anzahl: 15 \u2013 17 Herren/Anzahl: 7 \u2013 9",
            {"women_min": 15, "women_max": 17, "men_min": 7, "men_max": 9},
        ),
        ("Alle Rollen flexibel besetzbar", {}),
        ("4-2D", {}),
        ("ca. 4D", {}),
        ("3D oder 2H", {}),
        ("mindestens 3D", {"women_min": 3, "women_max": None}),
        ("max. 4H", {"men_min": None, "men_max": 4}),
        (
            "0D, 3H",
            {"women_min": 0, "women_max": 0, "men_min": 3, "men_max": 3, "total_cast_min": 3, "total_cast_max": 3},
        ),
    ],
)
def test_cast_counts_keep_zero_ranges_and_unstructured_evidence(cast, expected) -> None:
    metadata = {}
    theatertexte._credit_fields(metadata, {"Besetzung": cast, "Besetzungshinweis": "Doppelrollen möglich"})
    assert {key: value for key, value in metadata.items() if key != "cast_note"} == expected
    if cast in {"0D, 3H (3 Darst.)", "2-4D, 1 bis 3H", "0D, 3H"}:
        assert metadata["cast_note"] == "Doppelrollen möglich"
    else:
        assert metadata["cast_note"] == cast + "\nDoppelrollen möglich"


@pytest.mark.parametrize(
    ("line", "date", "precision", "organization"),
    [
        (
            "UA 2005 Laurelgrove Theatre Company, Los Angeles",
            "2005",
            "year",
            "Laurelgrove Theatre Company, Los Angeles",
        ),
        (
            "UA: August 2007, Gartentheater Herrenhausen, Hannover",
            "2007-08",
            "month",
            "Gartentheater Herrenhausen, Hannover",
        ),
        ("DE: 14.10.1973 Berlin, Schiller-Theater", "1973-10-14", None, "Berlin, Schiller-Theater"),
        ("UA am 05.10.2023, Beispieltheater", "2023-10-05", None, "Beispieltheater"),
        ("UA: Beispieltheater 17. November 1956", "1956-11-17", None, "Beispieltheater"),
        ("UA: 11.1956 Beispieltheater", "1956-11", "month", "Beispieltheater"),
    ],
)
def test_performance_preserves_partial_dates_and_additional_formats(line, date, precision, organization) -> None:
    parsed = parse_performance(line)
    assert parsed is not None
    assert parsed["premiere"] == date
    assert parsed.get("premiere_precision") == precision
    if "Schiller" in organization:
        assert parsed["organization"] == "Schiller-Theater"
        assert parsed["address_locality"] == "Berlin"
    else:
        assert parsed["organization"] == organization


@pytest.mark.parametrize(
    "line",
    [
        "UA: 1972/73 Beispieltheater",
        "UA: 1972-1973 Beispieltheater",
        "UA: 13.1972 Beispieltheater",
        "UA: Mai 1972",
        "UA: 1972 Beispieltheater, Wiederaufnahme 1973",
    ],
)
def test_partial_performance_dates_require_one_valid_date_and_a_venue(line) -> None:
    assert parse_performance(line) is None


def test_old_snapshots_recover_metadata_and_partial_date_proposals_without_download() -> None:
    work = parse_detail(HTML, URL)
    old = work.text.model_dump(mode="json", exclude_none=True)
    old.pop("languages", None)
    old.pop("original_languages", None)
    sidebar = old["source_metadata"]["sidebar"]
    old["source_metadata"]["sidebar"] = sidebar.replace(
        "Originalsprache:", "Sprache:\nDeutsch\nDauer:\n95 min\nOriginalsprache:"
    )
    work = theatertexte.Work(
        text=old, publisher=work.publisher, performance_history=["UA: August 2007, Beispieltheater"]
    )
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        assert import_works(session, [work]) == (1, 1)
        imported = session.exec(select(Text).where(Text.title == "Ein Stück")).one()
        assert imported.languages == ["de"]
        assert imported.duration_minutes == 95
        case = session.exec(
            select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.PRODUCTION)
        ).one()
        assert case.incoming["premiere"].startswith("2007-08")
        assert case.incoming["premiere_precision"] == "month"
        assert import_works(session, [work]) == (1, 1)
        assert (
            len(
                session.exec(
                    select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.PRODUCTION)
                ).all()
            )
            == 1
        )
    engine.dispose()


def test_unbolded_cast_labels_and_detailed_notes_do_not_replace_source_counts() -> None:
    html = HTML.replace(
        "<p><b>Originalsprache:",
        "<p><b>Besetzung:</b>5D, 2H<br><b>Besetzungshinweis:</b>Besetzung:<br>"
        "Damen: 4 - 5<br>Herren: 2 - 3<br>Rollen:<br>A, B, C</p><p><b>Originalsprache:",
    )
    work = parse_detail(html, URL)
    assert work.text.source_metadata["fields"]["Besetzung"] == "5D, 2H"
    assert (work.text.women_min, work.text.women_max, work.text.men_min, work.text.men_max) == (4, 5, 2, 3)
    assert work.text.total_cast_min is None
    replayed = theatertexte.reparse_work(work)
    assert replayed.text == work.text


def test_cast_note_range_is_not_flattened_to_header_maximum() -> None:
    metadata = {}
    theatertexte._credit_fields(metadata, {"Besetzung": "7 Darst.", "Besetzungshinweis": "1 - 7 Darsteller"})
    assert metadata["total_cast_min"] == 1
    assert metadata["total_cast_max"] == 7


def test_old_fixed_cast_with_flexible_note_requires_review() -> None:
    work = theatertexte.Work(
        text={
            "title": "Play",
            "url": URL,
            "women_min": 4,
            "women_max": 4,
            "source_metadata": {"fields": {"Besetzung": "4D", "Besetzungshinweis": "Titelrolle wahlweise besetzbar"}},
        },
        publisher="Example",
    )
    recovered = theatertexte.reparse_work(work).text
    assert recovered.women_min is None and recovered.women_max is None
    assert recovered.review_reason is not None


def test_semicolon_names_plural_roles_and_conflicting_language_need_review() -> None:
    html = HTML.replace(
        "<i>Beispiel, Ada</i>",
        "<i>Beispiel, Ada; Test, Berta</i><i>(Autor:innen)</i>",
    ).replace(
        "<p><b>Originalsprache:",
        "<p><b>Sprache:</b> Deutsch, Englisch<br><b>Zusatzinformation:</b>"
        "Das Stück liegt noch nicht in deutscher Übersetzung vor.</p><p><b>Originalsprache:",
    )
    work = parse_detail(html, URL)
    assert work.text.authors == ["Ada Beispiel", "Berta Test"]
    assert work.text.languages == ["de", "en"]
    assert work.text.review_reason is not None
    assert "Zusatzinformation" in work.text.review_reason


def test_premiere_release_status_and_postfixed_credits_survive_replay_and_import() -> None:
    work = parse_detail(HTML.replace("SEA: Stadttheater", "Frei zur DSE<br>SEA: Stadttheater"), URL)
    assert work.text.released_for_udse is True
    assert theatertexte.reparse_work(work).text.rights_note == work.text.rights_note
    work = work.model_copy(
        update={
            "performance_history": [
                "Uraufführung: 01.03.2000, Beispieltheater · Ada Regie, Regie · Berta Bühne, Ausstattung · C. Musik, Leitung"
            ]
        }
    )
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        assert import_works(session, [work]) == (1, 1)
        org_case = session.exec(
            select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.ORGANIZATION)
        ).one()
        assert org_case.incoming["name"] == "Beispieltheater"
        case = session.exec(
            select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.PRODUCTION)
        ).one()
        assert {credit["role"] for credit in case.context["credits"]} == {"director", "set_designer", "other"}
        assert case.context["directors"] == ["Ada Regie"]
    engine.dispose()


def test_composer_and_sidebar_tags_survive_import_and_replay() -> None:
    html = (
        HTML.replace(
            "<i>Beispiel, Ada</i>",
            "<i>Beispiel, Ada</i><i>(Komponist:in)</i><br><i>Libretto, Berta</i><i>(Autor:in)</i>",
        )
        .replace("<span>(The Play)</span>", "")
        .replace("<b>Übersetzer:in(nen):</b> Test, Berta<br>", "")
        .replace(
            "<p><b>Originalsprache:",
            "<p><span>Musiktheater</span><span>Musiktheater, Musical</span></p>"
            "<p><b>Mundart:</b> Schwäbisch<br><b>Musik/Instrumentierung:</b> Rockband<br></p>"
            "<p><b>Originalsprache:",
        )
    )
    work = parse_detail(html, URL).model_copy(update={"performance_history": []})
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        import_works(session, [work])
        import_works(session, [work])
        text = session.exec(select(Text)).one()
        assert text.keywords == ["Mundart", "Mundart: Schwäbisch"]
        assert text.genre_labels == ["Musiktheater", "Musical"]
        people = {person.id: person.name for person in session.exec(select(Person))}
        assert {(people[credit.person_id], credit.role) for credit in session.exec(select(TextContribution))} == {
            ("Ada Beispiel", "composer"),
            ("Berta Libretto", "author"),
        }
        assert not session.exec(select(ReconciliationCase)).all()
        observation = session.exec(select(SourceRecord).join(Source).where(Source.name == "theatertexte.de")).one()
        assert observation.payload["source_metadata"]["fields"]["Mundart"] == "Schwäbisch"
        assert observation.payload["source_metadata"]["fields"]["Musik/Instrumentierung"] == "Rockband"
    engine.dispose()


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
        original_sources = session.exec(select(EntitySource).where(EntitySource.entity_id == root_id)).all()
        sources = {source.id: source.name for source in session.exec(select(Source))}
        assert {sources[link.source_id]: link.external_url for link in original_sources} == {
            "theatertexte.de": URL,
            "Beispiel Verlag": "https://publisher.example/works/42",
        }
        assert all(link.external_id is None for link in original_sources)
        assert all(record.entity_id != root_id for record in session.exec(select(SourceRecord)))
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


@pytest.mark.parametrize(("tag", "tag_code"), [("SEA", "premiere.sea"), ("DE", "premiere.de")])
def test_performance_import_queues_separate_reviewable_productions_and_credits(tag, tag_code) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        sync_vocabulary(session)
        organization = Organization(name="Beispieltheater")
        session.add(organization)
        session.flush()
        work = parse_detail(HTML.replace("SEA:", f"{tag}:"), URL)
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
        for case in productions:
            assert _preview(session, case, None)["sources"]["right"] == [{"name": "theatertexte.de", "url": URL}]
            assert case.incoming["url"] == URL
        assert first.incoming["tags"] == ["UA"]
        assert second.incoming["tags"] == [tag]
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
        assert all(production.url == URL for production in session.exec(select(Production)))
        assert {tag.tag_code for tag in session.exec(select(ProductionTag))} == {"premiere.ua", tag_code}
    engine.dispose()


def test_multiple_premieres_in_one_line_stay_separate() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    work = theatertexte.Work(
        text={"title": "Play", "authors": ["Author"], "url": URL},
        publisher="Example",
        performance_history=[
            "UA: 17.11.1956 Erstes Theater / DSE: 18.11.1957 Zweites Theater",
            "UA: 1974 Théâtre de Nice. DSE: Stadttheater Luzern, 24.11.1988. R: Jörg Schulze",
        ],
    )
    with Session(engine) as session:
        assert import_works(session, [work]) == (1, 4)
        assert import_works(session, [work]) == (1, 4)
        names = {
            case.incoming["name"]
            for case in session.exec(
                select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.ORGANIZATION)
            )
        }
        assert names == {"Erstes Theater", "Zweites Theater", "Stadttheater Luzern", "Théâtre de Nice"}
        productions = session.exec(
            select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.PRODUCTION)
        ).all()
        assert len(productions) == 4
        assert {case.incoming["premiere"][:10]: case.incoming["tags"] for case in productions} == {
            "1956-11-17": ["UA"],
            "1957-11-18": ["DSE"],
            "1974-01-01": ["UA"],
            "1988-11-24": ["DSE"],
        }
    engine.dispose()


@pytest.mark.parametrize("existing", [True, False])
def test_city_first_performance_keeps_organization_location(existing) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    work = theatertexte.Work(
        text={"title": "Play", "authors": ["Author"], "url": URL},
        publisher="Example",
        performance_history=["DSE: 17.11.1956 Wien, Akademietheater"],
    )
    with Session(engine) as session:
        local = Organization(name="Akademietheater", address_locality="Wien")
        session.add(Organization(name="Akademietheater", address_locality="München"))
        if existing:
            session.add(local)
        session.flush()
        import_works(session, [work])
        case = session.exec(
            select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.PRODUCTION)
        ).one()
        if existing:
            assert case.incoming["organization_id"] == str(local.id)
        else:
            organization = session.exec(
                select(ReconciliationCase).where(ReconciliationCase.entity_type == EntityType.ORGANIZATION)
            ).one()
            assert organization.incoming == {"name": "Akademietheater", "address_locality": "Wien"}
        assert case.incoming["tags"] == ["DSE"]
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
