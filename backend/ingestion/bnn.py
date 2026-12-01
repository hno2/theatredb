"""Download BNN-authorized articles locally; import offline as unclassified critiques."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
import warnings
from collections.abc import AsyncIterator
from email.utils import formatdate
from http.cookiejar import LoadError, MozillaCookieJar
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode, urljoin, urlsplit

import aiohttp
from markdownify import markdownify
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from sqlmodel import Session, select
from tqdm import tqdm

from backend.crawling.http import Fetcher, parallel
from backend.ingestion.snapshots import write_json
from backend.ingestion.staging import NonEmptyText
from backend.models import Critique, Source
from backend.writes import EntityWriter

SITE = "https://bnn.de"
DEFAULT_DIRECTORY = Path("data/staged/bnn")
DEFAULT_QUERIES = ("theater", "konzert", "oper", "musical", "ballett", "tanz", "rezension", "kritik")
ROWS = 12
REQUEST_INTERVAL = 0.25


class AuthenticationRequiredError(ValueError):
    """No complete article body was delivered; never persist the teaser as full text."""


class NotTextArticleError(ValueError):
    """Recognised non-text page (picture gallery); skipped, not a markup or login failure."""


def check_url(value: str) -> str:
    """Never send subscription cookies outside the exact BNN HTTPS origin."""
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.netloc != "bnn.de" or parts.username or parts.password:
        raise ValueError(f"Expected an https://bnn.de URL: {value}")
    return parts._replace(fragment="").geturl()


class Article(BaseModel):
    """Validated local snapshot, independent of domain records and model decisions."""

    model_config = ConfigDict(extra="forbid")

    external_id: Annotated[str, Field(pattern=r"^[1-9]\d*$")]
    url: NonEmptyText
    title: NonEmptyText
    subtitle: NonEmptyText | None = None
    description: NonEmptyText | None = None
    # write_json omits empty lists, so snapshots must round-trip without them.
    authors: list[NonEmptyText] = []
    published_at: AwareDatetime
    modified_at: AwareDatetime | None = None
    downloaded_at: AwareDatetime
    body: NonEmptyText
    section: NonEmptyText | None = None
    keywords: list[NonEmptyText] = []
    source_metadata: dict

    @field_validator("url")
    @classmethod
    def canonical_url(cls, value: str) -> str:
        """Store canonical article identity without tracking parameters."""
        return urlsplit(check_url(value))._replace(query="").geturl()

    @field_validator("published_at", "modified_at", "downloaded_at")
    @classmethod
    def utc_timestamp(cls, value: dt.datetime | None) -> dt.datetime | None:
        """SQLite drops offsets, so all persisted article timestamps must first be UTC."""
        return value.astimezone(dt.UTC) if value is not None else None


def parse_listing(html: str, url: str) -> tuple[int, list[tuple[str, str]]]:
    """Use reported totals: BNN's visible pager stops before the actual final offset."""
    tree = HTMLParser(html)
    heading = tree.css_first(".section-header__title")
    match = re.match(r"\s*([\d.,\s]+)\s+Ergebnisse?\b", heading.text() if heading else "")
    if match is None:
        raise ValueError("BNN search result count missing; refusing incomplete discovery")
    total = int(re.sub(r"\D", "", match[1]))
    records = []
    for node in tree.css("article[data-url][data-id]"):
        identifier, href = node.attributes["data-id"], node.attributes["data-url"]
        if not identifier or not re.fullmatch(r"[1-9]\d*", identifier) or not href:
            raise ValueError("BNN search result has no valid article identity")
        records.append((identifier, check_url(urljoin(url, href))))
    if len({identifier for identifier, _ in records}) != len(records):
        raise ValueError("BNN search returned duplicate article IDs on one page")
    return total, records


def _names(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return list(dict.fromkeys(name for item in value for name in _names(item)))
    if isinstance(value, dict):
        return _names(value.get("name"))
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    raise ValueError("Invalid BNN author metadata")


def parse_detail(html: str, url: str, *, expected_id: str | None = None) -> Article:
    """Extract the supplied BNN layout, excluding ads, AI summaries and related stories."""
    tree = HTMLParser(html)
    article = tree.css_first("article.article--full")
    if article is None and tree.css_first("article .gallery__content"):
        raise NotTextArticleError("BNN picture gallery has no article text")
    body = article.css_first(".article__body") if article else None
    if article is None or body is None or article.css_first(".paywall, .intro--blured"):
        raise AuthenticationRequiredError(
            "BNN full article unavailable. Export fresh logged-in BNN cookies; check subscription access."
        )
    identifier = article.attributes.get("data-article-id")
    if expected_id is not None and identifier != expected_id:
        raise ValueError("BNN article ID differs from search result")
    structured = []
    for node in tree.css('script[type="application/ld+json"]'):
        # BNN emits raw newlines/tabs inside JSON-LD strings.
        data = json.loads(node.text(), strict=False)
        entries = data if isinstance(data, list) else data.get("@graph", [data])
        structured.extend(entry for entry in entries if str(entry.get("@type", "")).endswith("NewsArticle"))
    if len(structured) != 1:
        raise ValueError("Expected exactly one BNN NewsArticle metadata object")
    metadata = structured[0]
    # iter() yields direct children only, so nested AI summary/related/ads/footer text is skipped.
    paragraphs = [
        markdownify(node.html or "", heading_style="ATX", bullets="-", strip=["a", "img"]).strip()
        for node in body.iter()
        if node.tag in {"p", "h2", "h3", "h4", "blockquote", "ul", "ol"}
    ]
    # Interviews consist only of question/answer blockquotes.
    if not any(paragraphs):
        raise ValueError("BNN article body has no text blocks; markup may have changed")
    canonical = tree.css_first('link[rel="canonical"]')
    headline = article.css_first("h1 .headline") or article.css_first("h1")
    subtitle = article.css_first("h1 .subhead")
    intro = article.css_first(".intro")
    section = tree.css_first('meta[property="article:section"]')
    keywords = metadata.get("keywords", [])
    if isinstance(keywords, str):
        keywords = [word.strip() for word in keywords.split(",") if word.strip()]
    return Article.model_validate(
        {
            "external_id": identifier,
            "url": urljoin(url, canonical.attributes.get("href") or url) if canonical else url,
            "title": (headline.text(separator=" ", strip=True) if headline else "") or metadata.get("headline"),
            "subtitle": (subtitle.text(strip=True) if subtitle else "") or None,
            "description": (intro.text(separator=" ", strip=True) if intro else "")
            or metadata.get("description")
            or None,
            "authors": _names(metadata.get("author")),
            "published_at": metadata.get("datePublished"),
            "modified_at": metadata.get("dateModified"),
            "downloaded_at": dt.datetime.now(dt.UTC),
            "body": "\n\n".join(paragraph for paragraph in paragraphs if paragraph),
            "section": (section.attributes.get("content") if section else None) or None,
            "keywords": keywords,
            "source_metadata": metadata,
        }
    )


def cookie_jar(path: Path) -> aiohttp.CookieJar:
    """Read only BNN cookies from a private Netscape export; never persist or log them."""
    if path.stat().st_mode & 0o077:
        raise ValueError("Cookies file must be private: run chmod 600 on it")
    exported = MozillaCookieJar(str(path))
    try:
        # CookieJar's malformed-line warnings can include credential values.
        with warnings.catch_warnings(action="ignore", category=UserWarning):
            exported.load(ignore_discard=True, ignore_expires=True)
    except LoadError:
        raise ValueError("Invalid Netscape cookies file; export BNN cookies again") from None
    jar = aiohttp.CookieJar()
    for cookie in exported:
        if cookie.domain.lstrip(".") != "bnn.de" or (cookie.expires and cookie.is_expired()):
            continue
        if cookie.value is None:
            raise ValueError("BNN export contains a cookie without a value")
        morsels = SimpleCookie()
        morsels[cookie.name] = cookie.value
        morsels[cookie.name]["domain"] = cookie.domain
        morsels[cookie.name]["path"] = cookie.path or "/"
        morsels[cookie.name]["secure"] = True
        if cookie.expires:
            morsels[cookie.name]["expires"] = formatdate(cookie.expires, usegmt=True)
        jar.update_cookies(morsels)
    if not len(jar):
        raise ValueError("No unexpired bnn.de cookies found in Netscape export")
    return jar


class _Fetcher(Fetcher):
    """Shared same-origin transport; BNN requests start at least REQUEST_INTERVAL apart."""

    def __init__(self) -> None:
        """Share the request interval across concurrent listing and article fetches."""
        super().__init__(SITE, delay=REQUEST_INTERVAL)

    def check_url(self, url: str) -> str:
        """Never send subscription cookies outside the exact BNN HTTPS origin."""
        return check_url(url)

    async def search(
        self, session: aiohttp.ClientSession, query: str, concurrency: int, *, progress: tqdm | None = None
    ) -> AsyncIterator[list[tuple[str, str]]]:
        """Yield result batches of `concurrency` pages, including offsets beyond the visible pager."""

        async def page(start: int) -> tuple[int, list[tuple[str, str]]]:
            url = SITE + "/search?" + urlencode({"q": query, "rows": ROWS, "start": start})
            return parse_listing(await self.fetch(session, url), url)

        seen: set[str] = set()
        total = None
        starts = [0]
        while starts:
            results = []
            for start, (page_total, records) in zip(starts, await parallel(starts, page, concurrency), strict=True):
                if total is not None and page_total != total:
                    raise ValueError("BNN search total changed during download; rerun to resume")
                total = page_total
                if len(records) != min(ROWS, total - start) or seen.intersection(key for key, _ in records):
                    raise ValueError("BNN search pagination is incomplete or repeated; rerun to resume")
                seen.update(key for key, _ in records)
                results.extend(records)
            if progress is not None and progress.total != total:
                progress.total = total
                progress.refresh()
            yield results
            following = starts[-1] + ROWS
            starts = list(range(following, min(total or 0, following + concurrency * ROWS), ROWS))


def _select(
    results: list[tuple[str, str]], seen: set[str], cached: set[str], limit: int | None
) -> list[tuple[str, str]]:
    """Mark new results as seen (up to limit) and return those without a saved snapshot."""
    missing = []
    for identifier, article_url in results:
        if identifier in seen or (limit is not None and len(seen) >= limit):
            continue
        seen.add(identifier)
        if identifier not in cached:
            missing.append((identifier, article_url))
    return missing


async def download(
    directory: Path,
    cookies: Path,
    *,
    queries: list[str] | None = None,
    limit: int | None = None,
    concurrency: int = 4,
) -> int:
    """Resume per-ID snapshots; record query completion without claiming archive completeness."""
    queries = list(dict.fromkeys(queries if queries is not None else DEFAULT_QUERIES))
    if not queries or any(not query.strip() for query in queries) or (limit is not None and limit < 1):
        raise ValueError("Expected nonempty search queries and a positive limit")
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    manifest: dict = {"queries": queries, "completed_queries": [], "complete": False, "limit": limit, "skipped": []}
    write_json(directory / "manifest.json", manifest)
    # Snapshots are written atomically under their validated article ID, so existence means complete.
    cached = {path.stem for path in (directory / "articles").glob("*.json")}
    fetcher = _Fetcher()
    seen: set[str] = set()
    async with aiohttp.ClientSession(
        cookie_jar=cookie_jar(cookies),
        connector=aiohttp.TCPConnector(limit=concurrency),
        timeout=aiohttp.ClientTimeout(total=60),
        headers={"User-Agent": "TheatreDB-BNN/1.0 (authorized local archive)", "Accept": "text/html"},
    ) as session:
        for query in queries:
            result_count = 0
            with tqdm(desc=f"BNN {query}", unit="result") as progress:

                async def article(result: tuple[str, str], progress: tqdm = progress) -> None:
                    identifier, article_url = result
                    try:
                        record = parse_detail(
                            await fetcher.fetch(session, article_url), article_url, expected_id=identifier
                        )
                    except NotTextArticleError:
                        manifest["skipped"].append({"id": identifier, "url": article_url, "reason": "gallery"})
                        progress.write(f"BNN: skipped picture gallery {article_url}")
                        return
                    write_json(directory / "articles" / f"{identifier}.json", record.model_dump(mode="json"))
                    cached.add(identifier)

                async for results in fetcher.search(session, query, concurrency, progress=progress):
                    result_count += len(results)
                    await parallel(_select(results, seen, cached, limit), article, concurrency)
                    progress.update(len(results))
                    progress.set_postfix(articles=len(seen), refresh=False)
                    if limit is not None and len(seen) >= limit:
                        manifest["article_count"] = len(seen)
                        write_json(directory / "manifest.json", manifest)
                        return len(seen)
            manifest["completed_queries"].append({"query": query, "result_count": result_count})
            write_json(directory / "manifest.json", manifest)
    manifest.update(complete=True, article_count=len(seen))
    write_json(directory / "manifest.json", manifest)
    return len(seen)


def ingest_articles(session: Session, records: list[Article], *, progress: tqdm | None = None) -> list[Critique]:
    """Idempotent source-ID import; caller owns transaction and classification stays untouched."""
    if len({record.external_id for record in records}) != len(records):
        raise ValueError("Duplicate BNN article IDs in import")
    writer = EntityWriter(session, actor_id=None)
    source = session.exec(select(Source).where(Source.name == "BNN")).one_or_none()
    if source is None:
        source = writer.create(Source, {"name": "BNN", "base_url": SITE})
    imported = []
    for record in records:
        values = record.model_dump()
        article = session.exec(
            select(Critique).where(Critique.source_id == source.id, Critique.external_id == record.external_id)
        ).one_or_none()
        if article is None:
            article = writer.create(Critique, {"source_id": source.id, **values})
        else:
            for field in ("published_at", "modified_at", "downloaded_at"):
                value = getattr(article, field)
                if value is not None and value.tzinfo is None:
                    setattr(article, field, value.replace(tzinfo=dt.UTC))
            writer.update(article, values)
        imported.append(article)
        if progress is not None:
            progress.update()
    writer.finish()
    return imported


def main(argv: list[str] | None = None) -> None:
    """Keep downloads separate from explicit database writes."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    downloader = commands.add_parser("download")
    downloader.add_argument("--cookies", type=Path, required=True, help="Private Netscape-format BNN cookie export")
    downloader.add_argument("--query", action="append", help="Repeatable; default: theatre/music review terms")
    downloader.add_argument("--limit", type=int, help="Bounded test; manifest remains incomplete")
    downloader.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    downloader.add_argument("--concurrency", type=int, default=4)
    page = commands.add_parser("page", help="Extract a locally saved, unlocked article without network access")
    page.add_argument("--html", type=Path, required=True)
    page.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    importer = commands.add_parser("import")
    importer.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    args = parser.parse_args(argv)
    if args.command == "download":
        count = asyncio.run(
            download(args.directory, args.cookies, queries=args.query, limit=args.limit, concurrency=args.concurrency)
        )
        print(f"BNN: {count} unclassified articles ready in {args.directory}; see manifest.json for search coverage")
    elif args.command == "page":
        html = args.html.read_text(encoding="utf-8")
        tree = HTMLParser(html)
        canonical = tree.css_first('link[rel="canonical"]')
        url = canonical.attributes.get("href") if canonical else None
        if not url:
            raise ValueError("Saved BNN HTML has no canonical URL")
        record = parse_detail(html, url)
        write_json(args.directory / "articles" / f"{record.external_id}.json", record.model_dump(mode="json"))
        print(f"Extracted BNN article {record.external_id}")
    else:
        from backend.user_management import get_session, init_db  # ruff: ignore[import-outside-top-level]

        paths = sorted((args.directory / "articles").glob("*.json"))
        if not paths:
            raise ValueError("No BNN article snapshots found")
        records = [Article.model_validate_json(path.read_text(encoding="utf-8")) for path in paths]
        init_db()
        with get_session() as session:
            with tqdm(total=len(records), desc="BNN import", unit="article") as progress:
                imported = ingest_articles(session, records, progress=progress)
            session.commit()
        print(f"Imported {len(imported)} BNN articles as private, unclassified critiques")


if __name__ == "__main__":
    main()
