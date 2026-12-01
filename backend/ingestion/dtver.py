"""Download DTVer's public catalogue metadata; import offline through publisher reconciliation."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import xml.etree.ElementTree as ET  # ruff: ignore[suspicious-xml-etree-import]
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import aiohttp
from pydantic import BaseModel, ConfigDict, Field, model_validator
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode as Node
from sqlmodel import Session
from tqdm import tqdm

from backend.crawling.http import Fetcher, parallel
from backend.ingestion.configurable import FieldRule, extract_field
from backend.ingestion.publishers import PublisherText, ingest_text_metadata
from backend.ingestion.scraper_utils import parse_duration_minutes
from backend.ingestion.snapshots import write_json
from backend.ingestion.staging import HttpURL, NonEmptyText, StagedTextTitle
from backend.reconciliation import normalize

SITE = "https://www.dtver.de"
SOURCE = "Deutscher Theaterverlag"
DEFAULT_OUTPUT = Path("data/staged/dtver/catalogue.json")
USER_AGENT = "TheatreDB-DTVer/1.0"
LOG = logging.getLogger(__name__)
PLAY = re.compile(r"/de/theater/[\w-]+-([1-9]\d*)$")
AUTHOR = re.compile(r"/de/author/[\w-]+-([1-9]\d*)$")
CATEGORY = re.compile(r"/de/theater/kategorie/[\w-]+-([1-9]\d*)$")
DIRECTORY = re.compile(r"/de/author(?:/index/index/char/[a-z])?$")
PAGE = re.compile(r"(/de/theater/kategorie/[\w-]+-[1-9]\d*)/page/([1-9]\d*)$")
LANGUAGES = {
    "deutsch": "de",
    "englisch": "en",
    "französisch": "fr",
    "spanisch": "es",
    "italienisch": "it",
    "niederländisch": "nl",
    "luxemburgisch": "lb",
}
_TITLED_SOURCE = (
    r"(?:nach|(?:übersetzung\s+und\s+)?bearbeitung)\s+(?:dem|des|der)\s+"
    r'(?P<medium>roman|theaterstücks?|märchen|films?)\s+["„](?P<source_title>[^"“”]+)["“”]\s+von'
)
_SOURCE_TITLE = re.compile(_TITLED_SOURCE, re.IGNORECASE)
_CREDIT_MARKER = re.compile(
    r"(?P<combined>(?:(?:ins\s+deutsche\s+)?(?:übertragen|übersetzt)\s+und\s+bearbeitet"
    r"|übersetzung\s+und\s+bearbeitung)\s+von)"
    r"|(?P<text_music>(?:text\s+und\s+musik|musik\s+und\s+text)\s+von)"
    r"|(?P<translator>(?:(?:in|basierend auf)\s+(?:der|einer|neuer)\s+)?(?:neu)?(?:übersetzung|übertragung)\s+von"
    r"|(?:übersetzung\s+)?aus\s+dem\s+\w+\s+von"
    r"|(?:aus\s+dem\s+\w+\s+)?(?:übersetzt|übertragen)\s+von|deutsch\s+von)"
    r"|(?P<adapter>(?:(?:in|ind)\s+(?:der|einer)\s+)?(?:neue\s+|neu)?bearbeitung\s+von"
    r"|(?:bearbeitet|dramatisiert)\s+von|(?:bühnen)?fassung\s+von)"
    r"|(?P<composer>(?:mit\s+)?musik\s+von)|(?P<lyricist>(?:lied)?texte\s+von)"
    rf"|(?P<source>{_TITLED_SOURCE}|\b(?:frei\s+)?nach(?:\s+(?:dem|der|einem|einer)\s+"
    r"(?:roman|märchen|stück|film|erzählung|vorlage|idee)\s+von|\s+motiven\s+von)?)"
    r"|(?P<author>^.*?\bvon)\b",
    re.IGNORECASE,
)


class UnavailableRecord(BaseModel):
    """Explicit source withdrawals, not successful text or person observations."""

    model_config = ConfigDict(extra="forbid")
    entity_type: Literal["text", "person"]
    url: HttpURL
    external_id: NonEmptyText
    reason: NonEmptyText
    listings: list[dict] = Field(default_factory=list)


class Catalogue(BaseModel):
    """Keep author biographies and category membership even for entries without plays."""

    model_config = ConfigDict(extra="forbid")

    texts: list[PublisherText] = Field(min_length=1)
    authors: list[dict] = Field(default_factory=list)
    categories: list[dict] = Field(default_factory=list)
    unavailable: list[UnavailableRecord] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_texts(self) -> Catalogue:
        """A DTVer product ID is independent of its mutable title slug and order number."""
        identifiers = [record.external_id for record in self.texts] + [
            entry.external_id for entry in self.unavailable if entry.entity_type == "text"
        ]
        if None in identifiers or len(set(identifiers)) != len(identifiers):
            raise ValueError("DTVer snapshot has missing or duplicate play IDs")
        for record in self.texts:
            if identity(record.url, PLAY) != record.external_id:
                raise ValueError("DTVer play URL does not match its ID")
        for entry in self.unavailable:
            pattern = PLAY if entry.entity_type == "text" else AUTHOR
            if identity(entry.url, pattern) != entry.external_id:
                raise ValueError("Unavailable DTVer URL does not match its ID")
        return self


def safe_url(value: str, base: str = SITE) -> str:
    """Allow only public same-origin reads, including each redirect."""
    url = urljoin(base, value)
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.dtver.de" or parts.username or parts.password:
        raise ValueError(f"URL outside DTVer origin: {url}")
    return parts._replace(fragment="").geturl()


def identity(url: str, pattern: re.Pattern[str]) -> str:
    """Extract the numeric source identity, never the SKU or title."""
    parts = urlsplit(safe_url(url))
    match = pattern.fullmatch(parts.path)
    if not match or parts.query:
        raise ValueError(f"Invalid DTVer identity URL: {url}")
    return match[1]


def _text(node: Node | None) -> str:
    return " ".join(node.text(separator=" ", strip=True).split()) if node is not None else ""


def _attribute(node: Node, name: str) -> str:
    value = node.attributes.get(name)
    if not value:
        raise ValueError(f"DTVer {node.tag} has no {name}")
    return value


def _markdown(node: Node, url: str) -> str:
    if node.html is None:
        raise ValueError("DTVer content has no HTML")
    value = extract_field(HTMLParser(node.html), FieldRule(selector="body", format="markdown"), url)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TypeError("DTVer Markdown extraction returned non-text content")
    return value


def _main(html: str, url: str) -> tuple[HTMLParser, Node]:
    tree = HTMLParser(html)
    main = tree.css_first(".main")
    if tree.css_first("h1") is None or main is None:
        raise ValueError(f"DTVer page has no title/content: {url}")
    return tree, main


def _unavailable(html: str, url: str, *, author: bool = False) -> UnavailableRecord | None:
    tree, _ = _main(html, url)
    canonical = tree.css_first('link[rel="canonical"]')
    index = f"{SITE}/de/author" if author else f"{SITE}/de/theater"
    title = "Autorinnen und Autoren" if author else "Theaterstücke"
    if (
        canonical is None
        or safe_url(_attribute(canonical, "href"), url) != index
        or _text(tree.css_first("h1")) != title
    ):
        return None
    record = UnavailableRecord(
        entity_type="person" if author else "text",
        url=url,
        external_id=identity(url, AUTHOR if author else PLAY),
        reason="Author URL returns the author directory." if author else "Play URL returns the theatre catalogue.",
    )
    LOG.warning("Unavailable DTVer %s: %s (%s)", "author" if author else "play", url, record.reason)
    return record


def _details(root: Node) -> dict[str, str]:
    fields = {}
    for row in root.css(".detail, .detail-box__row"):
        label = _text(row.css_first("h2, .headline__small--order-detail"))
        value = _text(row.css_first("p.detail__text, p.text__small, p.text__small--no-margin"))
        if label and value:
            fields[label.replace("\u200b", "")] = value
    return fields


def parse_listing(html: str, url: str) -> list[dict]:
    """Listing cards retain role labels absent from the detail page's generic author links."""
    _, main = _main(html, url)
    records = []
    for card in main.css(".result"):
        link = card.css_first("a.headline__medium[href]")
        if link is None:
            raise ValueError(f"DTVer listing card has no title: {url}")
        target = safe_url(_attribute(link, "href"), url)
        if not PLAY.fullmatch(urlsplit(target).path):
            continue
        summary = card.css_first(".wysiwyg")
        records.append(
            {
                "external_id": identity(target, PLAY),
                "url": target,
                "title": _text(link),
                "summary": _markdown(summary, url) if summary is not None else "",
                "details": _details(card),
            }
        )
    return records


def parse_author(html: str, url: str) -> dict:
    """Retain biography, profile identity, public links and all linked works without inferring dates."""
    tree, main = _main(html, url)
    canonical = tree.css_first('link[rel="canonical"]')
    if canonical is not None and identity(safe_url(_attribute(canonical, "href"), url), AUTHOR) != identity(
        url, AUTHOR
    ):
        raise ValueError(f"DTVer author ID does not match request: {url}")
    biography = [node for node in main.css(".wysiwyg") if not _in_result(node)]
    return {
        "external_id": identity(url, AUTHOR),
        "url": url,
        "name": _text(tree.css_first("h1")),
        "description": "\n\n".join(_markdown(node, url) for node in biography).strip(),
        "links": _links(main, url),
        "images": [
            {"url": urljoin(url, _attribute(image, "src")), "alt": image.attributes.get("alt")}
            for image in main.css("img[src]")
        ],
        "works": parse_listing(html, url),
    }


def _in_result(node: Node) -> bool:
    parent = node.parent
    while parent is not None:
        if "result" in (parent.attributes.get("class") or "").split():
            return True
        parent = parent.parent
    return False


def _links(root: Node, url: str) -> list[dict]:
    return [
        {"label": _text(link), "url": urljoin(url, _attribute(link, "href"))}
        for link in root.css("a[href]")
        if not _attribute(link, "href").startswith(("#", "/de/basket"))
    ]


def _names(value: str, linked: list[str]) -> list[str]:
    known = {normalize(name): name for name in linked}
    for name in linked:
        parts = name.rsplit(" ", 1)
        if len(parts) == 2:
            known[normalize(f"{parts[1]}, {parts[0]}")] = name
    if normalize(value.strip(" .,;:\n")) in known:
        return [known[normalize(value.strip(" .,;:\n"))]]
    names = [
        name.strip(" .,;:\n")
        for name in re.split(r"\s+(?:und|&|unter\s+mitarbeit\s+von)\s+|[,;/]", value, flags=re.IGNORECASE)
    ]
    surname = names[-1].split()[-1] if names and names[-1] else ""
    resolved = []
    for name in names:
        if not name:
            continue
        parts = normalize(name).split()
        candidates = [
            candidate
            for candidate in linked
            if _matching_name(parts, normalize(candidate).split())
            or (len(parts) == 1 and _matching_name([*parts, normalize(surname)], normalize(candidate).split()))
        ]
        resolved.append(candidates[0] if len(candidates) == 1 else known.get(normalize(name), name))
    return list(dict.fromkeys(resolved))


def _matching_name(parts: list[str], candidate: list[str]) -> bool:
    return len(parts) == len(candidate) and all(
        part == full or (len(part) == 1 and full.startswith(part)) for part, full in zip(parts, candidate, strict=True)
    )


def parse_credits(line: str, linked: list[str]) -> dict[str, list[str]]:
    """Read explicit roles, never classify every linked contributor as an author."""
    bare_names = _names(line, linked)
    if bare_names and {normalize(name) for name in bare_names} == {normalize(name) for name in linked}:
        return {"author": bare_names}
    credits: dict[str, list[str]] = {}
    markers = list(_CREDIT_MARKER.finditer(line))
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(line)
        names = _names(line[marker.end() : end], linked)
        role = marker.lastgroup
        if role is None:
            raise ValueError(f"DTVer credit marker has no role: {line}")
        roles = {"combined": ("translator", "adapter"), "text_music": ("author", "composer")}.get(role, (role,))
        for credit in roles:
            credits.setdefault(credit, []).extend(names)
    # Correct display typos only against the sole linked profile on this play.
    if (
        set(credits) == {"author"}
        and len(credits["author"]) == len(linked) == 1
        and SequenceMatcher(None, normalize(credits["author"][0]), normalize(linked[0])).ratio() >= 0.9
    ):
        credits["author"] = linked
    if any(
        not normalize(name)
        or len(name) > 70
        or re.search(r"(?<=[a-zäöüß])\.\s+[A-ZÄÖÜ]", name)
        or (
            name not in linked
            and (
                "(" in name
                or ")" in name
                or len(normalize(name).split()) == 1
                or len(normalize(name).split()[0]) == 1
                or re.search(
                    r"\b(?:übertragung|soundtrack|bearb|bearbeitung|fassung|dramatisierung)\b", name, re.IGNORECASE
                )
            )
        )
        for names in credits.values()
        for name in names
    ):
        LOG.warning("Unclassified DTVer credit retained for review: %r", line)
        return {}
    if not credits:
        LOG.warning("Unclassified DTVer credit retained for review: %r", line)
    return {role: list(dict.fromkeys(names)) for role, names in credits.items() if names}


def _cast(value: str) -> dict:
    result: dict = {}
    for label, field in (("W", "women"), ("M", "men")):
        match = re.search(rf"\b{label}\s*:\s*(\d+)(?:\s*[-\u2013]\s*(\d+))?", value)
        if match:
            lower = int(match[1])
            upper = int(match[2]) if match[2] else lower
            if lower > upper:
                LOG.warning("Contradictory DTVer cast range retained only in note: %s", value)
            else:
                result.update({f"{field}_min": lower, f"{field}_max": upper})
    if not result and (match := re.fullmatch(r"(\d+)\s+(?:Spieler/innen|Spieler|Darsteller|Mitwirkende)\.?", value)):
        result.update(total_cast_min=int(match[1]), total_cast_max=int(match[1]))
    if value:
        result["cast_note"] = value
    return result


def parse_detail(
    html: str, url: str, listings: list[dict] | None = None, *, profiles: dict[str, dict] | None = None
) -> PublisherText:
    """Normalize attested metadata; retain ordering, rights, teasers and ambiguous lineage verbatim."""
    identifier = identity(url, PLAY)
    tree, main = _main(html, url)
    canonical = tree.css_first('link[rel="canonical"]')
    if canonical is not None:
        url = safe_url(_attribute(canonical, "href"), url)
        if identity(url, PLAY) != identifier:
            raise ValueError("DTVer detail ID does not match request")
    details = _details(main)
    contributors = [
        {"name": _text(link), "url": safe_url(_attribute(link, "href"), url)}
        for link in main.css('.detail a[href*="/author/"]')
    ]
    for person in contributors:
        person["external_id"] = identity(person["url"], AUTHOR)
        if profiles is not None and (profile := profiles.get(person["external_id"])):
            person["credited_name"] = person["name"]
            person["name"] = profile["name"]
    observations = listings or []
    lines = list(dict.fromkeys(record["details"]["Autor"] for record in observations if record["details"].get("Autor")))
    linked = [person["name"] for person in contributors]
    credits = [parse_credits(line, linked) for line in lines]
    if not lines:
        LOG.warning("DTVer play %s has no role-labelled listing; credits left unassigned", identifier)
    roles = credits[0] if credits else {}
    descriptions = main.css(".wysiwyg.base--margin-top-2rem")
    data: dict = {
        "title": _text(tree.css_first("h1")),
        "url": url,
        "external_id": identifier,
        "genre": "play",
        "description": "\n\n".join(_markdown(node, url) for node in descriptions) or None,
        "authors": roles.get("author", []),
        "translators": roles.get("translator", []),
        "adapters": roles.get("adapter", []),
        "composers": roles.get("composer", []),
        "lyricists": roles.get("lyricist", []),
        **_cast(details.get("Anzahl der Spieler", "")),
    }
    data["genre_labels"] = sorted({r["category_title"] for r in observations if r.get("category_title")})
    _language_and_lineage(data, details, roles, lines)
    if not roles or any(credit != roles for credit in credits[1:]):
        data["review_reason"] = "DTVer contributor roles are missing or conflicting; confirm credits before linking."
        LOG.warning("%s: %s", url, data["review_reason"])
    structured = [json.loads(node.text()) for node in tree.css('script[type="application/ld+json"]')]
    data["source_metadata"] = {
        "details": details,
        "duration_minutes": (
            None
            if re.search(r"\d\s*(?:[-/\u2013]|bis)\s*\d", details.get("Spieldauer", ""))
            else parse_duration_minutes(details.get("Spieldauer", ""))
        ),
        "credit_lines": lines,
        "contributors": contributors,
        "listings": observations,
        "structured_data": structured,
        "links": _links(main, url),
        "rights_note": "\n\n".join(_markdown(node, url) for node in main.css(".infobox")),
        "alternate_languages": [
            {"language": _attribute(node, "hreflang"), "url": safe_url(_attribute(node, "href"), url)}
            for node in tree.css('link[rel="alternate"][hreflang][href]')
        ],
    }
    return PublisherText.model_validate({key: value for key, value in data.items() if value is not None})


def _original_title(data: dict, details: dict, roles: dict) -> str | None:
    if original := details.get("Originaltitel"):
        return original
    if (roles.get("translator") or roles.get("adapter")) and (
        match := re.search(r"\(Original:\s*([^()\n]+)\)", data.get("description") or "", re.IGNORECASE)
    ):
        return match[1].strip()
    return None


def _language(data: dict, details: dict, lines: list[str]) -> None:
    language = details.get("Sprache", "").casefold()
    if len({code for label, code in LANGUAGES.items() if re.search(rf"\b{label}\b", language)}) > 1:
        data["language"] = "mul"
    elif language in LANGUAGES:
        data["language"] = LANGUAGES[language]
    elif language:
        LOG.warning("Unmapped DTVer language retained: %s (%s)", language, data["url"])
    if not data.get("language") and any(re.search(r"\b(?:deutsch|deutsche)\b", line, re.IGNORECASE) for line in lines):
        data["language"] = "de"


def _language_and_lineage(data: dict, details: dict, roles: dict, lines: list[str]) -> None:
    if original := _original_title(data, details, roles):
        data["original_title"] = original
    _language(data, details, lines)
    if roles.get("source") or roles.get("adapter"):
        source_authors = roles.get("source") or roles.get("author", [])
        if roles.get("adapter") and (not roles.get("source") or not roles.get("author")):
            data["authors"] = roles["adapter"]
        evidence = [match for line in lines for match in _SOURCE_TITLE.finditer(line)]
        titles = {match["source_title"] for match in evidence}
        source_title = data.pop("original_title", None) or (next(iter(titles)) if len(titles) == 1 else None)
        # "Von <original>. Bearbeitung von <adapter>" credits the original author with this very work (Rowohlt rule);
        # a bare "nach <author>" may name a differently titled source, so it still needs review.
        same_work = roles.get("author") and not roles.get("source") and set(roles["author"]) - set(roles["adapter"])
        if not source_title and same_work:
            source_title = data["title"]
        if source_authors and source_title:
            data["based_on"] = {"title": source_title, "authors": source_authors}
            if evidence:
                medium = evidence[0]["medium"].casefold()
                data["based_on"]["genre"] = (
                    "novel" if medium == "roman" else ("film" if medium.startswith("film") else "play")
                )
        else:
            data["review_reason"] = "DTVer names an adaptation/source author but no source title; confirm text lineage."
            LOG.warning("%s: %s", data["url"], data["review_reason"])


class _Fetcher(Fetcher):
    """Shared transport that also obeys DTVer's robots.txt once it is loaded."""

    def __init__(self) -> None:
        super().__init__(SITE, delay=0.1, accept=("html", "xml", "text/plain"))
        self.robots = RobotFileParser()

    def check_url(self, url: str) -> str:
        url = safe_url(super().check_url(url))
        if urlsplit(url).path != "/robots.txt" and not self.robots.can_fetch(USER_AGENT, url):
            raise ValueError(f"DTVer robots policy disallows {url}")
        return url


def _index_links(main: Node, url: str) -> tuple[set[str], set[str]]:
    pending, authors = set(), set()
    for link in main.css("a[href]"):
        href = _attribute(link, "href")
        if not href.startswith(("/", SITE)):
            continue
        target = safe_url(href, url)
        path = urlsplit(target).path
        if CATEGORY.fullmatch(path) or PAGE.fullmatch(path) or DIRECTORY.fullmatch(path):
            pending.add(target)
        elif AUTHOR.fullmatch(path):
            authors.add(target)
    return pending, authors


def _category(tree: HTMLParser, main: Node, url: str, cards: list[dict], categories: dict[str, dict]) -> None:
    path = urlsplit(url).path
    category_path = PAGE.fullmatch(path)
    category_url = f"{SITE}{category_path[1]}" if category_path else url
    if not CATEGORY.fullmatch(urlsplit(category_url).path):
        return
    category = categories.setdefault(
        category_url, {"url": category_url, "title": _text(tree.css_first("h1")), "play_ids": []}
    )
    category["play_ids"] = sorted(set(category["play_ids"]) | {r["external_id"] for r in cards})
    category["parents"] = [
        {"url": safe_url(_attribute(link, "href"), url), "title": _text(link)}
        for link in main.css('.breadcrumb a[href*="/theater/kategorie/"]')
    ]
    if total := re.search(r"In dieser Kategorie sind\s+(\d+)\s+Einträge", _text(main)):
        category["expected_count"] = int(total[1])
    for card in cards:
        card["category_url"] = category_url
        card["category_title"] = category["title"]


async def _discover(
    session: aiohttp.ClientSession, fetcher: _Fetcher, concurrency: int, limit: int | None
) -> tuple[dict[str, str], list[dict], list[dict], set[str]]:
    sitemap = await fetcher.fetch(session, f"{SITE}/sitemap.xml")
    root = ET.fromstring(sitemap)  # ruff: ignore[suspicious-xml-element-tree-usage]
    urls = [safe_url(node.text or "") for node in root.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    plays = {identity(url, PLAY): url for url in urls if PLAY.fullmatch(urlsplit(url).path)}
    author_urls = {url for url in urls if AUTHOR.fullmatch(urlsplit(url).path)}
    pending = {f"{SITE}/de/theater", f"{SITE}/de/author"}
    pending.update(url for url in urls if CATEGORY.fullmatch(urlsplit(url).path))
    seen: set[str] = set()
    listings: list[dict] = []
    categories: dict[str, dict] = {}

    async def page(url: str) -> tuple[str, str]:
        return url, await fetcher.fetch(session, url)

    with tqdm(desc="DTVer catalogue", unit="page") as progress:
        while pending:
            batch = await parallel(sorted(pending - seen), page, concurrency)
            pending = set()
            for url, html in batch:
                seen.add(url)
                tree, main = _main(html, url)
                cards = parse_listing(html, url)
                _category(tree, main, url, cards, categories)
                listings.extend(cards)
                for card in cards:
                    plays[card["external_id"]] = card["url"]
                links, authors = _index_links(main, url)
                pending.update(links - seen)
                author_urls.update(authors)
                progress.update()
            if limit is not None:
                break
    if not plays:
        raise ValueError("DTVer catalogue contains no plays")
    if limit is None:
        for category in categories.values():
            if (expected := category.get("expected_count")) is not None and len(category["play_ids"]) != expected:
                raise ValueError(f"Incomplete DTVer category: {category['url']} (expected {expected})")
    return plays, listings, list(categories.values()), author_urls


async def _assemble(
    session: aiohttp.ClientSession,
    fetcher: _Fetcher,
    pages: list[tuple[str, str]],
    authors: list[dict],
    listings: list[dict],
) -> tuple[list[PublisherText], list[UnavailableRecord]]:
    by_play: dict[str, list[dict]] = {}
    for listing in [*listings, *(work for person in authors for work in person["works"])]:
        observations = by_play.setdefault(listing["external_id"], [])
        if listing not in observations:
            observations.append(listing)
    profiles = {person["external_id"]: person for person in authors}
    texts, unavailable = [], []
    for url, html in pages:
        if (entry := _unavailable(html, url)) is not None:
            entry.listings = by_play.get(entry.external_id, [])
            unavailable.append(entry)
            continue
        record = parse_detail(html, url, by_play.get(identity(url, PLAY)), profiles=profiles)
        record.source_metadata["author_profiles"] = [
            {key: value for key, value in profiles[person["external_id"]].items() if key != "works"}
            for person in record.source_metadata["contributors"]
            if person["external_id"] in profiles
        ]
        record.source_metadata["unavailable_author_profiles"] = [
            person for person in record.source_metadata["contributors"] if person["external_id"] not in profiles
        ]
        for alternate in record.source_metadata["alternate_languages"]:
            language = alternate["language"].split("-")[0]
            if language != "en" or alternate["url"] == record.url:
                continue
            alternate_url = alternate["url"]
            if not re.fullmatch(rf"/en/theater/[\w-]+-{record.external_id}", urlsplit(alternate_url).path):
                raise ValueError(f"DTVer alternate page has a different identity: {alternate_url}")
            tree, main = _main(await fetcher.fetch(session, alternate_url), alternate_url)
            title = _text(tree.css_first("h1"))
            record.titles.append(StagedTextTitle(title=title, language="en"))
            record.description_en = (
                "\n\n".join(_markdown(node, alternate_url) for node in main.css(".wysiwyg.base--margin-top-2rem"))
                or None
            )
            record.source_metadata.setdefault("localized_pages", []).append(
                {"url": alternate_url, "language": language, "title": title, "description": record.description_en}
            )
        texts.append(record)
    return texts, unavailable


async def download(*, limit: int | None = None, play_url: str | None = None, concurrency: int = 8) -> Catalogue:
    """Read categories, sitemap and author directory concurrently; never write database rows."""
    if concurrency < 1 or (limit is not None and limit < 1):
        raise ValueError("concurrency and limit must be positive")
    if play_url is not None:
        identity(play_url, PLAY)
    fetcher = _Fetcher()
    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=concurrency),
        timeout=aiohttp.ClientTimeout(total=60),
        headers={"User-Agent": USER_AGENT},
    ) as session:
        fetcher.robots.parse((await fetcher.fetch(session, f"{SITE}/robots.txt")).splitlines())
        fetcher.delay = max(fetcher.delay, float(fetcher.robots.crawl_delay(USER_AGENT) or 0))
        listings, categories, author_urls = [], [], set()
        if play_url is not None:
            plays = {identity(play_url, PLAY): safe_url(play_url)}
        else:
            plays, listings, categories, author_urls = await _discover(session, fetcher, concurrency, limit)
            if limit is not None:
                plays = dict(list(plays.items())[:limit])

        with tqdm(total=len(plays), desc="DTVer plays", unit="play") as progress:

            async def detail(url: str) -> tuple[str, str]:
                html = await fetcher.fetch(session, url)
                _, main = _main(html, url)
                author_urls.update(
                    safe_url(_attribute(node, "href"), url) for node in main.css('.detail a[href*="/author/"]')
                )
                progress.update()
                return url, html

            pages = await parallel(plays.values(), detail, concurrency)
        if limit is not None or play_url is not None:
            author_urls = {
                safe_url(_attribute(node, "href"), url)
                for url, html in pages
                for node in HTMLParser(html).css('.detail a[href*="/author/"]')
            }
        with tqdm(total=len(author_urls), desc="DTVer authors", unit="author") as progress:

            async def author(url: str) -> dict | UnavailableRecord:
                html = await fetcher.fetch(session, url)
                record = _unavailable(html, url, author=True) or parse_author(html, url)
                progress.update()
                return record

            author_records = await parallel(sorted(author_urls), author, concurrency)
        authors = [record for record in author_records if isinstance(record, dict)]
        unavailable_authors = [record for record in author_records if isinstance(record, UnavailableRecord)]
        texts, unavailable = await _assemble(session, fetcher, pages, authors, listings)
        return Catalogue(
            texts=texts, authors=authors, categories=categories, unavailable=[*unavailable, *unavailable_authors]
        )


def main(argv: list[str] | None = None) -> None:
    """Download an atomic metadata snapshot, or import it in one transaction."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    downloader = commands.add_parser("download")
    downloader.add_argument("--limit", type=int)
    downloader.add_argument("--url")
    downloader.add_argument("--concurrency", type=int, default=8)
    downloader.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    importer = commands.add_parser("import")
    importer.add_argument("--json", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    if args.command == "download":
        catalogue = asyncio.run(download(limit=args.limit, play_url=args.url, concurrency=args.concurrency))
        write_json(args.output, catalogue.model_dump(mode="json", exclude_none=True))
        print(
            f"Downloaded {len(catalogue.texts)} texts and {len(catalogue.authors)} author profiles to {args.output}; "
            f"{len(catalogue.unavailable)} unavailable URLs recorded"
        )
    else:
        catalogue = Catalogue.model_validate_json(args.json.read_text(encoding="utf-8"))
        if catalogue.unavailable:
            LOG.warning("Not importing %s explicitly unavailable DTVer URLs", len(catalogue.unavailable))
        from backend.user_management import _get_engine, init_db  # ruff: ignore[import-outside-top-level]

        init_db()
        records = [record.model_dump(mode="json", exclude_none=True) for record in catalogue.texts]
        with Session(_get_engine()) as session:
            with tqdm(total=len(records), desc="DTVer import", unit="observation") as progress:
                results = ingest_text_metadata(session, SOURCE, records, progress=progress)
            pending = sum(getattr(result, "status", None) == "pending" for result in results)
            session.commit()
        print(f"Imported {len(results)} observations; {pending} awaiting review")


if __name__ == "__main__":
    main()
