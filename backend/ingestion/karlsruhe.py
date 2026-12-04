"""Karlsruhe's published season programme and source-owned performance calendar."""

from __future__ import annotations

import datetime as dt
import re
from collections import deque
from typing import TYPE_CHECKING
from urllib.parse import urldefrag, urljoin, urlsplit

import aiohttp
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode as Node

from backend.ingestion.configurable import parse_date_de

if TYPE_CHECKING:
    from backend.ingestion.configurable import ConfigurableScraper

DEPARTMENTS = {
    "schauspiel": "Schauspiel",
    "oper": "Oper",
    "ballett": "Ballett",
    "junges_staatstheater": "Junges Staatstheater",
    "konzert": "Konzert",
    "digitaltheater": "Digitaltheater",
    "gastspiel": "Gastspiel",
    "haendel-festspiele": "Händel-Festspiele",
}
EXCLUDED = {"Extras", "Kunst + Vermittlung"}
MONTHS = (
    "januar",
    "februar",
    "maerz",
    "april",
    "mai",
    "juni",
    "juli",
    "august",
    "september",
    "oktober",
    "november",
    "dezember",
)


def season_year(tree: HTMLParser) -> int:
    """Read the advertised Spielzeit, never guess it from today's date."""
    node = tree.css_first("#offcanvasNavbarLabel")
    match = re.search(r"Spielzeit\s+(\d{4})/(\d{2}|\d{4})\b", node.text() if node else "")
    if not match or int(match[2]) != ((int(match[1]) + 1) % (100 if len(match[2]) == 2 else 10000)):
        raise ValueError("Missing or inconsistent Karlsruhe Spielzeit")
    return int(match[1])


def _record(records: dict[str, dict], url: str, tag: str | None) -> dict:
    record = records.setdefault(
        url,
        {"tags": [], "season_entries": [], "performance_dates": [], "performance_venues": {}},
    )
    if tag and tag not in record["tags"]:
        record["tags"].append(tag)
    return record


def _url(node: Node, base: str) -> str | None:
    href = node.attributes.get("href", "")
    candidate = urldefrag(urljoin(base, href))[0]
    return candidate if re.fullmatch(r"/programm/info/\d+/", urlsplit(candidate).path) else None


def _struck(node: Node, root: Node) -> bool:
    while node != root:
        if node.tag in {"s", "del", "strike"}:
            return True
        parent = node.parent
        if parent is None:
            break
        node = parent
    return False


def _tag_programme(tree: HTMLParser, base: str, records: dict[str, dict], tag: str) -> None:
    for link in tree.css("main h3.recife a[href]"):
        row = link.parent
        while row is not None and "row-divider" not in (row.attributes.get("class") or "").split():
            row = row.parent
        department = row.css_first("div:first-child > p:not(.sp_uhrzeit):not(.sp_orte)") if row else None
        if department and department.text(strip=True) in EXCLUDED:
            continue
        if url := _url(link, base):
            _record(records, url, tag)


def parse_programme(html: str, base: str, records: dict[str, dict], tag: str, year: int) -> None:
    """Read section-based premiere/revival classifications across departments."""
    tree = HTMLParser(html)
    if season_year(tree) != year:
        raise ValueError(f"Spielzeit changed during crawl: {base}")
    _tag_programme(tree, base, records, tag)
    kind = None
    for node in tree.css("main h2, main div.divider"):
        if node.tag == "h2":
            heading = node.text(strip=True).casefold()
            kind = {"premieren": "premiere", "spielzeitpremieren": "premiere", "wiederaufnahmen": "revival"}.get(
                heading
            )
            continue
        link = node.css_first("h3.recife a[href]")
        url = _url(link, base) if link else None
        if not url:
            continue
        record = _record(records, url, tag)
        if kind is not None:
            date_node = node.css_first("p.mb-2")
            value = parse_date_de(date_node.text(separator=" ", strip=True)) if date_node else None
            entry = {"season_start_year": year, "kind": kind, "date": value}
            if record["season_entries"] and entry not in record["season_entries"]:
                raise ValueError(f"Conflicting season programme entries: {url}")
            record["season_entries"] = [entry]


def _venue(node: Node) -> str | None:
    venue_node = node.css_first(".sp_orte")
    if venue_node is None:
        return None
    venue = venue_node.text(separator="\n", strip=True)
    for detail in venue_node.css(".small"):
        venue = venue.replace(detail.text(separator=" ", strip=True), "")
    value = next(iter(venue.splitlines()), "").strip()
    return value or None


def _performance(node: Node, day: dt.date, base: str) -> dict:
    notices = [notice.text(separator=" ", strip=True) for notice in node.css(".merkmal")]
    cancelled = any(re.search(r"Vorstellung(?:s)?ausfall", notice, re.IGNORECASE) for notice in notices)
    time_node = node.css_first(".sp_uhrzeit b")
    start, previous = day.isoformat(), None

    def at(text: str) -> str | None:
        match = re.search(r"\b(\d{1,2}:\d{2})\b", text)
        return (
            dt.datetime.combine(day, dt.time.fromisoformat(match[1].zfill(5))).isoformat(timespec="minutes")
            if match
            else None
        )

    if time_node is not None:
        clock = time_node.clone()
        struck = [old.text() for old in clock.css("s, del, strike")]
        if not cancelled:
            for old in clock.css("s, del, strike"):
                old.decompose()
        current = at(clock.text())
        if current is None:
            raise ValueError(f"Missing current performance time at {base}#{node.attributes['id']}")
        start = current
        if not cancelled and struck and (old_start := at(" ".join(struck))) and old_start != start:
            previous = old_start
    status = "EventCancelled" if cancelled else "EventRescheduled" if previous else "EventScheduled"
    return {
        "identifier": node.attributes["id"],
        "start_date": start,
        "event_status": status,
        "previous_start_date": previous,
        "description": "; ".join(notices) or None,
    }


def _compact(event: dict) -> dict:
    return {key: value for key, value in event.items() if value is not None}


def _calendar_tree(html: str, base: str, year: int, month: int) -> HTMLParser:
    tree = HTMLParser(html)
    if season_year(tree) != year:
        raise ValueError(f"Spielzeit changed during crawl: {base}")
    heading = tree.css_first("main h1")
    expected = MONTHS[month - 1].replace("maerz", "märz")
    if heading is None or heading.text(strip=True).casefold() != expected:
        raise ValueError(f"Wrong calendar month returned for {base}")
    if tree.css("main .sp_uhrzeit") and not tree.css("main .sticky-date h2"):
        raise ValueError(f"Missing calendar date headings at {base}")
    return tree


def _calendar_event(node: Node, day: dt.date | None, base: str, records: dict[str, dict]) -> None:
    department = node.css_first("div:first-child > p:not(.sp_uhrzeit):not(.sp_orte)")
    tag = department.text(strip=True) if department else None
    if tag in EXCLUDED:
        return
    links = [link for link in node.css("h3 a[href]") if not _struck(link, node)]
    urls = list(dict.fromkeys(url for link in links if (url := _url(link, base))))
    if not urls:
        return
    if day is None or len(urls) != 1:
        raise ValueError(f"Ambiguous calendar production/date at {base}")
    record = _record(records, urls[0], tag)
    event = _performance(node, day, base)
    events = record.setdefault("_events", [])
    if any(previous["identifier"] == event["identifier"] for previous in events):
        raise ValueError(f"Duplicate calendar event at {base}: {event['identifier']}")
    events.append(_compact(event))
    if event["event_status"] == "EventCancelled":
        return
    record["performance_dates"].append(event["start_date"])
    venue = _venue(node)
    if venue is None:
        raise ValueError(f"Missing venue for performance at {base}#{event['identifier']}")
    old_venue = record["performance_venues"].get(event["start_date"])
    if old_venue is not None and old_venue != venue:
        raise ValueError(f"Conflicting venues for schedule date {event['start_date']}")
    record["performance_venues"][event["start_date"]] = venue


def parse_calendar(html: str, base: str, records: dict[str, dict], year: int, month: int) -> None:
    """Retain event identity and notices; only current, noncancelled starts are active."""
    tree = _calendar_tree(html, base, year, month)
    day = None
    for node in tree.css("main .sticky-date h2, main div.row-divider[id]"):
        if node.tag == "h2":
            match = re.search(r"(\d{1,2})\.(\d{1,2})\.", node.text())
            if not match or int(match[2]) != month:
                raise ValueError(f"Invalid calendar day at {base}")
            day = dt.date(year if month >= 9 else year + 1, month, int(match[1]))
            continue
        _calendar_event(node, day, base, records)


async def _discover_programmes(
    scraper: ConfigurableScraper, session: aiohttp.ClientSession, records: dict[str, dict], year: int
) -> None:
    seen = set()
    for seed in scraper.config.listing.urls:
        department = urlsplit(seed).path.split("/")[2]
        prefix = f"/programm/{department}/"
        pending = deque([seed])
        while pending:
            url = pending.popleft()
            if url in seen:
                continue
            seen.add(url)
            if len(seen) > scraper.config.listing.max_pages * len(scraper.config.listing.urls):
                raise ValueError("Karlsruhe programme page safety limit exceeded")
            html = await scraper.fetch(session, url)
            tree = HTMLParser(html)
            page_base = scraper._base(tree, url)
            parse_programme(html, page_base, records, DEPARTMENTS[department], year)
            main = tree.css_first("main")
            if main is None:
                raise ValueError(f"Missing programme content: {url}")
            for link in main.css("a[href]"):
                candidate = urldefrag(urljoin(page_base, link.attributes["href"]))[0]
                if urlsplit(candidate).path.startswith(prefix) and candidate not in seen and candidate not in pending:
                    pending.append(scraper.check_url(candidate))


async def discover(scraper: ConfigurableScraper, session: aiohttp.ClientSession) -> dict[str, dict]:
    """Check all published season months from September, then enrich programme listings."""
    records: dict[str, dict] = {}
    first_url = scraper.check_url(urljoin(scraper.config.base_url, "spielplan/september/"))
    first_html = await scraper.fetch(session, first_url)
    first_tree = HTMLParser(first_html)
    year = season_year(first_tree)
    base = scraper._base(first_tree, first_url)
    months = {
        MONTHS.index(match[1]) + 1
        for node in first_tree.css("a[href]")
        if (match := re.fullmatch(r"/spielplan/([a-z]+)/", urlsplit(urljoin(base, node.attributes["href"])).path))
        and match[1] in MONTHS
    }
    if 9 not in months:
        raise ValueError("September missing from published Karlsruhe season calendar")
    season_months = (*range(9, 13), *range(1, 9))
    last = max(season_months.index(month) for month in months)
    coverage = [f"{year if month >= 9 else year + 1}-{month:02d}" for month in season_months[: last + 1]]
    for covered in coverage:
        month = int(covered[-2:])
        url = scraper.check_url(urljoin(base, f"spielplan/{MONTHS[month - 1]}/"))
        html = first_html if url == first_url else await scraper.fetch(session, url)
        parse_calendar(html, base, records, year, month)

    await _discover_programmes(scraper, session, records, year)
    for record in records.values():
        record["performance_dates"] = sorted(set(record["performance_dates"]))
        record["schedule"] = {"covered_months": coverage, "events": record.pop("_events", [])}
    ids = [event["identifier"] for record in records.values() for event in record["schedule"]["events"]]
    if len(set(ids)) != len(ids):
        raise ValueError("An event appears more than once in Karlsruhe's calendar")
    if not records:
        raise ValueError("No Karlsruhe productions found")
    return records
