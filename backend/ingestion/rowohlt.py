"""Download public Rowohlt text metadata, then import offline through publisher reconciliation."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp
from markdownify import markdownify
from pydantic import BaseModel, Field, StrictInt
from selectolax.lexbor import LexborHTMLParser
from sqlmodel import Session, select
from tqdm import tqdm

from backend.crawling.http import Fetcher
from backend.ingestion.publishers import PublisherText, ingest_text_metadata
from backend.models import EntityType, Person, ReconciliationCase, Source, SourceRecord, Text, TextContribution
from backend.people import person_name_key
from backend.reconciliation import propose_record, resolve_id
from backend.texts import CreditPeople, family_roots_many
from backend.writes import EntityWriter, SourceObservation, record_source

API = "https://website-api.metadaten-holtzbrinckverlage.de/rowohlt-theater/plays"
WEBSITE = "https://www.rowohlt-theaterverlag.de"
DEFAULT_OUTPUT = Path("data/staged/rowohlt/plays.json")
logger = logging.getLogger(__name__)


class CatalogPage(BaseModel):
    """Pagination contract returned by the public API."""

    data: list[dict]
    page: StrictInt = Field(ge=1)
    total_items: StrictInt = Field(ge=0, alias="totalItems")
    total_pages: StrictInt = Field(ge=0, alias="totalPages")
    next_page_url: str | None = Field(default=None, alias="nextPageUrl")


def _names(play: dict, field: str) -> list[str]:
    names = []
    for person in play.get(field, []):
        name = " ".join(part for part in (person.get("givenName"), person.get("surname")) if part).strip()
        if not name:
            raise ValueError(f"Rowohlt {field} credit has no name")
        names.append(name)
    return list(dict.fromkeys(names))


def _text(value: str | None) -> str | None:
    return LexborHTMLParser(value).text(separator=" ", strip=True) or None if value else None


def _markdown(value: str | None) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError("Expected HTML text for Rowohlt description or rights note")
    return markdownify(value).strip() or None if value else None


def normalize_play(payload: dict) -> PublisherText:
    """Map explicit credits and source-book evidence; retain all other API fields verbatim."""
    play = payload["data"]["play"]
    identifier = play["id"]
    if type(identifier) is not int or identifier < 1:
        raise ValueError("Rowohlt play ID must be a positive integer")
    slug = play["seoUrl"]
    if not isinstance(slug, str) or not re.fullmatch(r"[\w-]+", slug) or not slug.endswith(f"-{identifier}"):
        raise ValueError("Rowohlt play slug does not match its ID")
    authors, translators, editors = (_names(play, field) for field in ("authors", "translators", "editors"))
    editor_label = _text(play.get("freeTextBeforeEditors")) or ""
    is_adaptation = bool(editors) and bool(re.search(r"bearbeitet|bearbeitung|fassung", editor_label, re.IGNORECASE))
    source_title = _text(play.get("titleBookTemplate"))
    source_author = _text(play.get("authorBookTemplate"))
    original_title = _text(play.get("originalTitle"))
    # Book-template metadata alone does not prove a particular dramatic adaptation exists.
    is_material = play.get("isNovelOrFilmMaterial") is True and not is_adaptation
    metadata: dict = {
        "url": f"{WEBSITE}/theaterstueck/{slug}",
        "external_id": str(identifier),
        "title": _text(play["title"]),
        "subtitle": _text(play.get("subtitle")),
        "subtitle_en": _text(play.get("subtitleEnglish")),
        "description": _markdown(play.get("description")),
        "description_en": _markdown(play.get("descriptionEnglish")),
        "language": "de",
        "original_language": play.get("originalLanguage"),
        "genre": "other" if is_material else "play",
        "genre_labels": play.get("genreLabel") or play.get("genre") or [],
        "keywords": play.get("keywords") or [],
        "authors": authors,
        "translators": translators,
        "adapters": editors if is_adaptation else [],
        "editors": [] if is_adaptation else editors,
        "cast_note": _text(play.get("castNote")),
        "cast_note_en": _text(play.get("castNoteEnglish")),
        "school_amateur_note": _markdown(play.get("freeTextSchoolAmateurPlay")),
        "foreign_rights_note": _markdown(play.get("foreignRightsText")),
        "translations_note": _markdown(play.get("translations")),
        "translations_note_en": _markdown(play.get("translationsEnglish")),
        "source_metadata": payload,
    }
    for upstream, field in (
        ("isFreeForSchoolAmateurPlay", "is_free_for_school_amateur_play"),
        ("isNovelOrFilmMaterial", "is_novel_or_film_material"),
        ("releasedForUdse", "released_for_udse"),
        ("hasRoleBook", "has_role_book"),
        ("foreignRights", "foreign_rights"),
    ):
        metadata[field] = play.get(upstream)
    metadata.update(_cast_metadata(play))
    age = play.get("ageRating")
    if isinstance(age, str) and (match := re.fullmatch(r"\s*(\d+)\+\s*", age)):
        metadata["suggested_min_age"] = int(match[1])
    if title := _text(play.get("titleEnglish")):
        metadata["titles"] = [{"title": title, "language": "en"}]
    if (performances := _text(play.get("performances"))) and "Uraufführung" in performances:
        metadata["world_premiere"] = performances
    if is_adaptation:
        metadata["authors"] = editors
        metadata["based_on"] = {
            "title": source_title or original_title or metadata["title"],
            "authors": [source_author] if source_author else authors,
            "genre": "other" if source_title else "play",
        }
    elif original_title:
        metadata["original_title"] = original_title
        if original_subtitle := _text(play.get("originalSubtitle")):
            metadata["original_subtitle"] = original_subtitle
    return PublisherText.model_validate({key: value for key, value in metadata.items() if value is not None})


def _cast_metadata(play: dict) -> dict:
    fields = {}
    for upstream, group in (("women", "women"), ("men", "men"), ("totalActors", "total_cast")):
        lower, upper = play.get(f"{upstream}Min"), play.get(f"{upstream}Max")
        if type(lower) is int and type(upper) is int and 0 <= upper < lower:
            logger.warning(
                "Rowohlt play %s: contradictory %s range %s..%s; omitted, raw values retained",
                play["id"],
                upstream,
                lower,
                upper,
            )
            continue
        fields[f"{group}_min"], fields[f"{group}_max"] = lower, upper
    return fields


def _api_url(value: str) -> str:
    url = urljoin(API, value)
    parsed, expected = urlsplit(url), urlsplit(API)
    if (
        parsed.scheme != expected.scheme
        or parsed.netloc != expected.netloc
        or parsed.path != expected.path
        or parsed.fragment
    ):
        raise ValueError(f"Unsafe Rowohlt pagination URL: {value}")
    return url


FETCHER = Fetcher(API, delay=0.2, accept=("json",))


async def _fetch(session: aiohttp.ClientSession, url: str) -> dict:
    return json.loads(await FETCHER.fetch(session, url))


async def download(*, limit: int | None = None, play_id: int | None = None) -> list[dict]:
    """Fetch complete details with progress; fail without producing a partial snapshot."""
    if (limit is not None and limit < 1) or (play_id is not None and play_id < 1):
        raise ValueError("limit and play_id must be positive")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=60), headers={"User-Agent": "theaterdb Rowohlt metadata downloader"}
    ) as session:
        with tqdm(total=1 if play_id is not None else None, desc="Rowohlt plays", unit="play") as progress:
            if play_id is not None:
                record = parse_detail(await _fetch(session, f"{API}/{play_id}"), play_id)
                progress.update()
                return [record.model_dump(mode="json", exclude_none=True)]
            return await _download_pages(session, limit, progress)


async def _download_pages(session: aiohttp.ClientSession, limit: int | None, progress: tqdm) -> list[dict]:
    records = []
    next_url: str | None = f"{API}?page=1&limit=100"
    visited, identifiers = set(), set()
    expected_page = 1
    total_items = None
    while next_url:
        url = _api_url(next_url)
        if url in visited:
            raise ValueError("Rowohlt pagination repeated a page")
        visited.add(url)
        page = CatalogPage.model_validate(await _fetch(session, url))
        if page.page != expected_page or not page.data:
            raise ValueError("Rowohlt pagination is incomplete or out of order")
        if total_items is not None and total_items != page.total_items:
            raise ValueError("Rowohlt catalog changed during download; retry")
        total_items = page.total_items
        if progress.total is None:
            progress.total = min(total_items, limit) if limit is not None else total_items
            progress.refresh()
        for item in page.data:
            identifier = _catalog_id(item, identifiers)
            identifiers.add(identifier)
            record = parse_detail(await _fetch(session, f"{API}/{identifier}"), identifier)
            records.append(record.model_dump(mode="json", exclude_none=True))
            progress.update()
            if limit is not None and len(records) >= limit:
                return records
        next_url = page.next_page_url
        expected_page += 1
    if len(records) != total_items:
        raise ValueError("Rowohlt catalog ended before all plays were downloaded")
    return records


def _catalog_id(item: dict, identifiers: set[int]) -> int:
    identifier = item["id"]
    if type(identifier) is not int or identifier < 1 or identifier in identifiers:
        raise ValueError("Rowohlt catalog contains an invalid or duplicate ID")
    return identifier


def parse_detail(payload: dict, identifier: int) -> PublisherText:
    """Normalize a detail response and verify the requested publisher identity."""
    record = normalize_play(payload)
    if record.external_id != str(identifier):
        raise ValueError("Rowohlt detail ID does not match request")
    return record


def _person_observations(
    session: Session, records: list[dict], results: list[Text | ReconciliationCase]
) -> tuple[dict[int, list[tuple[dict, str, set[uuid.UUID]]]], dict[str, set[int]]]:
    text_ids = {result.id for result in results if isinstance(result, Text)}
    roots = family_roots_many(session, text_ids)
    credits: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for text_id, person_id in session.exec(select(TextContribution.text_id, TextContribution.person_id)):
        credits[text_id].add(person_id)

    profiles: dict[int, list[tuple[dict, str, set[uuid.UUID]]]] = defaultdict(list)
    name_ids: dict[str, set[int]] = defaultdict(set)
    for record, result in zip(records, results, strict=True):
        play = record.get("source_metadata", {}).get("data", {}).get("play", {})
        linked = (
            set().union(*(credits[text.id] for text in [result, *roots[result.id]]))
            if isinstance(result, Text)
            else set()
        )
        for field in ("authors", "translators", "editors"):
            for profile in play.get(field, []):
                name = " ".join(part for part in (profile.get("givenName"), profile.get("surname")) if part).strip()
                identifier = profile.get("id")
                if type(identifier) is not int or identifier < 1:
                    if profile.get("vitaGerman") or profile.get("vitaEnglish"):
                        raise ValueError("Rowohlt person biography has no valid ID")
                    continue
                if not name:
                    raise ValueError("Rowohlt person has no name")
                name_ids[person_name_key(name)].add(identifier)
                profiles[identifier].append((profile, name, linked))
    return profiles, name_ids


def _person_target(
    session: Session,
    source: Source,
    identifier: int,
    observations: list[tuple[dict, str, set[uuid.UUID]]],
    name_ids: dict[str, set[int]],
    candidate_ids: set[uuid.UUID],
) -> Person | None:
    stored = session.exec(
        select(SourceRecord).where(
            SourceRecord.source_id == source.id,
            SourceRecord.entity_type == EntityType.PERSON,
            SourceRecord.record_key == f"id:{identifier}",
        )
    ).first()
    person_id = resolve_id(session, EntityType.PERSON, stored.entity_id) if stored else None
    names = {person_name_key(item[1]) for item in observations}
    credited_ids = set().union(*(item[2] for item in observations)) & candidate_ids
    if (
        person_id is None
        and len(names) == 1
        and len(name_ids[next(iter(names))]) == 1
        and len(candidate_ids) == len(credited_ids) == 1
    ):
        person_id = next(iter(credited_ids))
        other = session.exec(
            select(SourceRecord).where(
                SourceRecord.source_id == source.id,
                SourceRecord.entity_type == EntityType.PERSON,
                SourceRecord.entity_id == person_id,
            )
        ).all()
        if any(row.external_id and row.external_id != str(identifier) for row in other):
            person_id = None
    person = session.get(Person, person_id) if person_id else None
    if person_id and person is None:
        raise ValueError("Rowohlt person identity points to a missing person")
    return person


def import_people(session: Session, records: list[dict], results: list[Text | ReconciliationCase]) -> int:
    """Import credited biographies from retained play responses, or queue uncertain matches."""
    source = session.exec(select(Source).where(Source.name == "Rowohlt")).one()
    profiles, name_ids = _person_observations(session, records, results)
    people = CreditPeople(session)
    writes = EntityWriter(session, "rowohlt")
    pending = set()
    for identifier, observations in profiles.items():
        descriptions = {
            description for profile, _, _ in observations if (description := _markdown(profile.get("vitaGerman")))
        }
        if not descriptions:
            continue
        profile, name, _ = next(item for item in observations if _markdown(item[0].get("vitaGerman")))
        candidate_ids = set(people.candidate_ids(name))
        person = _person_target(session, source, identifier, observations, name_ids, candidate_ids)

        slug = profile.get("seoUrl")
        url = (
            f"{WEBSITE}/autor/{slug}"
            if profile.get("showDetailPage") and isinstance(slug, str) and re.fullmatch(rf"[\w-]+-{identifier}", slug)
            else None
        )
        if person:
            record_source(
                session,
                SourceObservation(
                    kind=EntityType.PERSON,
                    source_id=source.id,
                    record_key=f"id:{identifier}",
                    entity_id=person.id,
                    external_id=str(identifier),
                    external_url=url,
                    payload={"source_metadata": profile},
                    captured_at=None,
                ),
            )
        for description in sorted(descriptions):
            if person and len(descriptions) == 1 and not person.description:
                writes.update(person, {"description": description})
            elif not person or person.description != description:
                case = propose_record(
                    EntityType.PERSON,
                    {"name": name, "description": description},
                    source_id=source.id,
                    external_id=str(identifier),
                    external_url=url,
                    context={"candidate_ids": sorted(str(value) for value in candidate_ids)},
                    reason="Rowohlt: Personenbiografie oder Identität prüfen",
                    session=session,
                )
                if person and case.target_id is None and case.status == "pending":
                    case.target_id = person.id
                    session.add(case)
                if case.status == "pending":
                    pending.add(case.id)
    writes.finish()
    return len(pending)


def main(argv: list[str] | None = None) -> None:
    """Download without database writes, or import a validated snapshot in one transaction."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    downloader = commands.add_parser("download")
    downloader.add_argument("--limit", type=int)
    downloader.add_argument("--play-id", type=int)
    downloader.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    importer = commands.add_parser("import")
    importer.add_argument("--json", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    if args.command == "download":
        records = asyncio.run(download(limit=args.limit, play_id=args.play_id))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.output.with_suffix(args.output.suffix + ".tmp")
        try:
            temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(args.output)
        finally:
            temporary.unlink(missing_ok=True)
        print(f"Downloaded {len(records)} texts to {args.output}")
    else:
        from backend.user_management import _get_engine, init_db  # ruff: ignore[import-outside-top-level]

        records = json.loads(args.json.read_text(encoding="utf-8"))
        if not isinstance(records, list) or not records:
            raise ValueError("Expected a nonempty Rowohlt publisher snapshot")
        records = [
            PublisherText.model_validate(record).model_dump(mode="json", exclude_none=True) for record in records
        ]
        init_db()
        with Session(_get_engine()) as session:
            with tqdm(total=len(records), desc="Rowohlt import", unit="observation") as progress:
                results = ingest_text_metadata(session, "Rowohlt", records, progress=progress)
            person_pending = import_people(session, records, results)
            session.commit()
            pending = sum(getattr(result, "status", None) == "pending" for result in results)
        print(f"Imported {len(results)} observations; {pending} awaiting review; {person_pending} person reviews")


if __name__ == "__main__":
    main()
