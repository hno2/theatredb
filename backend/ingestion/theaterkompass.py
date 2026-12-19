"""Download and parse theaterkompass.de organizations and critiques into staged JSON snapshots."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import logging
import re
import sys
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import ClassVar
from urllib.parse import urljoin, urlsplit

import aiohttp
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode as Node
from sqlmodel import Session, select
from tqdm import tqdm

from backend.crawling.http import Fetcher, parallel
from backend.date_precision import DatePrecision
from backend.ingestion.scraper_utils import infer_person_type, normalize_person_name
from backend.ingestion.snapshots import write_json
from backend.ingestion.staging import (
    DomainDate,
    HttpURL,
    NonEmptyText,
    NonNegativeInt,
    StagedDomainModel,
    StagedMembership,
)
from backend.locations import split_country
from backend.models import Critique, EntitySource, EntityType, Organization, Source
from backend.reconciliation import canonical_url, normalize, propose_record, save_source_record, validate_payload
from backend.user_management import get_session, init_db
from backend.venues import import_venues
from backend.writes import EntityWriter, resolve_id

LOG = logging.getLogger(__name__)
SITE = "https://theaterkompass.de"
SOURCE_NAME = "theaterkompass.de"
ORG_FEED_URL = f"{SITE}/?type=1710883200"
CRITIQUES_LIST_URL = f"{SITE}/kritiken/schauspiel"
DEFAULT_DIRECTORY = Path("data/staged/theaterkompass.de")
DATASETS = ("organizations", "critiques")
REQUEST_INTERVAL = 0.25

_EMPTY = (None, "", [], {})
_HTTP_URL = TypeAdapter(HttpURL)


class StagedOrganization(StagedDomainModel):
    """Validated theaterkompass.de organization aligned with backend.models.Organization."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    date_fields: ClassVar[tuple[str, ...]] = ("founded", "closed")

    external_id: NonEmptyText
    source_url: HttpURL
    name: NonEmptyText
    type: NonEmptyText | None = None
    url: HttpURL | None = None
    street_address: NonEmptyText | None = None
    postal_code: NonEmptyText | None = None
    address_locality: NonEmptyText | None = None
    address_country: NonEmptyText | None = None
    region: NonEmptyText | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    description: str | None = None
    founded: DomainDate = None
    founded_precision: DatePrecision | None = None
    closed: DomainDate = None
    closed_precision: DatePrecision | None = None
    venues: dict[NonEmptyText, NonNegativeInt | None] = Field(default_factory=dict)
    memberships: list[StagedMembership] = Field(default_factory=list)
    source_metadata: dict = Field(default_factory=dict)


class StagedCritique(BaseModel):
    """Validated theaterkompass.de critique aligned with backend.models.Critique."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    external_id: NonEmptyText
    url: HttpURL
    title: NonEmptyText
    authors: list[NonEmptyText] = Field(default_factory=list)
    published_at: AwareDatetime | None = None
    downloaded_at: AwareDatetime
    body: NonEmptyText
    source_metadata: dict = Field(default_factory=dict)

    @field_validator("published_at", "downloaded_at")
    @classmethod
    def utc_timestamp(cls, value: dt.datetime | None) -> dt.datetime | None:
        """Normalize timestamps to UTC for consistent persistence."""
        return value.astimezone(dt.UTC) if value is not None else None


def _node_text(node: Node | None) -> str | None:
    if node is None:
        return None
    return node.text(strip=True) or None


def _section_after_heading(tree: HTMLParser, tag: str, heading: str) -> Node | None:
    for node in tree.css(tag):
        if node.text(strip=True) == heading:
            sibling = node.next
            while sibling is not None and sibling.tag != "div":
                sibling = sibling.next
            return sibling
    return None


def _br_lines(node: Node) -> list[str]:
    parts = re.split(r"<br\s*/?>", node.html or "", flags=re.IGNORECASE)
    return [cleaned for part in parts if (cleaned := re.sub(r"<[^>]+>", "", part).strip())]


def _parse_postal_locality(line: str) -> tuple[str | None, str | None]:
    if match := re.match(r"(\d+)\s+(.*)", line):
        return match.group(1), match.group(2).strip() or None
    return None, None


def _year_str(value: object) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 9999:
        return f"{value:04d}"
    if isinstance(value, str) and (match := re.search(r"\b(\d{4})\b", value)):
        year = int(match.group(1))
        if 1 <= year <= 9999:
            return f"{year:04d}"
    return None


def _optional_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return _HTTP_URL.validate_python(value)
    except ValidationError:
        return None


def _parse_iso_utc(value: str | None) -> dt.datetime | None:
    if not value or not (cleaned := value.strip()):
        return None
    parsed = dt.datetime.fromisoformat(cleaned)
    return parsed.replace(tzinfo=dt.UTC) if parsed.tzinfo is None else parsed.astimezone(dt.UTC)


def _completeness(record: dict) -> int:
    total = 0
    for value in record.values():
        if isinstance(value, dict):
            total += sum(item not in _EMPTY for item in value.values())
        elif value not in _EMPTY:
            total += 1
    return total


def _label_value(tree: HTMLParser, label: str) -> str | None:
    for strong in tree.css("strong"):
        if strong.text(strip=True).startswith(label):
            parent_html = strong.parent.html if strong.parent is not None else ""
            if match := re.search(r"</strong>\s*([^<]+)", parent_html or ""):
                return match.group(1).strip() or None
    return None


def _critique_id(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    if match := re.search(r"-(\d+)$", path):
        return match.group(1)
    return path.lstrip("/") or url


def parse_organization_feed(raw: str) -> list[dict]:
    """Parse and deduplicate the theaterkompass.de organization JSON feed by uid."""
    data = json.loads(raw)
    if not isinstance(data, list):
        raise TypeError("Expected a JSON list from theaterkompass organization feed")
    unique: dict[str, dict] = {}
    for item in data:
        if not isinstance(item, dict) or item.get("uid") is None:
            raise ValueError("Organization feed entry is missing uid")
        uid = str(item["uid"]).strip()
        if uid not in unique or _completeness(item) > _completeness(unique[uid]):
            unique[uid] = item
    stubs: list[dict] = []
    for uid, org in unique.items():
        address = org.get("address") if isinstance(org.get("address"), dict) else {}
        venues = {
            venue.strip(): None for venue in (org.get("venues") or []) if isinstance(venue, str) and venue.strip()
        }
        metadata = {
            key: value
            for key, value in (("display_name", org.get("displayName")), ("slug", org.get("slug")))
            if value not in _EMPTY
        }
        stubs.append(
            {
                "external_id": uid,
                "source_url": f"{SITE}/theaterverzeichnisse/organisation/{uid}",
                "name": org.get("name"),
                "type": org.get("type"),
                "street_address": address.get("street"),
                "postal_code": address.get("zip"),
                "address_locality": address.get("city"),
                "address_country": address.get("country"),
                "latitude": org.get("lat"),
                "longitude": org.get("lng"),
                "founded": _year_str(org.get("foundedYear")),
                "closed": _year_str(org.get("dissolvedYear")),
                "venues": venues,
                "source_metadata": metadata,
            }
        )
    return stubs


def _parse_detail_venues(tree: HTMLParser) -> dict[str, int]:
    venues: dict[str, int] = {}
    for heading in tree.css("h3"):
        name = heading.text(strip=True)
        if not name:
            continue
        sibling = heading.next
        while sibling is not None:
            if match := re.search(r"Gesamtkapazität:\s*(\d+)", sibling.text(strip=True)):
                venues[name] = int(match.group(1))
                break
            sibling = sibling.next
    return venues


def _parse_detail_memberships(tree: HTMLParser) -> list[dict]:
    memberships: list[dict] = []
    people_div = _section_after_heading(tree, "h2", "Personen")
    if people_div is None:
        return memberships
    for strong in people_div.css("strong"):
        person = normalize_person_name(strong.text(strip=True))
        role_node = strong.next
        while role_node is not None and role_node.tag not in ("span", "a"):
            role_node = role_node.next
        role = _node_text(role_node)
        if person and role:
            memberships.append({"name": person, "role_name": role, "type": infer_person_type(role)})
    return memberships


def parse_organization_detail(html: str | None, stub: dict) -> StagedOrganization:
    """Merge a feed stub with its optional detail HTML into a validated StagedOrganization."""
    detail: dict = {}
    metadata = dict(stub.get("source_metadata") or {})
    venues = dict(stub.get("venues") or {})
    memberships: list[dict] = []

    if html:
        tree = HTMLParser(html)
        url_node = tree.css_first('a[href*="http"]:not([href*="theaterkompass"])')
        website = _label_value(tree, "Website:")
        rechtsform = _label_value(tree, "Rechtsform:")
        if rechtsform:
            metadata["rechtsform"] = rechtsform
        street = postal_code = locality = country = None
        if addr_div := _section_after_heading(tree, "h2", "Adressen"):
            lines = _br_lines(addr_div)
            street = lines[0] if len(lines) > 0 else None
            country = lines[2] if len(lines) > 2 else None
            if len(lines) > 1:
                postal_code, locality = _parse_postal_locality(lines[1])
        venues.update(_parse_detail_venues(tree))
        memberships = _parse_detail_memberships(tree)
        detail = {
            "name": _node_text(tree.css_first("h1")),
            "type": _label_value(tree, "Typ:"),
            "url": _optional_url(url_node.attributes.get("href") if url_node is not None else None)
            or _optional_url(website),
            "street_address": street,
            "postal_code": postal_code,
            "address_locality": locality,
            "address_country": country,
            "description": _node_text(tree.css_first('[class*="prose"] p')),
            "founded": _year_str(_label_value(tree, "Gegründet:")),
        }

    merged = {
        key: stub.get(key) if stub.get(key) not in _EMPTY else detail.get(key)
        for key in (
            "external_id",
            "source_url",
            "name",
            "type",
            "url",
            "street_address",
            "postal_code",
            "address_locality",
            "address_country",
            "latitude",
            "longitude",
            "description",
            "founded",
            "closed",
        )
    }
    country, region = split_country(merged["address_country"])
    merged["address_country"] = country
    merged["region"] = region
    merged["venues"] = venues
    merged["memberships"] = memberships
    merged["source_metadata"] = metadata
    return StagedOrganization.model_validate(merged)


def parse_critique_list(html: str, base_url: str = SITE) -> list[dict]:
    """Parse one theaterkompass.de critique overview page into stub dicts."""
    tree = HTMLParser(html)
    items: list[dict] = []
    for node in tree.css("article[data-href]"):
        href = node.attributes.get("data-href")
        if not href:
            continue
        url = urljoin(base_url, href)
        author = _node_text(node.css_first('a[href*="author:"]'))
        time_node = node.css_first("time")
        items.append(
            {
                "external_id": _critique_id(url),
                "url": url,
                "title": _node_text(node.css_first("h3 a")),
                "authors": [author] if author else [],
                "published_at": time_node.attributes.get("datetime") if time_node is not None else None,
            }
        )
    return items


def parse_critique_detail(html: str, stub: dict) -> StagedCritique:
    """Parse a critique detail page into a validated StagedCritique."""
    tree = HTMLParser(html)
    article = tree.css_first("article")
    body = article.text(separator="\n", strip=True) if article is not None else ""
    if not body:
        raise ValueError(f"Critique article has no text: {stub['url']}")
    return StagedCritique.model_validate(
        {
            "external_id": stub["external_id"],
            "url": stub["url"],
            "title": stub.get("title") or _node_text(tree.css_first("h1")),
            "authors": stub.get("authors") or [],
            "published_at": _parse_iso_utc(stub.get("published_at")),
            "downloaded_at": dt.datetime.now(dt.UTC),
            "body": body,
        }
    )


class _Fetcher(Fetcher):
    def __init__(self) -> None:
        """Share same-origin bounds, request spacing, redirects and retries."""
        super().__init__(SITE, delay=REQUEST_INTERVAL, accept=("html", "json"))

    async def fetch_optional(self, session: aiohttp.ClientSession, url: str) -> str | None:
        """Return None on 404 while letting transient/server errors propagate."""
        try:
            return await self.fetch(session, url)
        except aiohttp.ClientResponseError as error:
            if error.status == 404:
                return None
            raise


async def _download_incremental(
    stubs: list[dict],
    process: Callable[[dict], Awaitable[dict]],
    *,
    directory: Path,
    dataset: str,
    concurrency: int,
) -> list[dict]:
    model = StagedOrganization if dataset == "organizations" else StagedCritique
    adapter = TypeAdapter(list[StagedOrganization]) if dataset == "organizations" else TypeAdapter(list[StagedCritique])
    previous: dict[str, dict] = {}
    for path in await asyncio.to_thread(lambda: sorted(directory.glob(f"*_{dataset}.json"))):
        for record in adapter.validate_json(path.read_text(encoding="utf-8")):
            previous[record.external_id] = record.model_dump(mode="json")
    cache = directory / ".cache" / dataset
    errors: list[Exception] = []

    async def resume(stub: dict) -> dict | None:
        identity = stub["external_id"]
        path = cache / f"{hashlib.sha256(identity.encode()).hexdigest()}.json"
        if path.exists():
            record = model.model_validate_json(path.read_text(encoding="utf-8"))
            if record.external_id != identity:
                raise ValueError(f"Cached {dataset} identity mismatch: {path}")
            return record.model_dump(mode="json")
        if identity in previous:
            result = previous[identity]
        else:
            try:
                result = await process(stub)
            except (TimeoutError, aiohttp.ClientError) as error:
                LOG.error("Failed %s %s: %r", dataset, identity, error)
                errors.append(error)
                return None
        write_json(path, result)
        return result

    with tqdm(total=len(stubs), desc=dataset, unit="record") as progress:
        results = await parallel(stubs, resume, concurrency, progress=progress)
    if errors:
        raise aiohttp.ClientError(
            f"{len(errors)} {dataset} downloads failed; successful records cached. Rerun to retry missing records."
        ) from errors[0]
    return [record for record in results if record is not None]


async def _download_organizations(
    session: aiohttp.ClientSession,
    fetcher: _Fetcher,
    *,
    directory: Path,
    limit: int | None,
    concurrency: int,
) -> list[dict]:
    stubs = parse_organization_feed(await fetcher.fetch(session, ORG_FEED_URL))
    if limit is not None:
        stubs = stubs[:limit]

    async def process(stub: dict) -> dict:
        html = await fetcher.fetch_optional(session, stub["source_url"])
        return parse_organization_detail(html, stub).model_dump(mode="json")

    return await _download_incremental(
        stubs, process, directory=directory, dataset="organizations", concurrency=concurrency
    )


async def _download_critiques(
    session: aiohttp.ClientSession,
    fetcher: _Fetcher,
    *,
    directory: Path,
    limit: int | None,
    concurrency: int,
) -> list[dict]:
    stubs: list[dict] = []
    seen_pages: set[str] = set()
    seen_urls: set[str] = set()
    page = 1
    while True:
        url = CRITIQUES_LIST_URL if page == 1 else f"{CRITIQUES_LIST_URL}/{page}"
        html = await fetcher.fetch_optional(session, url)
        if not html:
            break
        digest = hashlib.sha256(html.encode()).hexdigest()
        if digest in seen_pages:
            break
        seen_pages.add(digest)
        batch = parse_critique_list(html, SITE)
        if not batch:
            break
        for item in batch:
            item_url = fetcher.check_url(item["url"])
            if item_url in seen_urls:
                continue
            seen_urls.add(item_url)
            item["url"] = item_url
            stubs.append(item)
            if limit is not None and len(stubs) >= limit:
                break
        if limit is not None and len(stubs) >= limit:
            break
        page += 1

    async def process(stub: dict) -> dict:
        html = await fetcher.fetch(session, stub["url"])
        return parse_critique_detail(html, stub).model_dump(mode="json")

    return await _download_incremental(
        stubs, process, directory=directory, dataset="critiques", concurrency=concurrency
    )


async def download(
    directory: Path = DEFAULT_DIRECTORY,
    *,
    datasets: list[str] | None = None,
    limit: int | None = None,
    concurrency: int = 4,
) -> dict[str, Path]:
    """Download missing details, caching successes before publishing validated JSON snapshots."""
    selected = list(dict.fromkeys(DATASETS if datasets is None else datasets))
    if not selected or any(name not in DATASETS for name in selected):
        raise ValueError(f"Expected datasets from {DATASETS}")
    if (limit is not None and limit < 1) or concurrency < 1:
        raise ValueError("Limit and concurrency must be positive")

    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%d_%H%M%S_%f")
    fetcher = _Fetcher()
    outputs: dict[str, Path] = {}
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=180, connect=15, sock_read=120),
        connector=aiohttp.TCPConnector(limit=concurrency),
        headers={"User-Agent": "TheatreDB-Theaterkompass/1.0"},
    ) as session:
        if "organizations" in selected:
            records = await _download_organizations(
                session, fetcher, directory=directory, limit=limit, concurrency=concurrency
            )
            path = directory / f"{stamp}_organizations.json"
            write_json(path, records)
            outputs["organizations"] = path
        if "critiques" in selected:
            records = await _download_critiques(
                session, fetcher, directory=directory, limit=limit, concurrency=concurrency
            )
            path = directory / f"{stamp}_critiques.json"
            write_json(path, records)
            outputs["critiques"] = path
    return outputs


def _get_or_create_source(session: Session, writer: EntityWriter) -> Source:
    source = session.exec(select(Source).where(Source.name == SOURCE_NAME)).one_or_none()
    if source is None:
        source = writer.create(
            Source,
            {
                "name": SOURCE_NAME,
                "base_url": SITE,
                "url_pattern": f"{SITE}/theaterverzeichnisse/organisation/{{source_id}}",
            },
        )
    return source


_ORG_SCALAR_FIELDS = (
    "name",
    "type",
    "url",
    "street_address",
    "postal_code",
    "address_locality",
    "address_country",
    "region",
    "latitude",
    "longitude",
    "description",
)


def _organization_incoming(record: StagedOrganization) -> dict:
    payload: dict = {}
    for field in (*_ORG_SCALAR_FIELDS, "founded", "founded_precision", "closed", "closed_precision"):
        value = getattr(record, field)
        if value not in _EMPTY:
            payload[field] = value
    if record.venues:
        payload["venues"] = dict(record.venues)
    return validate_payload(EntityType.ORGANIZATION, payload, complete=True)


def _values_equal(field: str, current: object, incoming: object) -> bool:
    if field == "url" and isinstance(current, str) and isinstance(incoming, str):
        return canonical_url(current) == canonical_url(incoming)
    if isinstance(current, str) and isinstance(incoming, str):
        return normalize(current) == normalize(incoming)
    return current == incoming


def _merge_venues(
    current: dict[str, int | None] | None,
    incoming: dict[str, int | None],
) -> tuple[dict[str, int | None] | None, bool]:
    merged = dict(current or {})
    changed = False
    has_conflict = False
    for venue_name, capacity in incoming.items():
        if venue_name not in merged or (merged[venue_name] is None and capacity is not None):
            merged[venue_name] = capacity
            changed = True
        elif capacity is not None and merged[venue_name] != capacity:
            has_conflict = True
    return (merged if changed else None), has_conflict


def _merge_date_fields(target: Organization, incoming: dict, updates: dict) -> bool:
    has_conflict = False
    for date_field in ("founded", "closed"):
        if date_field not in incoming:
            continue
        current = getattr(target, date_field)
        if current is None:
            updates[date_field] = incoming[date_field]
            if (precision_field := f"{date_field}_precision") in incoming:
                updates[precision_field] = incoming[precision_field]
        elif current != incoming[date_field]:
            has_conflict = True
    return has_conflict


def _merge_organization_updates(target: Organization, incoming: dict) -> tuple[dict, bool]:
    updates: dict = {}
    has_conflict = False
    for field in _ORG_SCALAR_FIELDS:
        if field not in incoming:
            continue
        current = getattr(target, field)
        if current in _EMPTY:
            updates[field] = incoming[field]
        elif not _values_equal(field, current, incoming[field]):
            has_conflict = True
    has_conflict = _merge_date_fields(target, incoming, updates) or has_conflict
    if "venues" in incoming:
        merged_venues, venue_conflict = _merge_venues(target.venues, incoming["venues"])
        if merged_venues is not None:
            updates["venues"] = merged_venues
        has_conflict = has_conflict or venue_conflict
    return updates, has_conflict


def _match_organization(
    session: Session,
    record: StagedOrganization,
    by_source_id: dict[str, uuid.UUID],
    by_name: dict[str, list[Organization]],
) -> tuple[Organization | None, bool]:
    if entity_id := by_source_id.get(record.external_id):
        resolved = resolve_id(session, EntityType.ORGANIZATION, entity_id)
        if (org := session.get(Organization, resolved)) is not None:
            return org, False
    matches = by_name.get(normalize(record.name), [])
    if record.address_locality:
        locality = normalize(record.address_locality)
        matches = [org for org in matches if not org.address_locality or normalize(org.address_locality) == locality]
    if len(matches) == 1:
        return matches[0], False
    return None, len(matches) > 1


def ingest_organizations(  # ruff: ignore[complex-structure]
    session: Session,
    records: list[StagedOrganization],
    *,
    progress: tqdm | None = None,
) -> dict[str, int]:
    """Import staged organizations: create new, fill blanks on matches, queue conflicts/ambiguities."""
    if len({record.external_id for record in records}) != len(records):
        raise ValueError("Duplicate theaterkompass organization IDs in import")
    writer = EntityWriter(session, actor_id=None)
    source = _get_or_create_source(session, writer)

    by_source_id = {
        row.external_id: row.entity_id
        for row in session.exec(
            select(EntitySource).where(
                EntitySource.source_id == source.id,
                EntitySource.entity_type == EntityType.ORGANIZATION,
            )
        ).all()
        if row.external_id
    }
    by_name: dict[str, list[Organization]] = {}
    for org in session.exec(select(Organization)).all():
        by_name.setdefault(normalize(org.name), []).append(org)

    counts = {"created": 0, "updated": 0, "unchanged": 0, "conflicts": 0, "queued": 0}
    for record in records:
        incoming = _organization_incoming(record)
        context = {
            "external_id": record.external_id,
            "external_url": record.source_url,
            "source_metadata": record.source_metadata,
        }
        target, ambiguous = _match_organization(session, record, by_source_id, by_name)
        if ambiguous:
            propose_record(
                EntityType.ORGANIZATION,
                incoming,
                source_id=source.id,
                external_id=record.external_id,
                external_url=record.source_url,
                context=context,
                reason="Theaterkompass Mehrdeutig",
                session=session,
            )
            counts["queued"] += 1
        elif target is None:
            org = writer.create(Organization, incoming)
            save_source_record(
                session,
                kind=EntityType.ORGANIZATION,
                source_id=source.id,
                record_key=f"id:{record.external_id}",
                entity_id=org.id,
                incoming=incoming,
                context=context,
                captured_at=None,
            )
            by_source_id[record.external_id] = org.id
            by_name.setdefault(normalize(org.name), []).append(org)
            counts["created"] += 1
        else:
            save_source_record(
                session,
                kind=EntityType.ORGANIZATION,
                source_id=source.id,
                record_key=f"id:{record.external_id}",
                entity_id=target.id,
                incoming=incoming,
                context=context,
                captured_at=None,
            )
            by_source_id[record.external_id] = target.id
            updates, has_conflict = _merge_organization_updates(target, incoming)
            venues_changed, venue_conflict = import_venues(writer, target, record.venues)
            has_conflict = has_conflict or venue_conflict
            if venue_conflict:
                updates.pop("venues", None)
            if updates:
                writer.update(target, updates)
            if updates or venues_changed:
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1
            if has_conflict:
                propose_record(
                    EntityType.ORGANIZATION,
                    incoming,
                    source_id=source.id,
                    external_id=record.external_id,
                    external_url=record.source_url,
                    context=context,
                    reason="Theaterkompass Konflikt",
                    session=session,
                )
                counts["conflicts"] += 1
        if progress is not None:
            progress.update()
    writer.finish()
    return counts


def ingest_critiques(
    session: Session,
    records: list[StagedCritique],
    *,
    progress: tqdm | None = None,
) -> dict[str, int]:
    """Idempotent source-ID import for critiques; caller owns transaction and classification stays untouched."""
    if len({record.external_id for record in records}) != len(records):
        raise ValueError("Duplicate theaterkompass critique IDs in import")
    writer = EntityWriter(session, actor_id=None)
    source = _get_or_create_source(session, writer)
    counts = {"created": 0, "updated": 0, "skipped": 0}
    for record in records:
        if record.published_at is None:
            LOG.warning("Skipping theaterkompass critique %s without published_at", record.external_id)
            counts["skipped"] += 1
            if progress is not None:
                progress.update()
            continue
        values = record.model_dump()
        article = session.exec(
            select(Critique).where(Critique.source_id == source.id, Critique.external_id == record.external_id)
        ).one_or_none()
        if article is None:
            writer.create(Critique, {"source_id": source.id, **values})
            counts["created"] += 1
        else:
            for field in ("published_at", "modified_at", "downloaded_at"):
                value = getattr(article, field)
                if value is not None and value.tzinfo is None:
                    setattr(article, field, value.replace(tzinfo=dt.UTC))
            writer.update(article, values)
            counts["updated"] += 1
        if progress is not None:
            progress.update()
    writer.finish()
    return counts


def _latest_snapshot(directory: Path, dataset: str) -> Path | None:
    matches = sorted(directory.glob(f"*_{dataset}.json"))
    return matches[-1] if matches else None


def import_snapshots(
    directory: Path = DEFAULT_DIRECTORY,
    *,
    datasets: list[str] | None = None,
    organizations_json: Path | None = None,
    critiques_json: Path | None = None,
) -> dict[str, dict[str, int]]:
    """Load validated staged JSON snapshots and import them into the database."""
    selected = list(dict.fromkeys(DATASETS if datasets is None else datasets))
    if not selected or any(name not in DATASETS for name in selected):
        raise ValueError(f"Expected datasets from {DATASETS}")

    org_records: list[StagedOrganization] | None = None
    if "organizations" in selected:
        org_path = organizations_json or _latest_snapshot(directory, "organizations")
        if org_path is None:
            raise FileNotFoundError(f"No *_organizations.json snapshot found in {directory}")
        org_records = TypeAdapter(list[StagedOrganization]).validate_json(org_path.read_text(encoding="utf-8"))

    critique_records: list[StagedCritique] | None = None
    if "critiques" in selected:
        critique_path = critiques_json or _latest_snapshot(directory, "critiques")
        if critique_path is None:
            raise FileNotFoundError(f"No *_critiques.json snapshot found in {directory}")
        critique_records = TypeAdapter(list[StagedCritique]).validate_json(critique_path.read_text(encoding="utf-8"))

    init_db()
    results: dict[str, dict[str, int]] = {}
    with get_session() as session:
        if org_records is not None:
            with tqdm(total=len(org_records), desc="import organizations", unit="org") as progress:
                results["organizations"] = ingest_organizations(session, org_records, progress=progress)
        if critique_records is not None:
            with tqdm(total=len(critique_records), desc="import critiques", unit="critique") as progress:
                results["critiques"] = ingest_critiques(session, critique_records, progress=progress)
        session.commit()
    return results


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "download":
        outputs = asyncio.run(
            download(args.directory, datasets=args.dataset, limit=args.limit, concurrency=args.concurrency)
        )
        for name, path in outputs.items():
            print(f"Saved {name} to {path}")
        return 0
    results = import_snapshots(
        args.directory,
        datasets=args.dataset,
        organizations_json=args.organizations_json,
        critiques_json=args.critiques_json,
    )
    for name, counts in results.items():
        summary = ", ".join(f"{key}={value}" for key, value in counts.items())
        print(f"Imported {name}: {summary}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the theaterkompass.de downloader or importer CLI."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    downloader = commands.add_parser("download", help="Download theaterkompass.de snapshots")
    downloader.add_argument(
        "--dataset",
        action="append",
        choices=DATASETS,
        help="Repeatable; default: organizations and critiques",
    )
    downloader.add_argument("--limit", type=int, help="Maximum records per dataset")
    downloader.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    downloader.add_argument("--concurrency", type=int, default=4)

    importer = commands.add_parser("import", help="Import staged theaterkompass.de snapshots into the database")
    importer.add_argument(
        "--dataset",
        action="append",
        choices=DATASETS,
        help="Repeatable; default: organizations and critiques",
    )
    importer.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    importer.add_argument("--organizations-json", type=Path, help="Explicit organizations snapshot path")
    importer.add_argument("--critiques-json", type=Path, help="Explicit critiques snapshot path")

    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except (ValueError, TypeError, OSError, aiohttp.ClientError) as error:
        print(f"Theaterkompass error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
