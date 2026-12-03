import asyncio
import datetime as dt
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from alembic import command
from sqlalchemy import inspect
from sqlmodel import Session, SQLModel, create_engine, select
from yarl import URL

from backend.ingestion import bnn
from backend.models import Critique, Source
from backend.scd2 import SCD2History
from backend.user_management import alembic_config


def article_html(identifier="1", *, locked=False, canonical=None):
    metadata = {
        "@type": "NewsArticle",
        "headline": "Search headline",
        "author": [{"@type": "Person", "name": "First Author"}, {"name": "Second Author"}],
        "datePublished": "2026-11-30T10:01:00+01:00",
        "dateModified": "2026-11-30T11:00:00+01:00",
        "keywords": "Theater, Musik",
        "isAccessibleForFree": False,
    }
    return f"""
        <link rel="canonical" href="{canonical or f"https://bnn.de/kultur/article-{identifier}"}">
        <meta property="article:section" content="Kultur">
        <script type="application/ld+json">{json.dumps(metadata)}</script>
        <article class="article--full" data-article-id="{identifier}">
          <section class="article__standfirst">
            <h1><div class="subhead">A premiere</div><div class="headline">Full headline</div></h1>
            <p class="intro">Article lead.</p>
            {'<section class="paywall">Subscribe</section>' if locked else ""}
          </section>
          <section class="article__body">
            <figure><figcaption>Photo caption</figcaption></figure>
            <aside><p>Share and author controls</p></aside>
            <div class="ai-summary"><p>AI summary</p></div>
            <p>First <a href="/reference">paragraph</a> <strong>bold</strong> <em>it</em>.<img src="x.jpg"></p>
            <div class="section--inline"><p>Related article</p></div>
            <h2>Second scene</h2><p>Final paragraph.</p>
            <footer><p>Newsletter</p></footer>
          </section>
        </article>"""


def search_html(total, identifiers):
    return f'<h2 class="section-header__title">{total:,} Ergebnisse</h2>' + "".join(
        f'<article data-id="{identifier}" data-url="/kultur/article-{identifier}"></article>'
        for identifier in identifiers
    )


def test_full_text_and_metadata_exclude_surrounding_content():
    record = bnn.parse_detail(article_html(), "https://bnn.de/kultur/article-1", expected_id="1")
    assert record.title == "Full headline"
    assert record.subtitle == "A premiere"
    assert record.description == "Article lead."
    assert record.authors == ["First Author", "Second Author"]
    assert record.published_at == dt.datetime(2026, 11, 30, 9, 1, tzinfo=dt.UTC)
    assert record.modified_at == dt.datetime(2026, 11, 30, 10, tzinfo=dt.UTC)
    assert record.body == "First paragraph **bold** *it*.\n\n## Second scene\n\nFinal paragraph."
    assert record.section == "Kultur"
    assert record.keywords == ["Theater", "Musik"]
    assert record.source_metadata["isAccessibleForFree"] is False


@pytest.mark.parametrize(
    ("html", "message"),
    [
        (article_html(locked=True), "full article unavailable"),
        (article_html().replace("article__body", "changed-body"), "full article unavailable"),
        (article_html("2"), "ID differs"),
        (article_html(canonical="https://other.example/article"), "Expected an https://bnn.de URL"),
        (
            article_html().replace("<p>", "<div>").replace("</p>", "</div>").replace("h2>", "div>"),
            "no text blocks",
        ),
    ],
)
def test_inaccessible_or_misidentified_articles_fail(html, message):
    with pytest.raises(ValueError, match=message):
        bnn.parse_detail(html, "https://bnn.de/kultur/article-1", expected_id="1")


def test_cookie_export_is_private_scoped_and_expiry_aware(tmp_path):
    path = tmp_path / "cookies.txt"
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.bnn.de\tTRUE\t/\tTRUE\t0\tbnn_session\tlocal-test-value\n"
        ".bnn.de\tTRUE\t/\tTRUE\t1\texpired\told\n"
        ".other.example\tTRUE\t/\tTRUE\t0\tother\tunrelated\n"
    )
    path.chmod(0o600)

    async def verify():
        jar = await _load_cookies(path)
        assert dict(jar.filter_cookies(URL(bnn.SITE)))["bnn_session"].value == "local-test-value"
        assert len(jar) == 1
        assert not jar.filter_cookies(URL("https://other.example"))
        assert not jar.filter_cookies(URL("http://bnn.de"))

    asyncio.run(verify())
    path.chmod(0o644)
    with pytest.raises(ValueError, match="chmod 600"):
        asyncio.run(_load_cookies(path))


async def _load_cookies(path):  # ruff: ignore[unused-async] - CookieJar requires a running event loop.
    return bnn.cookie_jar(path)


@pytest.mark.parametrize(
    "content",
    [
        "invalid export containing SECRET\n",
        "# Netscape HTTP Cookie File\n.bnn.de\tTRUE\t/\tTRUE\tSECRET\tsession\tSECRET\n",
    ],
)
def test_invalid_cookie_export_does_not_expose_contents(tmp_path, content):
    path = tmp_path / "cookies.txt"
    path.write_text(content)
    path.chmod(0o600)
    with pytest.raises(ValueError, match="Invalid Netscape") as error:
        asyncio.run(_load_cookies(path))
    assert "SECRET" not in str(error.value)


def test_download_passes_visible_500_result_cap_deduplicates_and_resumes(tmp_path, monkeypatch):
    requests = []

    def fetch(_session, url):
        requests.append(url)
        parts = urlsplit(url)
        if parts.path == "/search":
            start = int(parse_qs(parts.query)["start"][0])
            return search_html(505, range(start + 1, min(start + bnn.ROWS, 505) + 1))
        return article_html(parts.path.rsplit("-", 1)[1])

    monkeypatch.setattr(bnn._Fetcher, "fetch", AsyncMock(side_effect=fetch))
    monkeypatch.setattr(bnn, "cookie_jar", lambda _path: aiohttp.CookieJar())
    assert asyncio.run(bnn.download(tmp_path, Path("unused"), queries=["theater", "musik"])) == 505
    assert any("start=504" in url for url in requests)
    assert len([url for url in requests if "/kultur/" in url]) == 505
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["complete"] is True
    assert manifest["completed_queries"] == [
        {"query": "theater", "result_count": 505},
        {"query": "musik", "result_count": 505},
    ]
    requests.clear()
    assert asyncio.run(bnn.download(tmp_path, Path("unused"), queries=["theater"], limit=1)) == 1
    assert all("/search?" in url for url in requests)
    assert json.loads((tmp_path / "manifest.json").read_text())["complete"] is False


def test_news_article_subtypes_and_empty_optional_text_are_accepted():
    assert bnn.parse_detail(article_html().replace("Search headline", "Search\theadline"), bnn.SITE)
    for subtype in ("OpinionNewsArticle", "ReviewNewsArticle"):
        html = article_html().replace('"NewsArticle"', f'"{subtype}"')
        assert bnn.parse_detail(html, bnn.SITE).source_metadata["@type"] == subtype
    html = (
        article_html().replace("Article lead.", " ").replace("A premiere", "").replace('content="Kultur"', 'content=""')
    )
    record = bnn.parse_detail(html.replace('"First Author"', '" "'), bnn.SITE)
    assert (record.description, record.subtitle, record.section) == (None, None, None)
    assert record.authors == ["Second Author"]
    interview = '<blockquote class="statement">Question?</blockquote><blockquote>Answer.</blockquote>'
    html = article_html().replace("<p>", "<div>").replace("</p>", "</div>").replace("<h2>Second scene</h2>", interview)
    assert bnn.parse_detail(html, bnn.SITE).body == "> Question?\n\n> Answer."


def test_snapshot_without_keywords_or_authors_round_trips(tmp_path):
    record = bnn.parse_detail(
        article_html().replace('"Theater, Musik"', '""').replace('"author"', '"creator"'), bnn.SITE
    )
    path = tmp_path / "1.json"
    bnn.write_json(path, record.model_dump(mode="json"))
    assert "keywords" not in json.loads(path.read_text())
    restored = bnn.Article.model_validate_json(path.read_text())
    assert restored.keywords == [] and restored.authors == []


def test_download_skips_picture_galleries(tmp_path, monkeypatch):
    gallery = '<article data-article-id="2"><section class="gallery__content">Photos</section></article>'

    def fetch(_session, url):
        if "/search?" in url:
            return search_html(3, [1, 2, 3])
        return gallery if url.endswith("-2") else article_html(url.rsplit("-", 1)[1])

    monkeypatch.setattr(bnn._Fetcher, "fetch", AsyncMock(side_effect=fetch))
    monkeypatch.setattr(bnn, "cookie_jar", lambda _path: aiohttp.CookieJar())
    assert asyncio.run(bnn.download(tmp_path, Path("unused"), queries=["theater"])) == 3
    assert sorted(path.stem for path in (tmp_path / "articles").glob("*.json")) == ["1", "3"]
    assert [entry["id"] for entry in json.loads((tmp_path / "manifest.json").read_text())["skipped"]] == ["2"]


def test_authentication_failure_preserves_completed_files_and_never_saves_teaser(tmp_path, monkeypatch):
    def fetch(_session, url):
        if "/search?" in url:
            return search_html(2, [1, 2])
        return article_html(url.rsplit("-", 1)[1], locked=url.endswith("-2"))

    monkeypatch.setattr(bnn._Fetcher, "fetch", AsyncMock(side_effect=fetch))
    monkeypatch.setattr(bnn, "cookie_jar", lambda _path: aiohttp.CookieJar())
    with pytest.raises(bnn.AuthenticationRequiredError):
        asyncio.run(bnn.download(tmp_path, Path("unused"), queries=["theater"]))
    assert (tmp_path / "articles" / "1.json").exists()
    assert not (tmp_path / "articles" / "2.json").exists()
    assert json.loads((tmp_path / "manifest.json").read_text())["complete"] is False


@pytest.mark.parametrize("failure", ["repeated", "truncated", "changed-total", "missing-count"])
def test_search_refuses_incomplete_or_unstable_pagination(monkeypatch, failure):
    def fetch(_session, url):
        start = int(parse_qs(urlsplit(url).query)["start"][0])
        if not start:
            return search_html(13, range(1, 13))
        return {
            "repeated": search_html(13, [1]),
            "truncated": search_html(13, []),
            "changed-total": search_html(14, [13, 14]),
            "missing-count": "<html>Access denied</html>",
        }[failure]

    async def discover():
        async with aiohttp.ClientSession() as session:
            return [batch async for batch in bnn._Fetcher().search(session, "theater", 2)]

    monkeypatch.setattr(bnn._Fetcher, "fetch", AsyncMock(side_effect=fetch))
    with pytest.raises(ValueError):
        asyncio.run(discover())


def test_redirect_cannot_send_subscription_cookies_to_another_origin():
    async def fetch():
        client = MagicMock(spec=aiohttp.ClientSession)
        client.get.return_value.__aenter__.return_value = MagicMock(
            status=302, headers={"Location": "https://other.example/collect"}
        )
        with pytest.raises(ValueError, match=r"Expected an https://bnn\.de URL"):
            await bnn._Fetcher().fetch(client, bnn.SITE + "/article")
        client.get.assert_called_once_with(bnn.SITE + "/article", allow_redirects=False)

    asyncio.run(fetch())


def test_import_is_idempotent_updates_by_id_and_preserves_classification():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    record = bnn.parse_detail(article_html(), bnn.SITE + "/kultur/article-1")
    with Session(engine) as session:
        original = bnn.ingest_articles(session, [record])[0]
        session.commit()
        assert original.is_review is None
        identifier = original.id
        bnn.ingest_articles(session, [record])
        session.commit()
        assert len(session.exec(select(SCD2History).where(SCD2History.entity_name == "critique")).all()) == 1
        original.is_review = True
        changed = record.model_copy(update={"url": bnn.SITE + "/kultur/new-slug", "body": "Updated article."})
        updated = bnn.ingest_articles(session, [changed])[0]
        session.commit()
        assert updated.id == identifier and updated.is_review is True
        assert updated.url.endswith("/new-slug") and updated.body == "Updated article."
        assert len(session.exec(select(Critique)).all()) == 1
        assert session.exec(select(Source)).one().name == "BNN"
        assert len(session.exec(select(SCD2History).where(SCD2History.entity_name == "critique")).all()) == 2
    engine.dispose()


def test_critique_migration_preserves_existing_source_and_matches_model(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0020")
    with Session(engine) as session:
        session.add(Source(name="Existing"))
        session.commit()
    with engine.begin() as connection:
        config = alembic_config(connection)
        command.upgrade(config, "f68d712b6aeb")
        assert "critique" in inspect(connection).get_table_names()
        assert {column["name"] for column in inspect(connection).get_columns("critique")} == set(
            SQLModel.metadata.tables["critique"].columns.keys()
        )
        command.downgrade(config, "0020")
        assert "critique" not in inspect(connection).get_table_names()
    with Session(engine) as session:
        assert session.exec(select(Source)).one().name == "Existing"
    engine.dispose()
