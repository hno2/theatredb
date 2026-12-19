"""Download Nachtkritik articles, roundup excerpts and comments into local snapshots."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp
from markdownify import markdownify
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode as Node

from backend.crawling.http import Fetcher
from backend.ingestion.snapshots import write_json

SITE = "https://nachtkritik.de"
DEFAULT_DIRECTORY = Path("data/staged/nachtkritik")


def parse_listing(html: str, url: str) -> tuple[list[str], str | None]:
    """Return only archive entries and the explicit next page, rejecting unknown layouts."""
    tree = HTMLParser(html)
    listing = tree.css_first("main .nk-list.nachtkritiken")
    if listing is None:
        raise ValueError(f"Nachtkritik archive listing missing at {url}")
    links = []
    for selector in (".leading a[href]", ".sec-list .sec-item-content > a[href]", ".items-more .title a[href]"):
        links.extend(urljoin(url, node.attributes["href"]) for node in listing.css(selector))
    if not links or len(set(links)) != len(links):
        raise ValueError(f"Nachtkritik archive is empty or contains duplicate entries at {url}")
    counter = listing.css_first(".pages_counter .counter")
    match = re.fullmatch(r"\s*Seite\s+(\d+)\s+von\s+(\d+)\s*", counter.text() if counter else "")
    if match is None or not 1 <= int(match[1]) <= int(match[2]):
        raise ValueError(f"Nachtkritik archive page count missing at {url}")
    next_page = listing.css_first('.pagination a[aria-label="Go to next page"]')
    if (int(match[1]) < int(match[2])) != bool(next_page):
        raise ValueError(f"Nachtkritik archive pagination is inconsistent at {url}")
    return links, urljoin(url, next_page.attributes["href"]) if next_page else None


def _text(html: str) -> str:
    return markdownify(html, strip=["a", "img"], heading_style="ATX").strip()


def _article_id(tree: HTMLParser, url: str) -> str:
    identifiers = []
    for script in tree.css('script[type="application/ld+json"]'):
        data = json.loads(script.text())
        entries = data.get("@graph", []) if isinstance(data, dict) else []
        for item in entries:
            if isinstance(item, dict) and item.get("@type") == "Article":
                match = re.search(r"/article/([0-9]+)$", str(item.get("@id", "")))
                if match:
                    identifiers.append(match[1])
    if len(identifiers) != 1:
        raise ValueError(f"Expected one Nachtkritik article ID at {url}")
    return identifiers[0]


def _segments(body: Node, url: str) -> tuple[list[str], list[dict]]:
    paragraphs, roundup = [], []
    in_roundup = False
    for node in body.iter():
        if node.tag == "p" and "text_rundschau" in (node.attributes.get("class") or "").split():
            in_roundup = True
            continue
        if node.tag not in {"p", "h2", "h3", "h4", "blockquote", "ul", "ol"}:
            continue
        if node.css_first(".article-spenden"):
            break
        text = _text(node.html or "")
        if text:
            if in_roundup:
                roundup.append(
                    {"body": text, "links": [urljoin(url, link.attributes["href"]) for link in node.css("a[href]")]}
                )
            else:
                paragraphs.append(text)
    if not paragraphs:
        raise ValueError(f"Nachtkritik article body is empty at {url}")
    return paragraphs, roundup


def _comments(tree: HTMLParser, url: str) -> list[dict]:
    comments = []
    for node in tree.css('#comments-list div[id^="comment-item-"]'):
        identifier = (node.attributes.get("id") or "").removeprefix("comment-item-")
        content = node.css_first(f"#comment-body-{identifier}")
        author = node.css_first('[itemprop="author"] [itemprop="name"]')
        published = node.css_first('time[itemprop="datePublished"]')
        heading = node.css_first(".comment-title")
        if not identifier.isdecimal() or content is None or published is None:
            raise ValueError(f"Invalid Nachtkritik comment at {url}")
        comments.append(
            {
                "external_id": identifier,
                "url": f"{url}#comment-{identifier}",
                "title": heading.text(strip=True) if heading else None,
                "author": author.text(strip=True) if author else None,
                "published_at": published.attributes.get("datetime"),
                "body": _text(content.html or ""),
            }
        )
    comments_list = tree.css_first("#comments")
    if comments_list and re.search(r"jcomments\.showPage\([^)]*,\s*[1-9]\d*\s*\)", comments_list.html or ""):
        raise ValueError(f"Paginated Nachtkritik comments require additional pages at {url}")
    return comments


def parse_detail(html: str, url: str) -> dict:
    """Keep the original article, each roundup paragraph and each comment separate."""
    tree = HTMLParser(html)
    page = tree.css_first(".page.nachtkritiken")
    body = page.css_first(".body") if page else None
    title = page.css_first(".page-header h2") if page else None
    intro = page.css_first(".intro") if page else None
    if page is None or body is None or title is None or intro is None:
        raise ValueError(f"Nachtkritik article layout missing at {url}")
    identifier = _article_id(tree, url)
    paragraphs, roundup = _segments(body, url)

    author = intro.css_first(".text_autor")
    subtitle = intro.css_first(".text_titel")
    date = intro.css_first(".text_datum")
    return {
        "external_id": identifier,
        "url": url,
        "title": title.text(separator=" ", strip=True),
        "subtitle": subtitle.text(separator=" ", strip=True) if subtitle else None,
        "author": author.text(separator=" ", strip=True).removeprefix("Von ") if author else None,
        "date_text": date.text(separator=" ", strip=True) if date else None,
        "introduction": _text(intro.html or ""),
        "body": "\n\n".join(paragraphs),
        "roundup": roundup,
        "comments": _comments(tree, url),
        "downloaded_at": dt.datetime.now(dt.UTC).isoformat(),
    }


async def download(directory: Path, *, limit: int | None = None) -> int:
    """Download archive pages and their articles; never claim a bounded run is complete."""
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    fetcher = Fetcher(SITE, delay=0.25)
    listing_url: str | None = SITE + "/nachtkritiken"
    seen_pages: set[str] = set()
    seen_articles: set[str] = set()
    seen_ids: set[str] = set()
    count = 0
    write_json(directory / "manifest.json", {"complete": False, "article_count": count})
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=60), headers={"User-Agent": "TheatreDB-Nachtkritik/1.0"}
    ) as session:
        while listing_url:
            listing_url = fetcher.check_url(listing_url)
            if listing_url in seen_pages:
                raise ValueError(f"Repeated Nachtkritik archive page: {listing_url}")
            seen_pages.add(listing_url)
            urls, next_page = parse_listing(await fetcher.fetch(session, listing_url), listing_url)
            for raw_url in urls:
                article_url = fetcher.check_url(raw_url)
                if urlsplit(article_url).path.count("/") < 3 or not urlsplit(article_url).path.startswith(
                    "/nachtkritiken/"
                ):
                    raise ValueError(f"Unexpected Nachtkritik article URL: {article_url}")
                if article_url in seen_articles:
                    raise ValueError(f"Repeated Nachtkritik archive article: {article_url}")
                seen_articles.add(article_url)
                record = parse_detail(await fetcher.fetch(session, article_url), article_url)
                if record["external_id"] in seen_ids:
                    raise ValueError(f"Repeated Nachtkritik article ID: {record['external_id']}")
                seen_ids.add(record["external_id"])
                write_json(directory / "articles" / f"{record['external_id']}.json", record)
                count += 1
                write_json(directory / "manifest.json", {"complete": False, "article_count": count})
                if limit is not None and count >= limit:
                    return count
            listing_url = next_page
    write_json(directory / "manifest.json", {"complete": True, "article_count": count})
    return count


def main() -> None:
    """Download a bounded or complete archive into local snapshots."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    count = asyncio.run(download(args.directory, limit=args.limit))
    print(f"Downloaded {count} Nachtkritik articles to {args.directory}; see manifest.json for coverage")


if __name__ == "__main__":
    main()
