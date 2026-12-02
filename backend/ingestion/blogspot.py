"""Download both Karlsruhe theatre blogs locally, without classification or database writes."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode, urlsplit

import aiohttp
from markdownify import markdownify
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from tqdm import tqdm

from backend.crawling.http import Fetcher, parallel
from backend.ingestion.snapshots import write_json
from backend.ingestion.staging import NonEmptyText

BLOGS = {
    "badisches-staatstheater-karlsruhe": "https://badisches-staatstheater-karlsruhe.blogspot.com",
    "basta-ka": "https://basta-ka.blogspot.com",
}
DEFAULT_DIRECTORY = Path("data/staged/blogspot")
PAGE_SIZE = 25


def check_url(value: str) -> str:
    """Keep canonical post URLs on the two supported HTTPS origins."""
    parts = urlsplit(value)
    if f"{parts.scheme}://{parts.netloc}" not in BLOGS.values():
        raise ValueError(f"Expected a supported Blogspot HTTPS URL: {value}")
    return parts._replace(query="", fragment="").geturl()


class Post(BaseModel):
    """Feed metadata, independent of any future critique decision or entity mapping."""

    model_config = ConfigDict(extra="forbid")

    external_id: Annotated[str, Field(pattern=r"^[1-9]\d*$")]
    url: NonEmptyText
    title: NonEmptyText
    authors: list[NonEmptyText] = []
    published_at: AwareDatetime
    modified_at: AwareDatetime
    keywords: list[NonEmptyText] = []
    source_metadata: dict

    @field_validator("url")
    @classmethod
    def canonical_url(cls, value: str) -> str:
        """Drop tracking/mobile parameters without merging the two sources."""
        return check_url(value)

    @field_validator("published_at", "modified_at")
    @classmethod
    def utc_timestamp(cls, value: dt.datetime) -> dt.datetime:
        """Normalize source offsets before snapshots are persisted."""
        return value.astimezone(dt.UTC)


class Article(Post):
    """Complete post snapshot; deliberately has no classification or domain links."""

    downloaded_at: AwareDatetime
    body: NonEmptyText


def parse_listing(data: str, url: str) -> tuple[int, list[Post]]:
    """Read Blogger's paginated JSON feed, using it for discovery, not full text."""
    site = check_url(url).removesuffix("/feeds/posts/default")
    feed = json.loads(data)["feed"]
    blog_id = feed["id"]["$t"]
    if re.fullmatch(r"tag:blogger\.com,1999:blog-[1-9]\d*", blog_id) is None:
        raise ValueError("Invalid Blogger feed identity")
    total = int(feed["openSearch$totalResults"]["$t"])
    if total < 0:
        raise ValueError("Invalid Blogger post count")
    posts = []
    for entry in feed.get("entry", []):
        identifier = entry["id"]["$t"]
        if not identifier.startswith(blog_id + ".post-"):
            raise ValueError("Blogger post belongs to a different feed")
        links = [link["href"] for link in entry["link"] if link["rel"] == "alternate"]
        if len(links) != 1 or not check_url(links[0]).startswith(site + "/"):
            raise ValueError("Expected one same-blog post URL")
        posts.append(
            Post(
                external_id=identifier.removeprefix(blog_id + ".post-"),
                url=links[0],
                title=entry["title"]["$t"],
                authors=[author["name"]["$t"] for author in entry.get("author", [])],
                published_at=entry["published"]["$t"],
                modified_at=entry["updated"]["$t"],
                keywords=[category["term"] for category in entry.get("category", [])],
                source_metadata={"blog_url": site, "blogger_id": identifier, "blog_title": feed["title"]["$t"]},
            )
        )
    return total, posts


def parse_detail(html: str, post: Post) -> Article:
    """Extract the full post, excluding Blogger navigation, comments and sharing controls."""
    tree = HTMLParser(html)
    canonical = tree.css_first('link[rel="canonical"]')
    if canonical is None or check_url(canonical.attributes.get("href") or "") != post.url:
        raise ValueError("Blogger canonical URL differs from feed post")
    bodies = tree.css(".post-body")
    if len(bodies) != 1 or bodies[0].attributes.get("id") != f"post-body-{post.external_id}":
        raise ValueError("Expected exactly one full Blogger post matching the feed ID")
    body = bodies[0]
    for node in body.css("script, style, iframe, object, embed, img, .jump-link"):
        node.decompose()
    text = markdownify(body.html or "", heading_style="ATX", bullets="-", strip=["a", "img"]).strip()
    if not text:
        raise ValueError(f"Blogger post has no text: {post.url}")
    return Article(**post.model_dump(), downloaded_at=dt.datetime.now(dt.UTC), body=text)


class _Fetcher(Fetcher):
    def __init__(self, site: str) -> None:
        """Reuse bounded requests, same-origin redirects, spacing and retries."""
        super().__init__(site, delay=0.25, accept=("html", "json"))

    async def save_article(self, session: aiohttp.ClientSession, post: Post, destination: Path) -> None:
        """Validate existing snapshots or atomically save the full post."""
        path = destination / "articles" / f"{post.external_id}.json"
        if path.exists():
            cached = Article.model_validate_json(path.read_text(encoding="utf-8"))
            if cached.external_id != post.external_id or cached.url != post.url:
                raise ValueError(f"Blogger snapshot identity mismatch: {path}")
            return
        record = parse_detail(await self.fetch(session, post.url), post)
        write_json(path, record.model_dump(mode="json"))


async def download(
    directory: Path = DEFAULT_DIRECTORY,
    *,
    blogs: list[str] | None = None,
    limit: int | None = None,
    concurrency: int = 4,
) -> int:
    """Resume per-blog, per-ID snapshots; a limit applies separately to each blog."""
    selected = list(dict.fromkeys(BLOGS if blogs is None else blogs))
    if not selected or any(blog not in BLOGS for blog in selected):
        raise ValueError("Expected at least one supported blog")
    if (limit is not None and limit < 1) or concurrency < 1:
        raise ValueError("Limit and concurrency must be positive")
    count = 0
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=60),
        connector=aiohttp.TCPConnector(limit=concurrency),
        headers={"User-Agent": "TheatreDB-Blogspot/1.0 (local archive)"},
    ) as session:
        for blog in selected:
            site = BLOGS[blog]
            destination = directory / blog
            manifest = {"blog_url": site, "complete": False, "article_count": 0, "limit": limit}
            write_json(destination / "manifest.json", manifest)
            fetcher = _Fetcher(site)
            seen: set[str] = set()
            total = None
            start = 1
            with tqdm(desc=blog, unit="post") as progress:

                async def article(post: Post, destination: Path = destination, fetcher: _Fetcher = fetcher) -> None:
                    await fetcher.save_article(session, post, destination)

                while True:
                    size = min(PAGE_SIZE, limit - len(seen)) if limit is not None else PAGE_SIZE
                    url = (
                        site
                        + "/feeds/posts/default?"
                        + urlencode({"alt": "json", "start-index": start, "max-results": size})
                    )
                    page_total, posts = parse_listing(await fetcher.fetch(session, url), url)
                    if total not in (None, page_total):
                        raise ValueError("Blogger post count changed during download; rerun to resume")
                    total = page_total
                    identifiers = {post.external_id for post in posts}
                    if (
                        len(posts) != min(size, total - start + 1)
                        or len(identifiers) != len(posts)
                        or seen.intersection(identifiers)
                    ):
                        raise ValueError("Blogger pagination is incomplete or repeated; rerun to resume")
                    progress.total = min(total, limit) if limit is not None else total
                    await parallel(posts, article, concurrency, progress=progress)
                    seen.update(identifiers)
                    manifest["article_count"] = len(seen)
                    write_json(destination / "manifest.json", manifest)
                    start += len(posts)
                    if start > total or (limit is not None and len(seen) >= limit):
                        break
            manifest["complete"] = limit is None
            write_json(destination / "manifest.json", manifest)
            count += len(seen)
    return count


def main(argv: list[str] | None = None) -> None:
    """Expose download only; mapping and database import are intentionally deferred."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    downloader = commands.add_parser("download")
    downloader.add_argument("--blog", action="append", choices=BLOGS, help="Repeatable; default: both blogs")
    downloader.add_argument("--limit", type=int, help="Maximum posts per blog; leaves manifests incomplete")
    downloader.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    downloader.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args(argv)
    count = asyncio.run(download(args.directory, blogs=args.blog, limit=args.limit, concurrency=args.concurrency))
    print(f"Blogspot: {count} unclassified posts ready in {args.directory}; no database records written")


if __name__ == "__main__":
    main()
