"""Offline publisher metadata ingestion using the shared text resolver."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from sqlite3 import Connection as SQLiteConnection

from pydantic import Field
from sqlalchemy import or_
from sqlalchemy.orm import SessionTransaction
from sqlmodel import Session, col, select
from tqdm import tqdm

from backend.ingestion.staging import HttpURL, NonEmptyText, StagedText
from backend.models import (
    EntitySource,
    EntityType,
    IngestionRun,
    Person,
    ReconciliationCase,
    Source,
    SourceRecord,
    Text,
    TextContribution,
)
from backend.reconciliation import canonical_url, normalize, resolve_id, stable_digest
from backend.text_identity import text_author_ids
from backend.texts import (
    TRANSLATION_SOURCE_REVIEW,
    CreditPeople,
    _names,
    family_roots,
    fill_text_metadata,
    matching_texts,
    resolve_staged_text,
)

PUBLISHERS = {
    "theatertexte.de": "https://www.theatertexte.de/",
    "Rowohlt": "https://www.rowohlt-theaterverlag.de/",
    "S. Fischer": "https://www.fischer-theater.de/",
    "Felix Bloch Erben": "https://www.felix-bloch-erben.de/",
    "Henschel": "https://www.henschel-schauspiel.de/",
    "Verlag der Autoren": "https://www.verlagderautoren.de/",
    "Deutscher Theaterverlag": "https://www.dtver.de/",
}
_PUBLISHER_ALIASES = {
    "sfischer": "S. Fischer",
    "vda": "Verlag der Autoren",
    "dtver": "Deutscher Theaterverlag",
    "rowohlttheaterverlag": "Rowohlt",
}
_FIELD_ALIASES = {
    "titel": "title",
    "originaltitel": "original_title",
    "originalsprache": "original_language",
    "autor": "authors",
    "autoren": "authors",
    "übersetzung": "translators",
    "ubersetzung": "translators",
    "sprache": "language",
    "beschreibung": "description",
    "inhalt": "description",
    "klappentext": "description",
    "ua": "world_premiere",
    "uraufführung": "world_premiere",
    "urauffuhrung": "world_premiere",
    "katalognummer": "publisher_catalogue_number",
    "verlagskatalognummer": "publisher_catalogue_number",
    "verlagsnummer": "publisher_catalogue_number",
}


class PublisherText(StagedText):
    """One validated publisher observation; UA is retained, not a publication date."""

    url: HttpURL
    external_id: NonEmptyText | None = None
    world_premiere: NonEmptyText | None = None
    review_reason: NonEmptyText | None = None
    source_metadata: dict = Field(default_factory=dict)


def publisher_name(name: str) -> str | None:
    """Return a known canonical publisher name, without guessing unknown publishers."""
    key = normalize(name).replace(" ", "")
    for publisher, url in PUBLISHERS.items():
        if key in {
            normalize(publisher).replace(" ", ""),
            normalize(url.split("//")[1].strip("/").removeprefix("www.")).replace(" ", ""),
        }:
            return publisher
    return _PUBLISHER_ALIASES.get(key)


def _publisher(name: str) -> str:
    publisher = publisher_name(name)
    if publisher is None:
        raise ValueError(f"Unknown publisher: {name}")
    return publisher


def normalize_metadata(record: Mapping[str, object]) -> PublisherText:
    """Accept normalized keys or common German publisher labels without guessing credits."""
    data: dict = {}
    for key, value in record.items():
        field = _FIELD_ALIASES.get(normalize(key), key)
        if field in data and data[field] != value:
            raise ValueError(f"Conflicting metadata for {field}")
        data[field] = value
    for field in ("authors", "translators", "composers", "lyricists", "adapters", "editors"):
        if isinstance(data.get(field), str):
            data[field] = [data[field]]
    return PublisherText.model_validate(data)


def _source_record(session: Session, source_id: uuid.UUID, record: PublisherText) -> SourceRecord | None:
    url = canonical_url(record.url)
    identities = [col(SourceRecord.record_key) == url, col(SourceRecord.external_url) == url]
    if record.external_id:
        identities.extend(
            [col(SourceRecord.record_key) == record.external_id, col(SourceRecord.external_id) == record.external_id]
        )
    rows = session.exec(
        select(SourceRecord).where(
            SourceRecord.source_id == source_id, SourceRecord.entity_type == EntityType.TEXT, or_(*identities)
        )
    ).all()
    targets = {resolve_id(session, EntityType.TEXT, row.entity_id) for row in rows}
    if len(targets) > 1:
        raise ValueError("Publisher identities point to different texts")
    return rows[0] if rows else None


def save_publisher_observation(session: Session, text: Text, observation: Mapping[str, object]) -> None:
    """Persist an accepted observation with source_id; never reassign another text's source identity."""
    source_id = uuid.UUID(str(observation["source_id"]))
    if session.get(Source, source_id) is None:
        raise ValueError("Publisher source not found")
    record = normalize_metadata({key: value for key, value in observation.items() if key != "source_id"})
    stored = _source_record(session, source_id, record)
    _save_publisher_observation(session, text, source_id, record, stored)


def _save_publisher_observation(
    session: Session,
    text: Text,
    source_id: uuid.UUID,
    record: PublisherText,
    stored: SourceRecord | None,
) -> None:
    if stored is not None and resolve_id(session, EntityType.TEXT, stored.entity_id) != text.id:
        raise ValueError(f"Publisher identity already links another text: {record.external_id or record.url}")
    url = canonical_url(record.url)
    roots = family_roots(session, text.id) if record.original_title else []
    targets = {text.id}
    if len(roots) == 1:
        targets.add(roots[0].id)
    for target_id in targets:
        link = session.exec(
            select(EntitySource).where(
                EntitySource.source_id == source_id,
                EntitySource.entity_type == EntityType.TEXT,
                EntitySource.entity_id == target_id,
            )
        ).first()
        if link is None:
            link = EntitySource(source_id=source_id, entity_type=EntityType.TEXT, entity_id=target_id)
        link.external_url = link.external_url or url
        if target_id == text.id:
            link.external_id = link.external_id or record.external_id
        session.add(link)
    if stored is None:
        stored = SourceRecord(
            source_id=source_id, entity_type=EntityType.TEXT, entity_id=text.id, record_key=record.external_id or url
        )
    stored.entity_id = text.id
    stored.external_id, stored.external_url = record.external_id or stored.external_id, url
    payload = record.model_dump(mode="json", exclude_none=True)
    stored.payload = {
        **stored.payload,
        **{key: value for key, value in payload.items() if value not in (None, [], "")},
    }
    session.add(stored)
    session.flush()


def resolve_publisher_observations(session: Session, text: Text, observations: Sequence[Mapping[str, object]]) -> None:
    """Persist publisher observations after an explicit text-link decision; caller commits."""
    for observation in observations:
        save_publisher_observation(session, text, observation)


def _comparable(value: object) -> object:
    if isinstance(value, str):
        return normalize(value)
    if isinstance(value, list):
        return sorted(stable_digest(_comparable(item)) for item in value)
    if isinstance(value, dict):
        return {key: _comparable(item) for key, item in value.items() if item not in (None, [], "")}
    return value


def _known_metadata(session: Session, text: Text, payload: dict) -> dict:
    previous = dict(payload)
    roots = family_roots(session, text.id)
    previous.setdefault("title", text.title)
    if "original_subtitle" not in previous and len(roots) == 1:
        previous["original_subtitle"] = roots[0].subtitle
    previous.setdefault("genre", text.genre)
    previous.setdefault("language", text.languages[0] if text.languages else None)
    previous.setdefault("languages", text.languages)
    previous.setdefault("published", text.published.isoformat() if text.published else None)
    for field in (
        "subtitle",
        "subtitle_en",
        "keywords",
        "genre_labels",
        "women_min",
        "women_max",
        "men_min",
        "men_max",
        "total_cast_min",
        "total_cast_max",
        "cast_note",
        "cast_note_en",
        "suggested_min_age",
        "description",
        "description_en",
        "is_free_for_school_amateur_play",
        "is_novel_or_film_material",
        "released_for_udse",
        "has_role_book",
        "foreign_rights",
        "school_amateur_note",
        "foreign_rights_note",
        "translations_note",
        "translations_note_en",
    ):
        if previous.get(field) in (None, "", []):
            previous[field] = getattr(text, field)
    if previous.get("original_title") and len(roots) == 1:
        previous.setdefault("original_languages", roots[0].languages)
        previous.setdefault("original_language", roots[0].languages[0] if roots[0].languages else None)
    for role in ("author", "translator", "composer", "lyricist", "adapter", "editor"):
        target = roots[0] if role == "author" and len(roots) == 1 else text
        if not previous.get(f"{role}s"):
            previous[f"{role}s"] = list(
                session.exec(
                    select(Person.name)
                    .join(TextContribution, col(TextContribution.person_id) == col(Person.id))
                    .where(TextContribution.text_id == target.id, TextContribution.role == role)
                ).all()
            )
    return previous


def _replay(
    session: Session,
    source: Source,
    stored: SourceRecord,
    metadata: dict,
    people: CreditPeople,
    *,
    record_key: str | None = None,
) -> Text | ReconciliationCase:
    text = session.get(Text, resolve_id(session, EntityType.TEXT, stored.entity_id))
    if text is None:
        raise ValueError("Publisher identity points to a missing text")
    previous = _known_metadata(session, text, stored.payload)
    conflicts = [
        key
        for key, value in metadata.items()
        if key not in {"languages", "original_languages"}
        and value not in (None, [], "")
        and previous.get(key) not in (None, [], "")
        and _comparable(value) != _comparable(previous[key])
    ]
    conflicts.extend(
        key
        for key in ("original_title", "original_language", "based_on")
        if metadata.get(key) and not previous.get(key)
    )
    if metadata.get("adapters") and not stored.payload.get("adapters"):
        conflicts.append("adapters")
    if conflicts:
        record_key = record_key or stored.record_key
        key = "publisher_text:" + stable_digest([str(source.id), record_key, metadata])
        case = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
        if case is None:
            case = ReconciliationCase(
                key=key,
                entity_type=EntityType.TEXT,
                operation="link_text",
                source_id=source.id,
                record_key=record_key,
                incoming=metadata,
                context={"candidate_ids": [str(text.id)], "existing": previous},
                reason="Publisher metadata changed: " + ", ".join(sorted(set(conflicts))),
            )
            session.add(case)
            session.flush()
        if case.status != "approved":
            return case
        return text
    _fill_known_text(session, text, metadata, people)
    return text


def _fill_known_text(session: Session, text: Text, metadata: dict, people: CreditPeople) -> None:
    fill_text_metadata(session, text, metadata)
    if metadata.get("original_subtitle"):
        roots = family_roots(session, text.id)
        if len(roots) == 1 and not roots[0].subtitle:
            roots[0].subtitle = metadata["original_subtitle"]
            session.add(roots[0])
    updates = {}
    if not text.languages and metadata.get("language"):
        updates["languages"] = [metadata["language"]]
    if updates:
        validated = Text.model_validate({**text.model_dump(), **updates})
        for key in updates:
            setattr(text, key, getattr(validated, key))
        session.add(text)
    roots = family_roots(session, text.id)
    for role in ("author", "translator", "composer", "lyricist", "adapter", "editor"):
        target = roots[0] if role == "author" and len(roots) == 1 else text
        if (
            session.exec(
                select(TextContribution.id).where(TextContribution.text_id == target.id, TextContribution.role == role)
            ).first()
            is not None
        ):
            continue
        people.add_credits(target, metadata.get(f"{role}s", []), role)


def _recheck_translation(session: Session, case: ReconciliationCase) -> Text | ReconciliationCase:
    if case.reason != TRANSLATION_SOURCE_REVIEW:
        return case
    from backend.reconciliation_recheck import recheck_text_case  # ruff: ignore[import-outside-top-level]

    if case.status != "approved" and not recheck_text_case(session, case.id):
        return case
    if case.target_id is None:
        raise ValueError("Automatically resolved text has no target")
    target = session.get(Text, case.target_id)
    if target is None:
        raise ValueError("Automatically resolved text no longer exists")
    return target


def _requested_review(
    session: Session,
    source: Source,
    record: PublisherText,
    metadata: dict,
    stored: SourceRecord | None,
    people: CreditPeople,
) -> Text | ReconciliationCase:
    if record.review_reason is None:
        raise ValueError("Publisher review requires a reason")
    key = "publisher_text:" + stable_digest(
        [str(source.id), record.external_id or record.url, metadata, record.review_reason]
    )
    case = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
    if case is None:
        if stored is not None:
            candidate_ids = [resolve_id(session, EntityType.TEXT, stored.entity_id)]
        else:
            candidate_ids = [
                text.id
                for title in dict.fromkeys(filter(None, (record.title, record.original_title)))
                for text in matching_texts(session, title, record.authors, people)
            ]
            if source.name == "theatertexte.de" and record.authors:
                ids = {identifier for name in record.authors for identifier in people.candidate_ids(name)}
                for text in people.author_texts(ids):
                    title_key = normalize(text.title)
                    if len(title_key) >= 4 and any(
                        title_key in normalize(title) for title in (record.title, record.original_title or "")
                    ):
                        candidate_ids.append(text.id)
        case = ReconciliationCase(
            key=key,
            entity_type=EntityType.TEXT,
            operation="link_text",
            source_id=source.id,
            record_key=record.external_id or canonical_url(record.url),
            incoming=metadata,
            context={"candidate_ids": sorted({str(identifier) for identifier in candidate_ids})},
            reason=record.review_reason,
        )
        session.add(case)
        session.flush()
    if case.status == "approved" and case.target_id is not None:
        target = session.get(Text, resolve_id(session, EntityType.TEXT, case.target_id))
        if target is None:
            raise ValueError("Approved publisher review points to a missing text")
        return target
    return case


def _theatertexte_review_reason(session: Session, record: PublisherText, people: CreditPeople) -> str | None:
    """Do not treat an unlinked version, or a plausible different title, as an original."""
    if not (record.translators or record.adapters) or record.based_on:
        return None
    if not record.authors:
        return "Autor des Originalwerks fehlt; bitte Vorlage dieser Fassung auswählen."
    title = record.original_title or record.title
    matches = matching_texts(session, title, record.authors, people)
    author_ids = [people.candidate_ids(name) for name in record.authors]
    if any(len(ids) > 1 for ids in author_ids):
        return "Autor des Originalwerks ist mehrdeutig; bitte Vorlage dieser Fassung auswählen."
    roots = {root.id: root for match in matches for root in family_roots(session, match.id)}
    root_authors = text_author_ids(session, set(roots))
    expected = {ids[0] for ids in author_ids if ids}
    matching_roots = [
        root for root in roots.values() if len(expected) == len(author_ids) and root_authors.get(root.id) == expected
    ]
    if matching_roots:
        if all(_names(session, [root], "translator") or _names(session, [root], "adapter") for root in matching_roots):
            return "Originalwerk fehlt oder ist selbst als Fassung erfasst; bitte Vorlage prüfen."
        return None
    if not record.original_title:
        return "Originaltitel fehlt; bitte Vorlage dieser Fassung auswählen."
    for candidate in people.author_texts(expected):
        key = normalize(candidate.title)
        if len(key) >= 4 and (key in normalize(title) or key in normalize(record.title)):
            return "Mögliche Vorlage mit abweichendem Titel; bitte Originalwerk prüfen."
    return None


def _ingest_text_record(
    session: Session,
    source: Source,
    record: PublisherText,
    people: CreditPeople,
    linked_record: SourceRecord | None = None,
) -> Text | ReconciliationCase:
    people.review_cases.clear()
    observation = record.model_dump(mode="json", exclude_none=True)
    metadata = record.model_dump(
        mode="json",
        exclude={"url", "external_id", "world_premiere", "source_metadata", "review_reason"},
        exclude_none=True,
    )
    stored = _source_record(session, source.id, record)
    reason = (
        _theatertexte_review_reason(session, record, people)
        if source.name == "theatertexte.de" and stored is None and not record.review_reason
        else None
    )
    if record.review_reason or reason:
        reviewed_record = record if record.review_reason else record.model_copy(update={"review_reason": reason})
        result = _requested_review(session, source, reviewed_record, metadata, stored, people)
    elif replay := stored or linked_record:
        result = _replay(
            session,
            source,
            replay,
            metadata,
            people,
            record_key=(record.external_id or canonical_url(record.url)) if stored is None else None,
        )
    else:
        result = resolve_staged_text(session, metadata, people=people)
    if isinstance(result, ReconciliationCase):
        if linked_record is not None:
            candidate = str(resolve_id(session, EntityType.TEXT, linked_record.entity_id))
            result.context = {
                **result.context,
                "candidate_ids": list(dict.fromkeys([*result.context.get("candidate_ids", []), candidate])),
            }
        result.source_id = result.source_id or source.id
        observations = result.context.get("publisher_observations", [])
        observation = {"source_id": str(source.id), **observation}
        result.context = {
            **result.context,
            "publisher_observations": observations if observation in observations else [*observations, observation],
        }
        session.add(result)
    else:
        _save_publisher_observation(session, result, source.id, record, stored)
    for credit_case in people.review_cases:
        credit_observation = {"source_id": str(source.id), **observation}
        observations = credit_case.context.get("publisher_observations", [])
        credit_case.context = {
            **credit_case.context,
            "publisher_observations": (
                observations if credit_observation in observations else [*observations, credit_observation]
            ),
        }
        session.add(credit_case)
    return result


def _record_savepoint(session: Session) -> SessionTransaction:
    connection = session.connection()
    driver = connection.connection.driver_connection
    # SQLite's legacy transaction mode does not begin a transaction for SAVEPOINT.
    if isinstance(driver, SQLiteConnection) and not driver.in_transaction:
        connection.exec_driver_sql("BEGIN")
    return session.begin_nested()


def _linked_records(
    records: Sequence[PublisherText], links: Sequence[SourceRecord | None] | None
) -> Sequence[SourceRecord | None]:
    if links is None:
        return [None] * len(records)
    if len(links) != len(records):
        raise ValueError("Publisher links must match the number of records")
    return links


def ingest_text_metadata(
    session: Session,
    source_name: str,
    records: Sequence[Mapping[str, object]],
    *,
    progress: tqdm | None = None,
    on_error: Callable[[int, ValueError], None] | None = None,
    linked_records: Sequence[SourceRecord | None] | None = None,
) -> list[Text | ReconciliationCase]:
    """Validate all records, then import; on_error reports rolled-back records by input index."""
    publisher = _publisher(source_name)
    validated = [normalize_metadata(record) for record in records]
    links = _linked_records(validated, linked_records)
    if not validated:
        return []
    source = session.exec(select(Source).where(Source.name == publisher)).first()
    if source is None:
        source = Source(name=publisher, base_url=PUBLISHERS[publisher])
        session.add(source)
        session.flush()
    results = []
    recheck = []
    people = CreditPeople(session, review_nonexact=True, review_similar_titles=publisher != "theatertexte.de")
    for index, (record, linked) in enumerate(zip(validated, links, strict=True)):
        try:
            with people.cached_author_texts(), _record_savepoint(session) if on_error is not None else nullcontext():
                result = _ingest_text_record(session, source, record, people, linked)
        except ValueError as error:
            if on_error is None:
                raise
            people.reset()
            on_error(index, error)
        else:
            if isinstance(result, ReconciliationCase) and not people.review_cases:
                recheck.append((len(results), result))
            results.append(result)
        finally:
            if progress is not None:
                progress.update()
    for index, case in recheck:
        results[index] = _recheck_translation(session, case)
    session.add(
        IngestionRun(
            source_name=publisher,
            kind="publisher",
            stats={
                "observations": len(results),
                "review": sum(isinstance(item, ReconciliationCase) for item in results),
            },
        )
    )
    return results
