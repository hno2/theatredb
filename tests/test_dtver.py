import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from pydantic import ValidationError
from sqlmodel import Session, SQLModel, create_engine, select
from yarl import URL

from backend.crawling import http
from backend.ingestion import dtver
from backend.ingestion.publishers import ingest_text_metadata
from backend.ingestion.staging import StagedText
from backend.models import LineageRelation, ReconciliationCase, Source, SourceRecord, Text, TextLineage
from backend.texts import resolve_text_case

SITE = dtver.SITE
PLAY = f"{SITE}/de/theater/sample-1"
PERSON = f"{SITE}/de/author/original-author-10"
CATEGORY = f"{SITE}/de/theater/kategorie/world-7"


def page(body="", title="Sample", head=""):
    return f'<html lang="de"><head>{head}</head><body><h1>{title}</h1><div class="main">{body}</div></body></html>'


def detail(label, value):
    return f'<div class="detail"><h2>{label}</h2><p class="detail__text">{value}</p></div>'


def play_html(*, extra="", contributors=None, canonical=PLAY):
    contributors = contributors or [("Original Author", PERSON)]
    people = ", ".join(f'<a href="{url}">{name}</a>' for name, url in contributors)
    return page(
        '<div class="wysiwyg base--margin-top-2rem"><p>First <em>paragraph</em>.</p>'
        '<p><a href="/info">More</a></p></div>'
        + detail("Autor", people)
        + detail("Spieldauer", "90 Minuten")
        + detail("Anzahl der Spieler", "W:0 M:2-4")
        + detail("Alter", "Erwachsene")
        + '<div class="detail-box__row"><p class="headline__small--order-detail">Titelnummer</p>'
        '<p class="text__small">RO 330</p></div>'
        + '<div class="infobox"><p>Permission <strong>required</strong>.</p></div>'
        + '<a href="/downloads/leseprobe/1.pdf">Sample PDF</a>'
        + extra,
        head=f'<link rel="canonical" href="{canonical}">'
        '<script type="application/ld+json">{"@type":"Product","sku":"RO 330",'
        '"brand":{"name":"Deutscher Theater-Verlag"}}</script>',
    )


def listing(credit="Von Original Author.", *, url=PLAY, title="Sample"):
    return (
        f'<div class="result"><a class="headline__medium" href="{url}">{title}</a>'
        '<div class="wysiwyg"><p>Short summary.</p></div>'
        + detail("Autor", credit)
        + detail("Titelnummer", "RO 330")
        + "</div>"
    )


def record(credit="Von Original Author.", *, html=None):
    cards = dtver.parse_listing(page(listing(credit)), CATEGORY)
    return dtver.parse_detail(html or play_html(), PLAY, cards)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_metadata_preserves_markdown_zero_ranges_sku_rights_and_preview_links() -> None:
    parsed = record()
    assert parsed.external_id == "1"
    assert parsed.authors == ["Original Author"]
    assert parsed.description == "First *paragraph*.\n\n[More](https://www.dtver.de/info)"
    assert (parsed.women_min, parsed.women_max, parsed.men_min, parsed.men_max) == (0, 0, 2, 4)
    assert parsed.total_cast_min is None and parsed.suggested_min_age is None
    assert parsed.language is None and parsed.published is None
    assert parsed.source_metadata["details"]["Titelnummer"] == "RO 330"
    assert parsed.source_metadata["duration_minutes"] == 90
    assert parsed.source_metadata["rights_note"] == "Permission **required**."
    assert parsed.source_metadata["listings"][0]["summary"] == "Short summary."
    assert {"label": "Sample PDF", "url": f"{SITE}/downloads/leseprobe/1.pdf"} in parsed.source_metadata["links"]
    assert parsed.review_reason is None


def test_category_titles_become_genre_labels_but_player_age_is_not_audience_age() -> None:
    html = page(listing(), title="World")
    cards = dtver.parse_listing(html, CATEGORY)
    dtver._category(*dtver._main(html, CATEGORY), CATEGORY, cards, {})
    parsed = dtver.parse_detail(
        play_html().replace(">Erwachsene<", ">13-16 Jahre, 10-16 Jahre, Erwachsene<"), PLAY, cards
    )
    assert parsed.suggested_min_age is None
    assert parsed.genre_labels == ["World"]


def test_duration_range_and_unlabelled_credit_do_not_become_false_exact_metadata() -> None:
    parsed = record("Von", html=play_html().replace("90 Minuten", "60-90 Minuten"))
    assert parsed.source_metadata["duration_minutes"] is None
    assert parsed.source_metadata["details"]["Spieldauer"] == "60-90 Minuten"
    assert parsed.authors == [] and parsed.review_reason


def test_cross_publisher_import_reuses_rowohlt_text_and_retains_independent_identity(session) -> None:
    original = ingest_text_metadata(
        session,
        "Rowohlt",
        [
            {
                "title": "Sample",
                "authors": ["Original Author"],
                "genre": "play",
                "external_id": "777",
                "url": "https://www.rowohlt-theaterverlag.de/theaterstueck/sample-777",
            }
        ],
    )[0]
    metadata = record().model_dump(mode="json", exclude_none=True)
    result = ingest_text_metadata(session, "dtver", [metadata])[0]
    assert isinstance(result, Text) and result.id == original.id
    assert ingest_text_metadata(session, "dtver", [metadata])[0].id == original.id
    assert len(session.exec(select(Text)).all()) == 1
    observations = session.exec(select(SourceRecord)).all()
    assert {observation.external_id for observation in observations} == {"777", "1"}
    assert {source.name for source in session.exec(select(Source)).all()} == {"Rowohlt", dtver.SOURCE}
    assert not session.exec(select(ReconciliationCase)).all()


def test_explicit_original_title_builds_translation_not_marketing_title(session) -> None:
    parsed = record(
        "Von Original Author. Deutsch von Ada Translator.",
        html=play_html(
            extra=detail("Originaltitel", "Original play"),
            contributors=[("Original Author", PERSON), ("Ada Translator", f"{SITE}/de/author/ada-translator-11")],
        ),
    )
    assert parsed.authors == ["Original Author"]
    assert parsed.translators == ["Ada Translator"]
    translated = ingest_text_metadata(session, "dtver", [parsed.model_dump(mode="json")])[0]
    assert isinstance(translated, Text) and translated.languages == ["de"]
    edge = session.exec(select(TextLineage)).one()
    assert edge.relation == LineageRelation.TRANSLATION and edge.derived_text_id == translated.id
    assert session.get(Text, edge.source_text_id).title == "Original play"


@pytest.mark.parametrize(
    ("credit", "expected"),
    [
        (
            "Von Original Author. In der Übersetzung von Ada Translator.",
            {"author": ["Original Author"], "translator": ["Ada Translator"]},
        ),
        (
            "Von Original Author. Ins Deutsche übertragen und bearbeitet von Ada Translator.",
            {"author": ["Original Author"], "translator": ["Ada Translator"], "adapter": ["Ada Translator"]},
        ),
        (
            "Von Original Author. Fassung von Peter Zadek und Gottfried von Greiffenhagen.",
            {"author": ["Original Author"], "adapter": ["Peter Zadek", "Gottfried von Greiffenhagen"]},
        ),
        ("Von Stage Writer. Frei nach Original Author.", {"author": ["Stage Writer"], "source": ["Original Author"]}),
        (
            "Von Original Author. Aus dem Englischen von Ada Translator.",
            {"author": ["Original Author"], "translator": ["Ada Translator"]},
        ),
        ("Text und Musik von Original Author.", {"author": ["Original Author"], "composer": ["Original Author"]}),
        (
            "Von Original Author, mit Musik von Other Composer.",
            {"author": ["Original Author"], "composer": ["Other Composer"]},
        ),
    ],
)
def test_explicit_credit_roles_and_name_particles(credit, expected) -> None:
    assert dtver.parse_credits(credit, []) == expected


@pytest.mark.parametrize(
    ("credit", "linked", "expected"),
    [
        ("Von Hanna und Rolf Hanisch.", ["Hanna Hanisch", "Rolf Hanisch"], ["Hanna Hanisch", "Rolf Hanisch"]),
        ("Von Hanna und Rolf Hanisch.", ["Hanna Hanisch"], ["Hanna Hanisch", "Rolf Hanisch"]),
        ("Von R. O. Wiemer.", ["Rudolf Otto Wiemer"], ["Rudolf Otto Wiemer"]),
    ],
)
def test_shorthand_names_expand_only_against_unambiguous_linked_profiles(credit, linked, expected) -> None:
    assert dtver.parse_credits(credit, linked) == {"author": expected}


@pytest.mark.parametrize(
    "credit",
    [
        "Von H. und R. Hanisch.",
        "Von Dagmar Scherf (Text), Jochen Schimmelschmidt (Musik).",
        "Von Original Author. Deutsch von Max und Wolfgang Kirchner.",
    ],
)
def test_unresolved_initials_and_postfixed_roles_cannot_create_false_person_names(credit) -> None:
    assert dtver.parse_credits(credit, ["Hanna Hanisch"]) == {}


def test_profile_identity_supplies_canonical_name_while_retaining_display_credit() -> None:
    cards = dtver.parse_listing(page(listing("Von R. O. Wiemer.")), CATEGORY)
    parsed = dtver.parse_detail(
        play_html(contributors=[("R. O. Wiemer", PERSON)]),
        PLAY,
        cards,
        profiles={"10": {"name": "Rudolf Otto Wiemer"}},
    )
    assert parsed.authors == ["Rudolf Otto Wiemer"]
    assert parsed.source_metadata["contributors"][0]["credited_name"] == "R. O. Wiemer"


def test_adaptation_of_same_work_links_existing_original_as_source(session) -> None:
    original = ingest_text_metadata(
        session, "Rowohlt", [{"title": "Sample", "authors": ["Original Author"], "url": "https://example.org/s-1"}]
    )[0]
    parsed = record("Von Original Author. Bearbeitung von Stage Writer unter Mitarbeit von Co Writer.")
    assert parsed.authors == parsed.adapters == ["Stage Writer", "Co Writer"]
    assert isinstance(parsed.based_on, StagedText) and parsed.review_reason is None
    assert (parsed.based_on.title, parsed.based_on.authors) == ("Sample", ["Original Author"])
    result = ingest_text_metadata(session, "dtver", [parsed.model_dump(mode="json")])[0]
    assert isinstance(result, Text) and result.id != original.id
    edge = session.exec(select(TextLineage)).one()
    assert (edge.source_text_id, edge.derived_text_id) == (original.id, result.id)


def test_missing_source_title_queues_review_without_inventing_source_or_losing_observation(session) -> None:
    parsed = record("Nach Original Author. Bearbeitet von Stage Writer.")
    assert parsed.authors == ["Stage Writer"] and parsed.adapters == ["Stage Writer"]
    assert parsed.based_on is None and parsed.review_reason
    metadata = parsed.model_dump(mode="json")
    case = ingest_text_metadata(session, "dtver", [metadata])[0]
    assert isinstance(case, ReconciliationCase)
    assert case.context["publisher_observations"][0]["source_metadata"]["credit_lines"] == [
        "Nach Original Author. Bearbeitet von Stage Writer."
    ]
    assert not session.exec(select(Text)).all()
    assert not session.exec(select(SourceRecord)).all()
    assert ingest_text_metadata(session, "dtver", [metadata])[0].id == case.id
    resolved = resolve_text_case(session, case.id, allow_create=True, actor_id="test")
    assert ingest_text_metadata(session, "dtver", [metadata])[0].id == resolved.id
    assert session.exec(select(SourceRecord)).one().external_id == "1"


def test_attested_adaptation_source_keeps_authors_separate(session) -> None:
    parsed = record(
        "Von Stage Writer. Nach Original Author.", html=play_html(extra=detail("Originaltitel", "Source work"))
    )
    assert parsed.authors == ["Stage Writer"]
    assert isinstance(parsed.based_on, StagedText)
    assert parsed.based_on.title == "Source work" and parsed.based_on.authors == ["Original Author"]
    result = ingest_text_metadata(session, "dtver", [parsed.model_dump(mode="json")])[0]
    assert isinstance(result, Text)
    edge = session.exec(select(TextLineage)).one()
    assert edge.relation == LineageRelation.BASED_ON
    assert session.get(Text, edge.source_text_id).title == "Source work"


def test_quoted_source_work_in_credit_line_establishes_attested_lineage(session) -> None:
    parsed = record('Von Stage Writer. Bearbeitung des Theaterstücks "Source play" von Original Author.')
    assert parsed.review_reason is None
    assert isinstance(parsed.based_on, StagedText)
    assert parsed.based_on.title == "Source play" and parsed.based_on.genre == "play"
    assert parsed.based_on.authors == ["Original Author"]
    result = ingest_text_metadata(session, "dtver", [parsed.model_dump(mode="json")])[0]
    assert isinstance(result, Text)
    assert session.exec(select(TextLineage)).one().derived_text_id == result.id


@pytest.mark.parametrize("adapted", [True, False])
def test_parenthetical_original_title_requires_translation_or_adaptation_evidence(adapted) -> None:
    credit = "Von Original Author. Bearbeitet von Stage Writer." if adapted else "Von Original Author."
    parsed = record(credit, html=play_html().replace("First <em>paragraph</em>.", "(Original: Source play)"))
    if adapted:
        assert isinstance(parsed.based_on, StagedText) and parsed.based_on.title == "Source play"
        assert parsed.review_reason is None
    else:
        assert parsed.based_on is None and parsed.original_title is None


def test_requested_review_on_existing_identity_does_not_change_canonical_text(session) -> None:
    metadata = record().model_dump(mode="json")
    original = ingest_text_metadata(session, "dtver", [metadata])[0]
    case = ingest_text_metadata(
        session, "dtver", [{**metadata, "authors": ["Conflicting Author"], "review_reason": "Confirm source credits."}]
    )[0]
    assert isinstance(case, ReconciliationCase)
    assert case.context["candidate_ids"] == [str(original.id)]
    assert session.exec(select(SourceRecord)).one().payload["authors"] == ["Original Author"]
    assert len(session.exec(select(Text)).all()) == 1


def test_conflicting_listing_credits_require_review_instead_of_arbitrary_author_assignment(session) -> None:
    cards = dtver.parse_listing(page(listing() + listing("Von Different Author.")), CATEGORY)
    parsed = dtver.parse_detail(play_html(), PLAY, cards)
    assert parsed.review_reason
    assert isinstance(ingest_text_metadata(session, "dtver", [parsed.model_dump(mode="json")])[0], ReconciliationCase)
    assert not session.exec(select(Text)).all()


def test_author_biography_does_not_absorb_work_summaries_or_infer_birth_from_prose() -> None:
    parsed = dtver.parse_author(
        page('<div class="wysiwyg"><p>Biography with 1984 mentioned.</p></div>' + listing(), title="Original Author"),
        PERSON,
    )
    assert parsed["external_id"] == "10"
    assert parsed["description"] == "Biography with 1984 mentioned."
    assert parsed["works"][0]["details"]["Autor"] == "Von Original Author."
    assert "born" not in parsed


def test_explicit_multilingual_text_is_not_overridden_by_german_translation_credit() -> None:
    parsed = record(
        "Von Original Author. Deutsch von Ada Translator.",
        html=play_html(extra=detail("Sprache", "Deutsch und Englisch")),
    )
    assert parsed.language == "mul"


@pytest.mark.parametrize("url", ["https://evil.example/de/theater/sample-1", f"{SITE}/de/basket", f"{PLAY}?add=1"])
def test_identity_rejects_external_or_non_detail_urls(url) -> None:
    with pytest.raises(ValueError):
        dtver.identity(url, dtver.PLAY)


def test_wrong_canonical_identity_and_duplicate_snapshot_are_rejected() -> None:
    with pytest.raises(ValueError, match="ID does not match"):
        record(html=play_html(canonical=f"{SITE}/de/theater/other-2"))
    with pytest.raises(ValidationError, match="duplicate play IDs"):
        dtver.Catalogue(texts=[record(), record()])


def install_catalogue(monkeypatch, *, broken=False):
    second = f"{SITE}/de/theater/second-2"
    other_person = f"{SITE}/de/author/other-author-12"
    orphan = f"{SITE}/de/author/orphan-author-99"
    pages = {
        f"{SITE}/robots.txt": "User-agent: *\nDisallow: /de/basket\n",
        f"{SITE}/sitemap.xml": '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{url}</loc></url>" for url in [PLAY, CATEGORY, orphan])
        + "</urlset>",
        f"{SITE}/de/theater": page(f'<a href="{CATEGORY}">World</a>'),
        CATEGORY: page("In dieser Kategorie sind 2 Einträge" + listing() + f'<a href="{CATEGORY}/page/2">Last</a>'),
        f"{CATEGORY}/page/2": page(
            ("Page missing cards" if broken else listing("Von Other Author.", url=second, title="Second"))
            + f'<a href="{CATEGORY}">First</a>'
        ),
        f"{SITE}/de/author": page('<a href="/de/author/index/index/char/b">B</a>'),
        f"{SITE}/de/author/index/index/char/b": page(f'<a href="{other_person}">Other Author</a>'),
        PLAY: play_html(),
        second: play_html(canonical=second, contributors=[("Other Author", other_person)]),
        PERSON: page(listing(), title="Original Author"),
        other_person: page(listing("Von Other Author.", url=second, title="Second"), title="Other Author"),
        orphan: page('<div class="wysiwyg"><p>No linked plays.</p></div>', title="Orphan Author"),
    }
    calls = Counter()

    async def fetch(self, session, url, *, robots=True):
        await asyncio.sleep(0)
        calls[url] += 1
        return pages[url]

    monkeypatch.setattr(dtver._Fetcher, "fetch", fetch)
    return pages, calls


def test_full_download_follows_pagination_directory_and_sitemap_without_duplicate_requests(monkeypatch) -> None:
    pages, calls = install_catalogue(monkeypatch)
    snapshot = asyncio.run(dtver.download(concurrency=2))
    assert {record.external_id for record in snapshot.texts} == {"1", "2"}
    assert {author["external_id"] for author in snapshot.authors} == {"10", "12", "99"}
    assert snapshot.categories[0]["play_ids"] == ["1", "2"]
    assert set(calls) == set(pages)
    assert set(calls.values()) == {1}
    assert snapshot.texts[0].source_metadata["author_profiles"][0]["name"] == "Original Author"


def test_incomplete_category_fails_and_preserves_previous_snapshot(monkeypatch, tmp_path) -> None:
    install_catalogue(monkeypatch, broken=True)
    output = tmp_path / "catalogue.json"
    output.write_text("previous complete snapshot")
    with pytest.raises(ValueError, match="Incomplete DTVer category"):
        dtver.main(["download", "--output", str(output)])
    assert output.read_text() == "previous complete snapshot"


def test_stale_sitemap_entry_is_explicitly_reported_not_fabricated(monkeypatch, caplog) -> None:
    pages, _ = install_catalogue(monkeypatch)
    pages[f"{SITE}/de/theater/second-2"] = page(
        title="Theaterstücke", head=f'<link rel="canonical" href="{SITE}/de/theater">'
    )
    snapshot = asyncio.run(dtver.download())
    assert len(snapshot.texts) == 1
    assert snapshot.unavailable[0].external_id == "2"
    assert snapshot.unavailable[0].listings[0]["title"] == "Second"
    assert "Unavailable DTVer play" in caplog.text


def test_unavailable_profile_never_becomes_directory_biography(monkeypatch) -> None:
    pages, _ = install_catalogue(monkeypatch)
    pages[PERSON] = page(title="Autorinnen und Autoren", head=f'<link rel="canonical" href="{SITE}/de/author">')
    snapshot = asyncio.run(dtver.download())
    assert {author["external_id"] for author in snapshot.authors} == {"12", "99"}
    assert [(entry.entity_type, entry.external_id) for entry in snapshot.unavailable] == [("person", "10")]
    assert snapshot.texts[0].source_metadata["unavailable_author_profiles"][0]["external_id"] == "10"


def test_single_play_and_english_localization_do_not_invent_translated_text(monkeypatch) -> None:
    pages, calls = install_catalogue(monkeypatch)
    alternate = f"{SITE}/en/theater/marketing-title-1"
    pages[PLAY] = pages[PLAY].replace("</head>", f'<link rel="alternate" hreflang="en" href="{alternate}"></head>')
    pages[alternate] = page(
        '<div class="wysiwyg base--margin-top-2rem"><p>English <em>summary</em>.</p></div>',
        title="Marketing title",
    )
    snapshot = asyncio.run(dtver.download(play_url=PLAY))
    parsed = snapshot.texts[0]
    assert parsed.description_en == "English *summary*."
    assert parsed.titles[0].title == "Marketing title" and parsed.titles[0].language == "en"
    assert parsed.original_title is None and parsed.language is None
    assert f"{SITE}/sitemap.xml" not in calls
    assert len(snapshot.authors) == 1


def test_successful_cli_snapshot_can_be_validated_offline(monkeypatch, tmp_path) -> None:
    install_catalogue(monkeypatch)
    path = tmp_path / "snapshot.json"
    dtver.main(["download", "--limit", "1", "--output", str(path)])
    snapshot = dtver.Catalogue.model_validate_json(path.read_text())
    assert len(snapshot.texts) == 1 and len(snapshot.authors) == 1
    assert json.loads(path.read_text())["texts"][0]["external_id"] == "1"


@pytest.mark.parametrize(("status", "attempts"), [(429, 2), (503, 2), (404, 1)])
def test_transport_retries_only_temporary_errors_and_honors_retry_after(monkeypatch, status, attempts) -> None:
    calls, delays = [], []
    sleep = asyncio.sleep

    async def request(self, session, url):
        calls.append(url)
        await sleep(0)
        if len(calls) == 1:
            headers = CIMultiDictProxy(CIMultiDict({"Retry-After": "3"}))
            raise aiohttp.ClientResponseError(
                aiohttp.RequestInfo(URL(url), "GET", headers), (), status=status, headers=headers
            )
        return b"response", "utf-8"

    async def wait(seconds):
        delays.append(seconds)
        await sleep(0)

    monkeypatch.setattr(dtver._Fetcher, "_request", request)
    monkeypatch.setattr(http, "asyncio", SimpleNamespace(sleep=wait, Lock=asyncio.Lock))
    fetcher = dtver._Fetcher()
    fetcher.robots.parse([])
    fetcher.delay = 0

    async def run():
        async with aiohttp.ClientSession() as session:
            return await fetcher.fetch(session, PLAY)

    if status == 404:
        with pytest.raises(aiohttp.ClientResponseError):
            asyncio.run(run())
    else:
        assert asyncio.run(run()) == "response"
        assert delays == [3]
    assert len(calls) == attempts


@pytest.mark.parametrize("target", ["https://evil.example/metadata", f"{SITE}/blocked"])
def test_redirects_cannot_escape_origin_or_robots_policy(monkeypatch, target) -> None:
    requests = []

    @asynccontextmanager
    async def get(self, url, *, allow_redirects):
        requests.append(url)
        await asyncio.sleep(0)
        yield SimpleNamespace(status=302, headers={"Location": target})

    fetcher = dtver._Fetcher()
    fetcher.robots.parse(["User-agent: *", "Disallow: /blocked"])
    monkeypatch.setattr(aiohttp.ClientSession, "get", get)

    async def run():
        async with aiohttp.ClientSession() as session:
            return await fetcher.fetch(session, PLAY)

    with pytest.raises(ValueError, match=r"origin|robots"):
        asyncio.run(run())
    assert requests == [PLAY]
