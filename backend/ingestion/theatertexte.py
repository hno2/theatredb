"""Download theatertexte.de catalogue observations for offline import."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import re
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import aiohttp
from markdownify import markdownify
from pydantic import BaseModel, ConfigDict, Field
from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode
from sqlmodel import Session, select
from tqdm import tqdm

from backend.crawling.http import REDIRECTS, Fetcher, location, parallel
from backend.ingestion.publishers import PublisherText, ingest_text_metadata, save_publisher_observation
from backend.ingestion.snapshots import digest, write_json
from backend.ingestion.staging import HttpURL, NonEmptyText
from backend.models import EntityType, Organization, ReconciliationCase, Source, Text
from backend.reconciliation import normalize, propose_record

SITE = "https://www.theatertexte.de"
LISTING = f"{SITE}/nav/2/2/3"
DIRECTORY = Path("data/staged/theatertexte")
FETCHER = Fetcher(SITE, delay=0.1)
SEARCH = f"{SITE}/nav/2/2/2/searchP"
LOG = logging.getLogger(__name__)


class Work(BaseModel):
    """A work and its publisher and performance-history evidence."""

    model_config = ConfigDict(extra="forbid")

    text: PublisherText
    publisher: NonEmptyText
    publisher_url: HttpURL | None = None
    performance_history: list[NonEmptyText] = Field(default_factory=list)


def work_url(value: str) -> str:
    """Canonicalize the publisher-scoped work identity, discarding navigation parameters."""
    url = urljoin(LISTING, value)
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.theatertexte.de" or parts.path != "/nav/2/2/3/werk":
        raise ValueError(f"Invalid theatertexte work URL: {url}")
    query = parse_qs(parts.query, keep_blank_values=True)
    if any(len(query.get(key, [])) != 1 or not query[key][0] for key in ("verlag_id", "wid")):
        raise ValueError(f"Invalid theatertexte work identity: {url}")
    return f"{LISTING}/werk?{urlencode({key: query[key][0] for key in ('verlag_id', 'wid')})}"


def parse_listing(html: str) -> list[str]:
    """Validate the displayed archive count before returning distinct work identities."""
    tree = HTMLParser(html)
    match = re.search(r"<span>\s*(\d+)\s*</span>\s+Neueintr", html)
    if match is None:
        raise ValueError("Missing theatertexte archive count")
    urls = []
    for node in tree.css('a[href*="/werk?"]'):
        href = node.attributes.get("href")
        if not href:
            raise ValueError("Work link has no URL")
        urls.append(work_url(href))
    if len(urls) != int(match[1]):
        raise ValueError(f"Archive count mismatch: expected {match[1]}, got {len(urls)}")
    return list(dict.fromkeys(urls))


def _text(node: LexborNode | None) -> str:
    return " ".join(node.text(separator=" ", strip=True).split()) if node is not None else ""


def _names(value: str) -> list[str]:
    result = []
    for raw_name in re.split(r"\s*/\s*", value):
        name = " ".join(raw_name.split())
        if "," in name:
            family, given = name.split(",", 1)
            name = f"{given.strip()} {family.strip()}".strip()
        if name:
            result.append(name)
    return list(dict.fromkeys(result))


def _fields(sidebar: LexborNode) -> dict[str, str]:
    fields = {}
    for paragraph in sidebar.css("p"):
        current = None
        values: list[str] = []
        for line in (line.strip() for line in paragraph.text(separator="\n", strip=True).splitlines()):
            if not line:
                continue
            if line.endswith(":") and line in {_text(label) for label in paragraph.css("b")}:
                if current is not None:
                    fields[current] = "\n".join(values)
                current, values = line[:-1].strip(), []
            elif current is not None:
                values.append(line)
        if current is not None:
            fields[current] = "\n".join(values)
    return fields


def _publisher(main: LexborNode) -> str:
    for label in main.css("b"):
        if _text(label) != "Vertrieb:":
            continue
        node = label.parent.next if label.parent else None
        while node is not None and node.tag == "-comment":
            node = node.next
        if node is not None and node.tag == "-text" and (name := _text(node)):
            return name
    raise ValueError("Missing theatertexte publisher name")


def _detail_fields(metadata: dict, sidebar: LexborNode, main: LexborNode) -> None:  # ruff: ignore[complex-structure]
    heading = sidebar.css_first('span[style*="font-size:22px"]')
    description = main.child
    while description is not None and description.tag in {"-text", "-comment"}:
        description = description.next
    if description is not None and description.tag == "div" and not description.attributes.get("id"):
        body = markdownify(description.html or "").strip()
        if body:
            metadata["description"] = body
    if heading is not None and heading.parent is not None:
        title_spans = heading.parent.css("span")
        if len(title_spans) > 1 and (subtitle := _text(title_spans[1])):
            metadata["original_title"] = (
                subtitle[1:-1].strip() if subtitle.startswith("(") and subtitle.endswith(")") else None
            )
            if not metadata["original_title"]:
                metadata.pop("original_title")
                metadata["subtitle"] = subtitle
    for paragraph in sidebar.css("p"):
        spans = [_text(span) for span in paragraph.css("span")]
        if spans and spans[0] in {"Sprechtheater", "Musiktheater"}:
            if len(spans) > 1:
                metadata["genre_labels"] = [label.strip() for label in spans[1].split(",") if label.strip()]
            if len(spans) > 2 and (age := re.search(r"\bab\s+(\d+)\s+Jahren", spans[2], re.IGNORECASE)):
                metadata["suggested_min_age"] = int(age[1])
            break


def _credit_fields(metadata: dict, fields: dict[str, str]) -> None:
    cast = " ".join(fields.get("Besetzung", "").split())
    for pattern, field in (
        (r"\b([1-9]\d*)\s*D\b", "women"),
        (r"\b([1-9]\d*)\s*H\b", "men"),
        (r"\b([1-9]\d*)\s*Darst\.", "total_cast"),
    ):
        if match := re.search(pattern, cast):
            metadata[f"{field}_min"] = int(match[1])
            metadata[f"{field}_max"] = int(match[1])
    if notes := fields.get("Besetzungshinweis"):
        metadata["cast_note"] = " ".join(notes.split())
    if original := fields.get("Originalsprache"):
        languages = {"Deutsch": "de", "Englisch": "en", "Französisch": "fr", "Italienisch": "it", "Spanisch": "es"}
        if code := languages.get(original):
            metadata["original_language"] = code
    if translator := fields.get("Übersetzer:in(nen)"):
        metadata["translators"] = _names(translator)
    if adapter := fields.get("Bearbeiter:in(nen)"):
        metadata["adapters"] = _names(adapter)


def parse_detail(html: str, url: str) -> Work:
    """Extract work-specific fields only, never publisher contact or registration content."""
    url = work_url(url)
    tree = HTMLParser(html)
    sidebar, main = tree.css_first("#linkespalte"), tree.css_first("#hauptspalte")
    if sidebar is None or main is None:
        raise ValueError(f"Missing theatertexte work columns: {url}")
    title = _text(sidebar.css_first('span[style*="font-size:22px"]'))
    if not title:
        raise ValueError(f"Missing theatertexte work title: {url}")
    fields = _fields(sidebar)
    italics = sidebar.css("i")
    names = _names(_text(italics[0])) if italics else []
    composer = len(italics) > 1 and "Komponist" in _text(italics[1])
    query = parse_qs(urlsplit(url).query)
    identifier = f"{query['verlag_id'][0]}:{query['wid'][0]}"
    metadata: dict = {
        "title": title,
        "url": url,
        "external_id": identifier,
        "composers" if composer else "authors": names,
    }
    _detail_fields(metadata, sidebar, main)
    _credit_fields(metadata, fields)
    if metadata.get("original_title") and not (metadata.get("translators") or metadata.get("adapters")):
        metadata["subtitle"] = f"({metadata.pop('original_title')})"
    if len(names) > 1 and not (metadata.get("translators") or metadata.get("adapters")):
        description = metadata.get("description", "")
        if re.search(r"\b(?:übersetz\w*|bearbeit\w*|textfassung\w*)", description, re.IGNORECASE):
            metadata["review_reason"] = (
                "Mehrere Autoren; Beschreibung nennt Übersetzung oder Bearbeitung. Rollen prüfen."
            )
    history = [line.strip() for line in fields.get("Aufführungsgeschichte", "").splitlines() if line.strip()]
    publisher = _publisher(main)
    metadata["source_metadata"] = {
        "publisher": publisher,
        "performance_history": history,
        "sidebar": sidebar.text(separator="\n", strip=True).strip(),
        "fields": {
            key: fields[key]
            for key in ("Werkangaben", "Originalsprache", "Besetzung", "Besetzungshinweis", "Dauer", "Instrumentierung")
            if fields.get(key)
        },
    }
    publisher_link = next(
        (node.attributes.get("href") for node in main.css("a[href]") if _text(node) == "Werk auf Homepage des Verlags"),
        None,
    )
    work = Work(
        text=PublisherText.model_validate(metadata),
        publisher=publisher,
        publisher_url=publisher_link,
        performance_history=history,
    )
    serialized = " ".join(work.model_dump_json().casefold().replace("\\n", " ").split())
    if any(value in serialized for value in ("nutzer registrieren", "verlagsportrait", "bezugsbedingungen")):
        raise ValueError(f"Unexpected publisher or registration content in work data: {url}")
    return work


def _path(directory: Path, url: str) -> Path:
    return directory / "works" / f"{digest(url)}.json"


class _SearchFetcher(Fetcher):
    async def _request(self, session: aiohttp.ClientSession, url: str) -> tuple[bytes, str] | str:
        if url != SEARCH:
            return await super()._request(session, url)
        fields = dict.fromkeys(
            [
                "autor",
                "komponist",
                "titel",
                "originaltitel",
                "uebersetzer",
                "bearbeiter",
                "synopse",
                "bereich",
                "ua_dse_de",
                "stoffrechte",
                "osp_sprache",
                "mundart",
                "Sprache",
                "verlag_id",
            ],
            "",
        )
        fields.update(
            damen_min="-1",
            damen_max="99",
            herren_min="-1",
            herren_max="99",
            darsteller_min="0",
            darsteller_max="0",
            dauer_min="0",
            dauer_max="0",
            alter="0",
        )
        async with session.post(url, data=fields, allow_redirects=False) as response:
            if response.status in REDIRECTS:
                return location(response, url)
            response.raise_for_status()
            return await self._read(response, url)


async def _catalogue_count(session: aiohttp.ClientSession) -> int:
    html = await _SearchFetcher(SITE).fetch(session, SEARCH)
    if not (match := re.search(r"(\d+)\s+Treffer", HTMLParser(html).text(separator=" ", strip=True))):
        raise ValueError("Missing theatertexte catalogue search count")
    return int(match[1])


async def download(directory: Path = DIRECTORY, *, limit: int | None = None, concurrency: int = 8) -> int:
    """Resume validated work snapshots; archive discovery never relies on the two-week feed."""
    if (limit is not None and limit < 1) or concurrency < 1:
        raise ValueError("Limit and concurrency must be positive")
    manifest_path = directory / "manifest.json"
    previous = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    last_success = previous.get("last_success")
    start = dt.date.fromisoformat(last_success).replace(day=1) if last_success else dt.date(1999, 1, 1)
    today = dt.date.today()
    manifest = {"last_success": last_success, "complete": False, "limit": limit}
    write_json(manifest_path, manifest)
    urls: dict[str, None] = {}
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=90),
        connector=aiohttp.TCPConnector(limit=concurrency),
        headers={"User-Agent": "TheatreDB-Theatertexte/1.0"},
        trust_env=True,
    ) as session:
        month = start
        while month <= today:
            page = await FETCHER.fetch(session, f"{LISTING}?archiv={month.year}-{month.month}")
            urls.update(dict.fromkeys(parse_listing(page)))
            if limit is not None and len(urls) >= limit:
                break
            month = dt.date(month.year + (month.month == 12), month.month % 12 + 1, 1)
        if limit is None and last_success is None:
            total = await _catalogue_count(session)
            if len(urls) != total:
                raise ValueError(f"Archive contains {len(urls)} unique works; catalogue search reports {total}")
        selected = list(urls)[:limit]

        async def work(url: str) -> None:
            path = _path(directory, url)
            if path.exists():
                cached = Work.model_validate_json(path.read_text(encoding="utf-8"))
                if cached.text.url != url:
                    raise ValueError(f"Work snapshot identity mismatch: {path}")
                return
            record = parse_detail(await FETCHER.fetch(session, url), url)
            write_json(path, record.model_dump(mode="json", exclude_none=True))

        with tqdm(total=len(selected), desc="Theatertexte", unit="work") as progress:
            await parallel(selected, work, concurrency, progress=progress)
    if limit is None:
        manifest.update(last_success=today.isoformat(), complete=True)
        write_json(manifest_path, manifest)
    return len(selected)


def parse_performance(line: str) -> dict | None:
    """Parse explicitly dated premiere entries; retain unrecognized entries as source evidence."""
    match = re.match(
        r"^(?:UA|U|Uraufführung|DSE|DEA|SEA|ÖEA|EA)(?:\s*\([^)]*\))?:\s*(.+)$",
        line,
        re.IGNORECASE,
    )
    if not match:
        return None
    content = match[1]
    dates = list(re.finditer(r"\b\d{1,2}\.\d{1,2}\.\d{4}\b", content))
    if len(dates) != 1:
        return None
    try:
        date = dt.datetime.strptime(dates[0][0], "%d.%m.%Y").date().isoformat()
    except ValueError:
        return None
    venue = (content[: dates[0].start()] + " " + content[dates[0].end() :]).strip(" ,.")
    director = None
    if direction := re.search(r"(?:[,.;]\s*|\s*\()(?:R|Regie):\s*(.+?)\)?$", venue, re.IGNORECASE):
        director = direction[1].strip()
        venue = venue[: direction.start()].strip(" ,.")
    if not venue:
        return None
    return {"premiere": date, "organization": venue, "director": director}


def _performance_proposals(
    session: Session,
    source: Source,
    work: Work,
    text: Text | ReconciliationCase,
    organizations: dict[str, list[Organization]],
) -> int:
    count = 0
    lines = []
    for line in work.performance_history:
        if lines and re.match(r"^(?:R|Regie):", line, re.IGNORECASE):
            lines[-1] += ", " + line
        else:
            lines.append(line)
    for line in lines:
        performance = parse_performance(line)
        if performance is None:
            if re.match(r"^(?:UA|U|Uraufführung|DSE|DEA|SEA|ÖEA|EA)\b", line, re.IGNORECASE):
                LOG.warning("Unparsed performance history at %s: %s", work.text.url, line)
            continue
        key = "performance:" + digest([work.text.url, line])
        context: dict = {"performance_history": line, "evidence_url": work.text.url}
        incoming = {"name": work.text.title, "premiere": performance["premiere"], "url": work.text.url}
        if isinstance(text, Text):
            context["text_ids"] = [str(text.id)]
        else:
            context["dependencies"] = [{"case_id": str(text.id), "field": "text_id"}]
        matches = organizations.get(normalize(performance["organization"]), [])
        if len(matches) == 1:
            incoming["organization_id"] = str(matches[0].id)
        else:
            organization = propose_record(
                EntityType.ORGANIZATION,
                {"name": performance["organization"]},
                source_id=source.id,
                record_key=key + ":organization",
                external_id=key + ":organization",
                context={"evidence_url": work.text.url},
                session=session,
            )
            context.setdefault("dependencies", []).append({"case_id": str(organization.id), "field": "organization_id"})
        if director := performance["director"]:
            person = propose_record(
                EntityType.PERSON,
                {"name": director, "type": ["director"]},
                source_id=source.id,
                record_key=key + ":director",
                external_id=key + ":director",
                context={"evidence_url": work.text.url},
                session=session,
            )
            context["directors"] = [director]
            context["credits"] = [{"case_id": str(person.id), "role": "director"}]
        propose_record(
            EntityType.PRODUCTION,
            incoming,
            source_id=source.id,
            record_key=key,
            external_id=key,
            context=context,
            reason="Theatertexte Aufführungsgeschichte",
            session=session,
        )
        count += 1
    return count


def import_works(session: Session, works: list[Work]) -> tuple[int, int]:
    """Import texts through publisher reconciliation and queue performance-history proposals."""
    if not works:
        raise ValueError("No theatertexte work snapshots found")
    observations = [work.text.model_dump(mode="json", exclude_none=True) for work in works]
    failed: set[int] = set()

    def on_error(index: int, error: ValueError) -> None:
        failed.add(index)
        work = works[index]
        LOG.error("Skipping Theatertexte work %r (%s): %s", work.text.title, work.text.url, error)

    with tqdm(total=len(works), desc="Theatertexte import", unit="work") as progress:
        results = ingest_text_metadata(session, "theatertexte.de", observations, progress=progress, on_error=on_error)
    imported_works = [work for index, work in enumerate(works) if index not in failed]
    source = session.exec(select(Source).where(Source.name == "theatertexte.de")).one()
    organizations: dict[str, list[Organization]] = {}
    for organization in session.exec(select(Organization)):
        organizations.setdefault(normalize(organization.name), []).append(organization)
    publishers: dict[str, Source] = {}
    performance_count = 0
    for work, result in tqdm(
        zip(imported_works, results, strict=True),
        total=len(results),
        desc="Theatertexte performances",
        unit="work",
    ):
        if work.publisher_url:
            publisher = publishers.get(work.publisher)
            if publisher is None:
                publisher = session.exec(select(Source).where(Source.name == work.publisher)).first()
                if publisher is None:
                    parts = urlsplit(work.publisher_url)
                    publisher = Source(name=work.publisher, base_url=f"{parts.scheme}://{parts.netloc}/")
                    session.add(publisher)
                    session.flush()
                publishers[work.publisher] = publisher
            observation = {
                "source_id": str(publisher.id),
                "title": work.text.title,
                "url": work.publisher_url,
            }
            if isinstance(result, Text):
                save_publisher_observation(session, result, observation)
            else:
                existing = result.context.get("publisher_observations", [])
                if observation not in existing:
                    result.context = {**result.context, "publisher_observations": [*existing, observation]}
                    session.add(result)
        performance_count += _performance_proposals(session, source, work, result, organizations)
    return len(results), performance_count


def main(argv: list[str] | None = None) -> None:
    """Download a resumable archive or import its validated snapshots."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    downloader = commands.add_parser("download")
    downloader.add_argument("--directory", type=Path, default=DIRECTORY)
    downloader.add_argument("--limit", type=int)
    downloader.add_argument("--concurrency", type=int, default=8)
    importer = commands.add_parser("import")
    importer.add_argument("--directory", type=Path, default=DIRECTORY)
    args = parser.parse_args(argv)
    if args.command == "download":
        count = asyncio.run(download(args.directory, limit=args.limit, concurrency=args.concurrency))
        print(f"Downloaded {count} theatertexte observations to {args.directory}")
    else:
        from backend.user_management import _get_engine, init_db  # ruff: ignore[import-outside-top-level]

        paths = sorted((args.directory / "works").glob("*.json"))
        works = []
        for path in tqdm(paths, desc="Theatertexte snapshots", unit="work"):
            try:
                works.append(Work.model_validate_json(path.read_text(encoding="utf-8")))
            except ValueError as error:
                LOG.error("Skipping invalid Theatertexte snapshot %s: %s", path, error)
        if not works:
            raise ValueError("No theatertexte work snapshots found")
        init_db()
        with Session(_get_engine()) as session:
            texts, performances = import_works(session, works)
            print("Committing Theatertexte import...", flush=True)
            session.commit()
        print(
            f"Imported {texts} texts; queued {performances} performance proposals; skipped {len(paths) - texts} works"
        )


if __name__ == "__main__":
    main()
