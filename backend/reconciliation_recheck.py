"""Conservative one-time recheck of stale text-identity proposals."""

import uuid

from sqlmodel import Session, col, select

from backend.ingestion.publishers import _comparable, _known_metadata, _source_record, normalize_metadata
from backend.models import EntityRedirect, EntityType, LineageRelation, ReconciliationCase, Text, TextLineage
from backend.reconciliation import EMPTY, _preview, approve_case_in_session, normalize, resolve_id, union_values
from backend.texts import (
    TEXT_METADATA_FIELDS,
    TRANSLATION_SOURCE_REVIEW,
    CreditPeople,
    _author_matches,
    _match_text,
    _names,
    family_roots,
    matching_texts,
    work_family,
)
from backend.user_management import get_session

REASON = "Several works share this title; select a text."
_METADATA_CASE_FIELDS = frozenset(TEXT_METADATA_FIELDS) | {
    "original_language",
    "original_languages",
    "language",
    "original_title",
    "original_subtitle",
    "based_on",
    "lineage_relation",
    "title",
    "authors",
    "translators",
    "adapters",
}


def _candidate(session: Session, case: ReconciliationCase) -> uuid.UUID | None:
    data = case.incoming
    if (
        not data.get("title")
        or not data.get("authors")
        or data.get("translators")
        or data.get("adapters")
        or set(data) - _METADATA_CASE_FIELDS
    ):
        return None
    people = CreditPeople(session, review_nonexact=True)
    if any(len(people.candidate_ids(name)) != 1 for name in data["authors"]):
        return None
    matches = matching_texts(session, data["title"], data["authors"], people)
    families, uncertain = _author_matches(session, matches, {normalize(name) for name in data["authors"]}, strict=True)
    if len(families) != 1 or uncertain:
        return None
    candidates = {
        resolve_id(session, EntityType.TEXT, candidate) for candidate in case.context.get("candidate_ids", [])
    }
    with session.begin_nested() as probe:
        result = _match_text(session, data, None, people)
        target_id = result.id if isinstance(result, Text) else None
        probe.rollback()
    if target_id is None or target_id not in candidates:
        return None
    return target_id


def _has_conflicts(previous: dict, metadata: dict) -> bool:
    for key, value in metadata.items():
        if value in EMPTY:
            continue
        if key in {"languages", "original_languages"}:
            previous[key] = union_values(previous.get(key) or [], value)
            continue
        known = previous.get(key)
        if key in {"original_title", "original_language", "based_on"} and known in EMPTY:
            return True
        if known not in EMPTY and _comparable(value) != _comparable(known):
            return True
        previous[key] = value
    return False


def _translation_candidate(session: Session, case: ReconciliationCase) -> tuple[Text, Text] | None:
    data = case.incoming
    based_on = data.get("based_on")
    if (
        not data.get("title")
        or not data.get("authors")
        or not data.get("translators")
        or data.get("adapters")
        or set(data) - _METADATA_CASE_FIELDS
        or not isinstance(based_on, dict)
        or set(based_on) != {"text_id"}
        or data.get("lineage_relation") != LineageRelation.TRANSLATION
    ):
        return None
    source_id = resolve_id(session, EntityType.TEXT, based_on["text_id"])
    inputs = case.context.get("credit_inputs", [])
    if inputs != [{"source_id": str(source_id), "relation": LineageRelation.TRANSLATION.value}]:
        return None
    source = session.get(Text, source_id)
    if source is None or [root.id for root in family_roots(session, source_id)] != [source_id]:
        return None
    people = CreditPeople(session, review_nonexact=True)
    if any(len(people.candidate_ids(name)) != 1 for name in data["authors"]):
        return None
    if any(len(people.candidate_ids(name)) > 1 for name in data["translators"]):
        return None
    authors = {normalize(name) for name in data["authors"]}
    if _names(session, [source], "author") != authors:
        return None
    target = _unlinked_translation(session, case, source, authors)
    return (target, source) if target else None


def _unlinked_translation(session: Session, case: ReconciliationCase, source: Text, authors: set[str]) -> Text | None:
    data = case.incoming
    matches = [
        text
        for text in matching_texts(session, data["title"], data["authors"], CreditPeople(session, review_nonexact=True))
        if text.id != source.id
    ]
    if len(matches) != 1:
        return None
    target = matches[0]
    candidates = {resolve_id(session, EntityType.TEXT, item) for item in case.context.get("candidate_ids", [])}
    if target.id not in candidates or _names(session, [target], "author") != authors:
        return None
    if session.exec(
        select(TextLineage.id).where(
            (TextLineage.source_text_id == target.id) | (TextLineage.derived_text_id == target.id)
        )
    ).first():
        return None
    translators = {normalize(name) for name in data["translators"]}
    known_translators = _names(session, [target], "translator")
    if known_translators and known_translators != translators:
        return None
    if _competing_translation(session, case, target, source):
        return None
    if any(
        _names(session, [text], "translator") == translators
        for text in work_family(session, source.id)
        if text.id != source.id
    ):
        return None
    return target


def _competing_translation(session: Session, case: ReconciliationCase, target: Text, source: Text) -> bool:
    translators = {normalize(name) for name in case.incoming["translators"]}
    aliases, frontier = {target.id}, {target.id}
    while frontier:
        frontier = (
            set(
                session.exec(
                    select(EntityRedirect.old_id).where(
                        EntityRedirect.entity_type == EntityType.TEXT, col(EntityRedirect.target_id).in_(frontier)
                    )
                ).all()
            )
            - aliases
        )
        aliases.update(frontier)
    candidate_ids = {str(item) for item in aliases}
    pending = session.exec(
        select(ReconciliationCase.id, ReconciliationCase.incoming, ReconciliationCase.context["candidate_ids"]).where(
            ReconciliationCase.status == "pending",
            ReconciliationCase.entity_type == EntityType.TEXT,
            ReconciliationCase.operation == "link_text",
            ReconciliationCase.id != case.id,
        )
    )
    for _, incoming, candidates in pending:
        if not incoming.get("translators") or not candidate_ids.intersection(str(item) for item in candidates or []):
            continue
        other_source = incoming.get("based_on")
        if incoming.get("authors") and {normalize(name) for name in incoming["authors"]} != {
            normalize(name) for name in case.incoming["authors"]
        }:
            return True
        if {normalize(name) for name in incoming["translators"]} != translators:
            return True
        if other_source and (
            not isinstance(other_source, dict)
            or set(other_source) != {"text_id"}
            or resolve_id(session, EntityType.TEXT, other_source["text_id"]) != source.id
        ):
            return True
    return False


def _compatible_metadata(session: Session, case: ReconciliationCase, target: Text, source: Text | None = None) -> bool:
    if len(family_roots(session, target.id)) != 1:
        return False
    data = {key: value for key, value in case.incoming.items() if key not in {"based_on", "lineage_relation"}}
    previous = _known_metadata(session, target, {})
    previous["published_precision"] = target.published_precision
    if source is not None:
        previous["original_title"] = source.title
        previous["original_language"] = source.languages[0] if source.languages else None
        previous["original_languages"] = source.languages
        previous["original_subtitle"] = source.subtitle
    observations = []
    for observation in case.context.get("publisher_observations", []):
        source_id = uuid.UUID(str(observation["source_id"]))
        record = normalize_metadata({key: value for key, value in observation.items() if key != "source_id"})
        stored = _source_record(session, source_id, record)
        if stored and resolve_id(session, EntityType.TEXT, stored.entity_id) != target.id:
            return False
        metadata = record.model_dump(
            mode="json", exclude={"url", "external_id", "world_premiere", "source_metadata"}, exclude_none=True
        )
        for role in ("author", "translator", "composer", "lyricist", "adapter", "editor"):
            field = f"{role}s"
            if metadata.get(field) and not previous.get(field) and not data.get(field):
                return False
        observations.append(metadata)
    return all(not _has_conflicts(previous, metadata) for metadata in [data, *observations])


def recheck_text_case(session: Session, case_id: uuid.UUID) -> bool:
    """Approve a uniquely identified, conflict-free source proposal in the caller's transaction."""
    case = session.get(ReconciliationCase, case_id, with_for_update=True)
    if (
        case is None
        or case.status != "pending"
        or case.entity_type != EntityType.TEXT
        or case.operation != "link_text"
        or case.reason not in {REASON, TRANSLATION_SOURCE_REVIEW}
        or set(case.context)
        - (
            {"candidate_ids", "publisher_observations", "credit_inputs"}
            if case.reason == TRANSLATION_SOURCE_REVIEW
            else {"candidate_ids", "publisher_observations"}
        )
        or (case.source_id and not case.context.get("publisher_observations"))
    ):
        return False
    source = None
    if case.reason == TRANSLATION_SOURCE_REVIEW:
        pair = _translation_candidate(session, case)
        if pair is None or not case.context.get("publisher_observations"):
            return False
        target, source = pair
        target_id = target.id
    else:
        target_id = _candidate(session, case)
        if target_id is None:
            return False
        target = session.get(Text, target_id)
    if target is None:
        raise ValueError("Text candidate no longer exists")
    if not _compatible_metadata(session, case, target, source):
        return False
    preview = _preview(session, case, target_id)
    if preview["blocked"] or any(
        row["current"] not in EMPTY and _comparable(row["current"]) != _comparable(row["incoming"])
        for row in preview["fields"]
    ):
        return False
    approve_case_in_session(
        session,
        case_id,
        revision=preview["revision"],
        target_id=target_id,
        actor_id="automatic-recheck",
        note="Eindeutige Zuordnung ohne widersprüchliche Angaben automatisch geprüft.",
    )
    return True


def recheck_pending_text_cases() -> int:
    """Recheck existing cases, committing each safe decision independently."""
    with get_session() as session:
        ids = list(
            session.exec(
                select(ReconciliationCase.id).where(
                    ReconciliationCase.status == "pending",
                    ReconciliationCase.entity_type == EntityType.TEXT,
                    ReconciliationCase.operation == "link_text",
                    col(ReconciliationCase.reason).in_([REASON, TRANSLATION_SOURCE_REVIEW]),
                )
            ).all()
        )
    resolved = 0
    for case_id in ids:
        with get_session() as session:
            if recheck_text_case(session, case_id):
                session.commit()
                resolved += 1
    return resolved
