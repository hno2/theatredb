"""Theatre uploads: enrich productions automatically and queue only real conflicts for review.

Matching is always restricted to the selected theatre. For every uploaded production:

* productions with different known premiere years are kept separate without review,
* same title (or same source page) without conflicting values: missing fields, people,
  text and the source are added automatically,
* no similar title in the theatre: the production is created with its people, text and source,
* otherwise a review case is queued; :func:`production_review` compares it side by side with the
  best fitting production and :func:`resolve_production_case` performs the merge in the backend.

People and texts are matched against existing records before anything is created.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections import Counter
from contextlib import nullcontext
from difflib import SequenceMatcher
from operator import itemgetter
from urllib.parse import urlsplit

from sqlalchemy import func
from sqlmodel import Session, col, select

from backend.config import (
    CREDIT_ROLES,
    PERFORMER_ROLES,
    RECLASSIFIED_ROLE_ALIASES,
    ROLE_LABELS,
    UNMAPPED_CREDIT_TITLES,
    canonical_role,
    credit_role,
)
from backend.config import PRODUCTION_FIELD_LABELS as FIELD_LABELS
from backend.date_precision import DatePrecision, date_interval, intervals_overlap, parse_date
from backend.ingestion.staging import validate_records
from backend.models import (
    EntitySource,
    EntityType,
    ImportRun,
    Organization,
    OrganizationVenue,
    Performance,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    ReconciliationCase,
    SeasonProduction,
    Source,
    SourceRecord,
    Text,
    TextContribution,
    Venue,
    normalize_character_name,
    normalize_person_name,
)
from backend.people import find_people_by_name, names_match, person_matches
from backend.reconciliation import (
    EMPTY,
    apply_credit,
    canonical_url,
    decide_case,
    entity_snapshot,
    normalize,
    resolve_id,
    stable_digest,
    union_values,
    validate_payload,
)
from backend.seasons import create_season, save_production
from backend.taxonomy import VOCABULARY
from backend.texts import CreditPeople, family_roots, link_production_text, resolve_staged_text
from backend.user_management import get_session
from backend.writes import EntityWriter, SourceObservation, record_source

OPERATION = "production_upload"
# Titles at or above this score are treated as "possibly the same production" and reviewed.
TITLE_THRESHOLD = 0.8
LIST_FIELDS = frozenset({"tags", "critics", "performance_dates"})
MAP_FIELDS = frozenset({"performance_venues"})
# Every source has its own page; a different URL is stored as source link, never a conflict.
FILL_ONLY_FIELDS = frozenset({"url"})
PERSON_FILL_FIELDS = ("description", "born", "born_precision", "died", "died_precision", "nationality")


def title_similarity(left: str, right: str) -> float:
    """Score title similarity from 0 to 1; a title fully contained in the other counts as similar."""
    left_number = re.match(r"^\s*(\d+)\.\s*(?=\D)", left)
    right_number = re.match(r"^\s*(\d+)\.\s*(?=\D)", right)
    if left_number and right_number and left_number[1].lstrip("0") != right_number[1].lstrip("0"):
        return 0.0
    left, right = normalize(left), normalize(right)
    if not left or not right:
        return 0.0
    if left_number and right_number:
        left = re.sub(r"^\d+", left_number[1].lstrip("0") or "0", left)
        right = re.sub(r"^\d+", right_number[1].lstrip("0") or "0", right)
    left_suffix = re.fullmatch(r"(.+)\s+(\d+)", left)
    right_suffix = re.fullmatch(r"(.+)\s+(\d+)", right)
    if (
        left_suffix
        and right_suffix
        and left_suffix[1] == right_suffix[1]
        and left_suffix[2].lstrip("0") != right_suffix[2].lstrip("0")
    ):
        return 0.0
    if left == right:
        return 1.0
    matcher = SequenceMatcher(None, left, right)
    score = matcher.ratio() if matcher.real_quick_ratio() >= TITLE_THRESHOLD else 0.0
    shorter, longer = sorted((left.split(), right.split()), key=len)
    if set(shorter) <= set(longer) and len("".join(shorter)) >= 4:
        score = max(score, 0.85)
    return round(score, 4)


def _clean(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"Expected text, got {type(value).__name__}")
    return value.strip() or None


def author_name(value: str | None) -> str | None:
    """Normalize author credit names through the shared persistence gate."""
    return normalize_person_name(value) if value else value


def _import_person_name(value: str) -> str:
    return normalize_person_name(value.strip().rstrip("*").strip())


def _authors(values: list[str]) -> list[str]:
    return list(dict.fromkeys(_import_person_name(part) for value in values for part in value.split(",")))


def _author_text(data: dict | None) -> dict | None:
    if data is None:
        return None
    result = dict(data)
    for field in ("authors", "translators", "composers", "lyricists", "adapters", "editors"):
        if field in result:
            result[field] = (
                _authors(result[field])
                if field == "authors"
                else list(dict.fromkeys(_import_person_name(name) for name in result[field]))
            )
    if isinstance(result.get("based_on"), dict):
        result["based_on"] = _author_text(result["based_on"])
    return result


def _text_people(data: dict | None) -> list[str]:
    if not data:
        return []
    names = [
        name
        for field in ("authors", "translators", "composers", "lyricists", "adapters", "editors")
        for name in data.get(field, [])
    ]
    return names + (_text_people(data["based_on"]) if isinstance(data.get("based_on"), dict) else [])


def _flag_person_name(session: Session, person: Person, name: str) -> None:
    if not name.startswith("*"):
        return
    key = stable_digest(["person_name_review", str(person.id), name])
    if session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first() is None:
        session.add(
            ReconciliationCase(
                key=key,
                entity_type=EntityType.PERSON,
                operation="person_name_review",
                target_id=person.id,
                reason=f"Personenname beginnt mit *: {name} · bitte prüfen.",
            )
        )
        session.flush()


def _flag_text_people(session: Session, data: dict | None) -> None:
    for name in _text_people(data):
        if name.startswith("*"):
            people = find_people_by_name(session, name)
            if len(people) == 1:
                _flag_person_name(session, people[0], name)


def _credit(member: dict) -> dict:
    raw_role = _clean(member.get("role_name"))
    raw_types = member.get("type") or raw_role or "actor"
    types = [
        kind
        for kind in dict.fromkeys(
            canonical_role(kind) for kind in (raw_types if isinstance(raw_types, list) else [raw_types])
        )
        if kind
    ]
    role = credit_role(raw_role) or types[0]
    if (
        canonical_role(role) not in CREDIT_ROLES
        and role not in UNMAPPED_CREDIT_TITLES
        and not role.startswith(("assistenz ", "leitung "))
    ):
        role = types[0]
    if types == ["actor"] and (
        role == "theatre_educator" or (raw_role and raw_role.casefold() in RECLASSIFIED_ROLE_ALIASES)
    ):
        types = [canonical_role(role)]
    return {
        "name": _import_person_name(member["name"]),
        "role": role,
        "character": normalize_character_name(
            _clean(member.get("character_name"))
            or (
                raw_role
                if role == "actor"
                and raw_role
                and raw_role.casefold() not in {"sonstige schauspiel", "schauspiel (diverse rollen)"}
                else None
            )
        )
        if canonical_role(role) in PERFORMER_ROLES
        else None,
        "types": types,
        "urls": list(dict.fromkeys([*([member["url"]] if member.get("url") else []), *member.get("urls", [])])),
        **{field: member.get(field) for field in PERSON_FILL_FIELDS},
    }


def prepare_record(record: dict) -> dict:
    """Turn one validated staging record into production fields, credits and authors."""
    members = list(record.get("memberships", []))
    tags = {" ".join(tag.casefold().split()) for tag in record.get("tags", [])}
    categories = {
        code
        for code, label, _, aliases in VOCABULARY
        if tags.intersection(" ".join(value.casefold().split()) for value in (code, label, *aliases))
    }
    theatrical_chorus = (
        (bool(categories & {"form.schauspiel", "form.performance", "audience.jung"}) or "jugend" in tags)
        and not categories & {"form.oper", "form.musical", "form.konzert"}
        and (record.get("text") or {}).get("genre") not in {"opera", "musical"}
    )
    credits = []
    split_author_evidence = []
    for member in members:
        credit = _credit(member)
        if theatrical_chorus and (member.get("role_name") or "").strip().casefold() == "chor":
            credit["role"] = "actor"
            credit["types"] = list(
                dict.fromkeys(["actor", *(kind for kind in credit["types"] if kind not in {"singer", "musician"})])
            )
            credit["character"] = normalize_character_name(member.get("character_name") or "Chor")
        if credit["role"] == "author" and "," in member["name"]:
            split_author_evidence.append(member)
            credits.extend(
                _credit({"name": name, "type": "author", "role_name": "author"}) for name in _authors([member["name"]])
            )
        else:
            credits.append(credit)
    for author in _authors([record["author"]]) if _clean(record.get("author")) else []:
        if not any(normalize(credit["name"]) == normalize(author) for credit in credits):
            credits.append(_credit({"name": author, "type": "author", "role_name": "author"}))
    premiere = _clean(record.get("premiere"))
    incoming = validate_payload(
        EntityType.PRODUCTION,
        {
            "name": record["title"].strip(),
            "description": _clean(record.get("description")),
            "premiere": dt.datetime.fromisoformat(premiere).isoformat() if premiere else None,
            "premiere_precision": record.get("premiere_precision"),
            "performance_dates": record.get("performance_dates", []),
            "performance_venues": record.get("performance_venues", {}),
            "duration": record.get("duration"),
            "suggested_min_age": record.get("suggested_min_age"),
            "url": record.get("url"),
            "tags": record.get("tags", []),
            "critics": record.get("critics", []),
        },
        complete=True,
    )
    return {
        "incoming": incoming,
        "credits": credits,
        **({"split_author_evidence": split_author_evidence} if split_author_evidence else {}),
        "authors": list(dict.fromkeys(c["name"] for c in credits if c["role"] == "author")),
        "text": _author_text(record.get("text")),
        "texts": [parsed for raw in record.get("texts") or [] if (parsed := _author_text(raw))],
        "translators": list(dict.fromkeys(c["name"] for c in credits if c["role"] == "translator")),
        "schedule": record.get("schedule"),
        "season_entries": record.get("season_entries", []),
        "record_key": canonical_url(record["url"]) if record.get("url") else None,
    }


# --- comparison -----------------------------------------------------------------------------------------------


def _same(field: str, left: object, right: object) -> bool:
    if isinstance(left, str) and isinstance(right, str):
        return normalize(left) == normalize(right) if field == "name" else left.split() == right.split()
    return left == right


def _list_field_result(current: object, incoming: object) -> tuple[object, object, str, object]:
    current = current if isinstance(current, list) else []
    incoming = incoming if isinstance(incoming, list) else []
    result = union_values(current, incoming)
    if not current and not incoming:
        status = "empty"
    elif not incoming:
        status = "kept"
    elif not current:
        status = "new"
    else:
        status = "same" if result == current else "extended"
    return current, incoming, status, result


def _map_field_result(current: object, incoming: object) -> tuple[object, object, str, object]:
    current = current if isinstance(current, dict) else {}
    incoming = incoming if isinstance(incoming, dict) else {}
    conflicts = {key for key, value in incoming.items() if key in current and current[key] != value}
    result = current if conflicts else {**current, **incoming}
    if conflicts:
        status = "conflict"
    elif not incoming:
        status = "kept" if current else "empty"
    elif not current:
        status = "new"
    else:
        status = "same" if result == current else "extended"
    return current, incoming, status, result


def _scalar_field_result(field: str, current: object, incoming: object) -> tuple[str, object]:
    if current in EMPTY and incoming in EMPTY:
        return "empty", None
    if incoming in EMPTY:
        return "kept", current
    if current in EMPTY:
        return "new", incoming
    if _same(field, current, incoming):
        return "same", current
    return ("kept" if field in FILL_ONLY_FIELDS else "conflict"), current


def _field_row(field: str, current: object, incoming: object) -> dict:
    """Classify one field: same, new (fills a gap), extended (list), kept (only existing) or conflict."""
    if field in LIST_FIELDS:
        current, incoming, status, result = _list_field_result(current, incoming)
    elif field in MAP_FIELDS:
        current, incoming, status, result = _map_field_result(current, incoming)
    else:
        status, result = _scalar_field_result(field, current, incoming)
    return {
        "field": field,
        "label": FIELD_LABELS[field],
        "existing": current,
        "incoming": incoming,
        "result": result,
        "status": status,
    }


def _members(session: Session, production: Production | None) -> list[tuple[ProductionMembership, Person]]:
    if production is None:
        return []
    return list(
        session.exec(
            select(ProductionMembership, Person)
            .join(Person, col(Person.id) == col(ProductionMembership.person_id))
            .where(ProductionMembership.production_id == production.id)
            .order_by(col(Person.name))
        ).all()
    )


def _credit_matches(credit: dict, membership: ProductionMembership, person: Person) -> bool:
    if not person_matches(person, credit["name"], allow_initials=True):
        return False
    role = credit_role(membership.role_name)
    return role == credit["role"] or (
        credit["role"] == "actor" and bool(credit["character"]) and membership.role_name == credit["character"]
    )


def _directors_conflict(members: list[tuple[ProductionMembership, Person]], credits: list[dict]) -> bool:
    existing = [p for m, p in members if canonical_role(m.role_name) == "director"]
    incoming = [c["name"] for c in credits if canonical_role(c["role"]) == "director"]
    return bool(
        existing and incoming and not any(person_matches(p, n, allow_initials=True) for p in existing for n in incoming)
    )


def _find_person(
    session: Session,
    credit: dict,
    *,
    production: Production | None,
    organization_id: uuid.UUID,
    source_id: uuid.UUID | None,
    people_lookup: CreditPeople | None = None,
    members: list[tuple[ProductionMembership, Person]] | None = None,
) -> Person | None:
    """Find an existing person: source identity, production cast, then unique (theatre-preferred) namesake."""
    if source_id:
        for url in credit["urls"]:
            key = canonical_url(url)
            identity = (
                session.exec(
                    select(SourceRecord.entity_id).where(
                        SourceRecord.source_id == source_id,
                        SourceRecord.entity_type == EntityType.PERSON,
                        SourceRecord.record_key == key,
                    )
                ).first()
                or session.exec(
                    select(EntitySource.entity_id).where(
                        EntitySource.source_id == source_id,
                        EntitySource.entity_type == EntityType.PERSON,
                        col(EntitySource.external_url).in_([url, key]),
                    )
                ).first()
            )
            person = session.get(Person, resolve_id(session, EntityType.PERSON, identity)) if identity else None
            if person:
                return person
    cast = {person.id: person for _, person in (_members(session, production) if members is None else members)}
    for initials in (False, True):
        local = [person for person in cast.values() if person_matches(person, credit["name"], allow_initials=initials)]
        if len(local) == 1:
            return local[0]
        if local:
            break
    rows = (
        list(
            session.exec(
                select(Person)
                .where(col(Person.id).in_(people_lookup.candidate_ids(credit["name"])))
                .order_by(col(Person.id))
            )
        )
        if people_lookup is not None
        else find_people_by_name(session, credit["name"])
    )
    if len(rows) <= 1:
        return rows[0] if rows else None
    rows = [row for row in rows if normalize(row.name) == normalize(credit["name"])]
    if not rows:
        return None
    # Namesakes: prefer the person who already works at this theatre, then the most credited one.
    local = dict(
        session.exec(
            select(ProductionMembership.person_id, func.count())
            .join(Production, col(Production.id) == col(ProductionMembership.production_id))
            .where(
                Production.organization_id == organization_id,
                col(ProductionMembership.person_id).in_([row.id for row in rows]),
            )
            .group_by(col(ProductionMembership.person_id))
        ).all()
    )
    return min(rows, key=lambda row: (-local.get(row.id, 0), -len(row.production_memberships), str(row.id)))


def _people_rows(
    session: Session,
    production: Production | None,
    credits: list[dict],
    organization_id: uuid.UUID,
    source_id: uuid.UUID | None,
    *,
    people_lookup: CreditPeople | None = None,
) -> list[dict]:
    members = _members(session, production)
    matched: set[uuid.UUID] = set()
    rows = []
    for index, credit in enumerate(credits):
        known = _find_person(
            session,
            credit,
            production=production,
            organization_id=organization_id,
            source_id=source_id,
            people_lookup=people_lookup,
            members=members,
        )
        match = next(
            (
                m
                for m, p in members
                if known and p.id == known.id and m.id not in matched and _credit_matches(credit, m, p)
            ),
            None,
        )
        if match:
            matched.add(match.id)
            status = "same"
        else:
            status = "new_known" if known else "new_person"
        rows.append(
            {
                "name": credit["name"],
                "role": credit["role"],
                "character": credit["character"],
                "status": status,
                "credit_index": index,
            }
        )
    rows.extend(
        {
            "name": person.name,
            "role": canonical_role(membership.role_name),
            "character": membership.character_name,
            "status": "kept",
        }
        for membership, person in members
        if membership.id not in matched
    )
    return rows


def _text_authors(session: Session, text_id: uuid.UUID) -> list[Person]:
    roots = family_roots(session, text_id)
    rows = session.exec(
        select(Person, TextContribution.role)
        .join(TextContribution, col(TextContribution.person_id) == col(Person.id))
        .where(col(TextContribution.text_id).in_([text.id for text in roots]))
        .order_by(col(Person.name))
    ).all()
    return list({person.id: person for person, role in rows if canonical_role(role) == "author"}.values())


def _text_label(title: str, authors: list[str]) -> str:
    return f"{title} ({', '.join(authors)})" if authors else title


def _production_texts(session: Session, production: Production | None) -> list[Text]:
    if production is None:
        return []
    return list(
        session.exec(
            select(Text)
            .join(ProductionText, col(ProductionText.text_id) == col(Text.id))
            .where(ProductionText.production_id == production.id)
            .order_by(col(Text.title), col(Text.id))
        ).all()
    )


def _item_texts(item: dict) -> list[dict]:
    if texts := item.get("texts"):
        return [dict(entry) for entry in texts]
    if text := item.get("text"):
        return [dict(text)]
    return []


def _text_row(session: Session, production: Production | None, item: dict) -> dict:
    staged_texts = _item_texts(item)
    if item.get("pasted_evidence") and not staged_texts:
        existing = "; ".join(text.title for text in _production_texts(session, production)) or None
        return {
            "field": "text",
            "label": "Werk / Autor:in",
            "existing": existing,
            "incoming": None,
            "result": existing,
            "status": "kept",
        }
    incoming_authors: list[str] = []
    if len(staged_texts) > 1:
        incoming = "; ".join(
            _text_label(
                entry.get("title") or item["incoming"]["name"],
                list(dict.fromkeys(normalize_person_name(name) for name in (entry.get("authors") or []))),
            )
            for entry in staged_texts
        )
    else:
        text_data = staged_texts[0] if staged_texts else {}
        incoming_title = text_data.get("title") or item["incoming"]["name"]
        incoming_authors = list(
            dict.fromkeys(normalize_person_name(name) for name in (text_data.get("authors") or item["authors"]))
        )
        incoming = _text_label(incoming_title, incoming_authors)
    existing_texts = _production_texts(session, production)
    if not existing_texts:
        return {
            "field": "text",
            "label": "Werk / Autor:in",
            "existing": None,
            "incoming": incoming,
            "result": incoming,
            "status": "new",
        }
    if len(staged_texts) > 1:
        existing_labels = [
            _text_label(text.title, [person.name for person in _text_authors(session, text.id)])
            for text in existing_texts
        ]
        existing = "; ".join(existing_labels)
        existing_titles = {normalize(text.title) for text in existing_texts}
        incoming_titles = {normalize(entry.get("title") or item["incoming"]["name"]) for entry in staged_texts}
        status = "same" if incoming_titles <= existing_titles else "extended"
        result = existing if status == "same" else "; ".join(dict.fromkeys([*existing_labels, incoming]))
        return {
            "field": "text",
            "label": "Werk / Autor:in",
            "existing": existing,
            "incoming": incoming,
            "result": result,
            "status": status,
        }
    text = existing_texts[0]
    author_people = _text_authors(session, text.id)
    authors = [person.name for person in author_people]
    existing = "; ".join(
        _text_label(item_text.title, [person.name for person in _text_authors(session, item_text.id)])
        for item_text in existing_texts
    )
    canonical_authors = []
    for name in incoming_authors:
        matches = [person for person in author_people if person_matches(person, name, allow_initials=True)]
        canonical_authors.append(matches[0].name if len(matches) == 1 else name)
    known, new = {normalize(name) for name in authors}, {normalize(name) for name in canonical_authors}
    if not new or new <= known:
        status = "same" if new else "kept"
    elif known and not known & new:
        status = "conflict"
    else:
        status = "extended"
    result = (
        existing
        if status in {"same", "kept", "conflict"}
        else _text_label(text.title, list(dict.fromkeys([*authors, *incoming_authors])))
    )
    return {
        "field": "text",
        "label": "Werk / Autor:in",
        "existing": existing,
        "incoming": incoming,
        "result": result,
        "status": status,
    }


def _production_updates(comparison: dict, item: dict, choices: dict[str, str]) -> dict:
    updates = {
        row["field"]: row["incoming"] if row["status"] == "conflict" else row["result"]
        for row in comparison["fields"]
        if row["field"] in FIELD_LABELS
        and (
            row["status"] in {"new", "extended"}
            or (row["status"] == "conflict" and choices.get(row["field"]) == "incoming")
        )
    }
    if "premiere" in updates:
        updates["premiere_precision"] = item["incoming"].get("premiere_precision")
    return updates


def _compare(
    session: Session,
    production: Production | None,
    item: dict,
    organization_id: uuid.UUID,
    source_id: uuid.UUID | None,
    *,
    people_lookup: CreditPeople | None = None,
) -> dict:
    current = entity_snapshot(production) if production else {}
    fields = [_field_row(field, current.get(field), item["incoming"].get(field)) for field in FIELD_LABELS]
    if item.get("schedule") is not None:
        venue_row = next(row for row in fields if row["field"] == "performance_venues")
        venue_row["status"], venue_row["result"] = "kept", venue_row["existing"]
    date_row = next(row for row in fields if row["field"] == "premiere")
    old, new = current.get("premiere"), item["incoming"].get("premiere")
    old_precision, new_precision = current.get("premiere_precision"), item["incoming"].get("premiere_precision")
    date_row["existing_precision"], date_row["incoming_precision"] = old_precision, new_precision
    if old and new:
        old_interval = date_interval(parse_date(old)[0], DatePrecision(old_precision or "day"))
        new_interval = date_interval(parse_date(new)[0], DatePrecision(new_precision or "day"))
        if intervals_overlap(old_interval, new_interval):
            more_precise = list(DatePrecision).index(DatePrecision(new_precision or "day")) > list(DatePrecision).index(
                DatePrecision(old_precision or "day")
            )
            date_row["status"] = "extended" if more_precise else "same"
            date_row["result"] = new if more_precise else old
        else:
            date_row["status"], date_row["result"] = "conflict", old
    fields.append(_text_row(session, production, item))
    people = _people_rows(session, production, item["credits"], organization_id, source_id, people_lookup=people_lookup)
    conflicts = [row["field"] for row in fields if row["status"] == "conflict"]
    if production and _directors_conflict(_members(session, production), item["credits"]):
        conflicts.append("director")
    return {"fields": fields, "people": people, "conflicts": conflicts}


# --- applying -------------------------------------------------------------------------------------------------


def _resolve_person(
    writes: EntityWriter,
    credit: dict,
    *,
    production: Production,
    organization_id: uuid.UUID,
    source_id: uuid.UUID,
    captured_at: dt.datetime | None,
) -> tuple[Person, bool]:
    session = writes.session
    person = _find_person(session, credit, production=production, organization_id=organization_id, source_id=source_id)
    changed = person is None
    if person is None:
        person = writes.create(
            Person,
            {
                "name": credit["name"],
                "type": credit["types"],
                "urls": credit["urls"],
                **{field: credit.get(field) for field in PERSON_FILL_FIELDS},
            },
        )
    else:
        before = entity_snapshot(person)
        updates = {
            "type": union_values(person.type or [], credit["types"]),
            "alt_names": union_values(
                person.alt_names or [], [credit["name"]] if person.name != credit["name"] else []
            ),
            "urls": union_values(person.urls or [], credit["urls"]),
            **{
                field: credit[field]
                for field in PERSON_FILL_FIELDS
                if credit.get(field) not in EMPTY
                and before.get(field) in EMPTY
                and (not field.endswith("_precision") or before.get(field.removesuffix("_precision")) in EMPTY)
            },
        }
        changed = writes.update(person, updates)
    if credit["urls"]:
        record_source(
            session,
            SourceObservation(
                source_id=source_id,
                kind=EntityType.PERSON,
                entity_id=person.id,
                record_key=canonical_url(credit["urls"][0]),
                external_url=canonical_url(credit["urls"][0]),
                payload={"credit": credit},
                captured_at=captured_at,
            ),
        )
    return person, changed


def _apply_one_text(
    session: Session,
    production: Production,
    text_data: dict,
    *,
    current: Text | None,
    replace: bool,
    replace_all: bool,
) -> bool:
    resolved = resolve_staged_text(session, text_data)
    if isinstance(resolved, ReconciliationCase):
        context = resolved.context or {}
        production_ids = list(context.get("production_ids", []))
        if context.get("production_id"):
            production_ids.append(context["production_id"])
        production_ids.append(str(production.id))
        resolved.context = {
            **context,
            "production_id": str(production.id),
            "production_ids": list(dict.fromkeys(production_ids)),
        }
        session.add(resolved)
        return False
    if not isinstance(resolved, Text):
        raise TypeError("resolve_staged_text must return Text or ReconciliationCase")
    if (
        current
        and not replace
        and not text_data.get("translators")
        and resolved.id != current.id
        and resolved.id in {root.id for root in family_roots(session, current.id)}
    ):
        return False
    return link_production_text(
        session,
        production.id,
        resolved.id,
        replace_ids={current.id} if current and not replace_all else None,
        replace_all=replace_all,
    )


def _apply_text(session: Session, production: Production, item: dict, *, replace: bool = False) -> bool:
    existing_texts = _production_texts(session, production)
    staged_texts = item.get("texts") or []
    if len(staged_texts) > 1:
        changed = False
        for index, raw in enumerate(staged_texts):
            text_data = dict(raw)
            text_data.setdefault("title", item["incoming"]["name"])
            changed |= _apply_one_text(
                session,
                production,
                text_data,
                current=None,
                replace=replace,
                replace_all=replace and index == 0,
            )
        return changed
    current = existing_texts[0] if existing_texts else None
    text_data = dict(staged_texts[0] if staged_texts else (item.get("text") or {}))
    text_data["authors"] = text_data.get("authors") or item["authors"]
    text_data["translators"] = list(dict.fromkeys([*text_data.get("translators", []), *item.get("translators", [])]))
    if current and not replace and not item.get("text") and not staged_texts and not text_data["translators"]:
        return False
    text_data.setdefault("title", current.title if current and not replace else item["incoming"]["name"])
    if current and not replace and current.languages:
        text_data.setdefault("language", current.languages[0])
    return _apply_one_text(
        session,
        production,
        text_data,
        current=current,
        replace=replace,
        replace_all=replace,
    )


def _apply_programme(
    writes: EntityWriter,
    production: Production,
    item: dict,
    source_id: uuid.UUID,
    captured_at: dt.datetime | None,
    actor_id: str | None,
) -> bool:
    if item.get("schedule") is None and not item.get("season_entries"):
        return False
    session = writes.session
    records = session.exec(
        select(SourceRecord).where(
            SourceRecord.entity_type == EntityType.PRODUCTION,
            SourceRecord.source_id == source_id,
        )
    ).all()
    previous = next((row for row in records if row.record_key == item["record_key"]), None)
    if (
        previous
        and previous.captured_at
        and (captured_at is None or captured_at < previous.captured_at.replace(tzinfo=dt.UTC))
    ):
        return False
    changed = False
    schedule = item.get("schedule")
    if schedule is not None:
        old_incoming = (previous.payload.get("incoming") or {}) if previous else {}
        old_dates = set(old_incoming.get("performance_dates", []))
        removed = {date for date in old_dates if date[:7] in schedule["covered_months"]}
        old_venues = old_incoming.get("performance_venues", {})
        removed_venues = {date for date in old_venues if date[:7] in schedule["covered_months"]}
        changed |= _replace_source_schedule(
            writes,
            production,
            source_id,
            removed,
            item["incoming"]["performance_dates"],
            removed_venues,
            item["incoming"]["performance_venues"],
        )
        ids = {event["identifier"] for event in schedule["events"]}
        for record in records:
            if record.record_key == item["record_key"] or not record.payload.get("schedule"):
                continue
            if record.captured_at and (captured_at is None or captured_at < record.captured_at.replace(tzinfo=dt.UTC)):
                continue
            old_events = record.payload["schedule"]["events"]
            moved = {event["start_date"] for event in old_events if event["identifier"] in ids}
            if moved:
                old = session.get(Production, resolve_id(session, EntityType.PRODUCTION, record.entity_id))
                if old and old.id != production.id and old.organization_id == production.organization_id:
                    old_venues = (record.payload.get("incoming") or {}).get("performance_venues", {})
                    changed |= _replace_source_schedule(
                        writes,
                        old,
                        source_id,
                        moved,
                        [],
                        {date for date in old_venues if date in moved},
                        {},
                    )
    return changed | _apply_seasons(session, production, item.get("season_entries", []), actor_id)


def _apply_seasons(session: Session, production: Production, entries: list[dict], actor_id: str | None) -> bool:
    changed = False
    for entry in entries:
        existing = session.exec(
            select(SeasonProduction).where(
                SeasonProduction.organization_id == production.organization_id,
                SeasonProduction.production_id == production.id,
                SeasonProduction.season_start_year == entry["season_start_year"],
            )
        ).one_or_none()
        date = dt.date.fromisoformat(entry["date"]) if entry["date"] else None
        if existing and existing.kind == entry["kind"] and existing.date == date:
            continue
        if production.organization_id is None:
            raise ValueError("Season assignment requires a theatre")
        create_season(session, production.organization_id, entry["season_start_year"], actor_id=actor_id)
        save_production(
            session,
            production.organization_id,
            production.id,
            entry["season_start_year"],
            kind=entry["kind"],
            date=date,
            actor_id=actor_id,
        )
        changed = True
    return changed


def _replace_source_schedule(
    writes: EntityWriter,
    production: Production,
    source_id: uuid.UUID,
    removed_dates: set[str],
    incoming_dates: list[str],
    removed_venues: set[str],
    incoming_venues: dict[str, str],
) -> bool:
    records = writes.session.exec(
        select(SourceRecord).where(
            SourceRecord.entity_type == EntityType.PRODUCTION,
            SourceRecord.entity_id == production.id,
            SourceRecord.source_id != source_id,
        )
    ).all()
    protected_dates = {
        date for record in records for date in (record.payload.get("incoming") or {}).get("performance_dates", [])
    }
    protected_venues = {
        date for record in records for date in (record.payload.get("incoming") or {}).get("performance_venues", {})
    }
    dates = sorted(set(production.performance_dates) - (removed_dates - protected_dates) | set(incoming_dates))
    venues = {
        date: venue
        for date, venue in production.performance_venues.items()
        if date not in removed_venues or date in protected_venues
    }
    venues.update({date: venue for date, venue in incoming_venues.items() if date not in protected_venues})
    return writes.update(production, {"performance_dates": dates, "performance_venues": venues})


def _venue_matches(session: Session, production: Production, item: dict) -> list[dict]:
    labels = item["incoming"].get("performance_venues", {})
    if not labels:
        return []
    linked = {
        row.date: row for row in session.exec(select(Performance).where(Performance.production_id == production.id))
    }
    associated = {
        row.venue_id
        for row in session.exec(
            select(OrganizationVenue).where(OrganizationVenue.organization_id == production.organization_id)
        ).all()
    }
    venues = session.exec(select(Venue)).all()
    venues_by_id = {venue.id: venue for venue in venues}
    organizations = {org.id: org.name for org in session.exec(select(Organization)).all()}
    result = []
    for date, label in sorted(labels.items()):
        if date not in production.performance_dates or production.performance_venues.get(date) != label:
            continue
        name = " ".join(label.casefold().split())
        existing = linked.get(date)
        existing_venue = venues_by_id.get(existing.venue_id) if existing else None
        if existing_venue and " ".join(existing_venue.name.casefold().split()) == name:
            continue
        matches = [venue for venue in venues if " ".join(venue.name.casefold().split()) == name]
        if matches or existing:
            result.append(
                {
                    "date": date,
                    "label": label,
                    "existing_id": str(existing.venue_id) if existing else None,
                    "existing_name": existing_venue.name if existing_venue else None,
                    "candidates": sorted(
                        [
                            {
                                "id": str(venue.id),
                                "name": venue.name,
                                "operator": organizations.get(venue.organization_id) if venue.organization_id else None,
                                "locality": venue.address_locality,
                                "street_address": venue.street_address,
                                "postal_code": venue.postal_code,
                                "country": venue.address_country,
                                "associated": venue.organization_id == production.organization_id
                                or venue.id in associated,
                            }
                            for venue in matches
                        ],
                        key=lambda candidate: (candidate["name"], candidate["operator"] or "", candidate["id"]),
                    ),
                }
            )
    return result


def _venue_match_digest(row: dict) -> str:
    return stable_digest({key: value for key, value in row.items() if key not in {"existing_id", "existing_name"}})


def _sync_venue_review(
    session: Session,
    production: Production,
    item: dict,
    organization: Organization,
    source_id: uuid.UUID,
    captured_at: dt.datetime | None,
    actor_id: str | None,
) -> tuple[bool, bool]:
    reviewed = {
        digest
        for case in session.exec(
            select(ReconciliationCase).where(
                ReconciliationCase.operation == OPERATION,
                ReconciliationCase.status == "approved",
                ReconciliationCase.source_id == source_id,
                ReconciliationCase.record_key == item["record_key"],
            )
        ).all()
        if case.context.get("venue_only") and case.target_id == production.id
        for digest in case.context.get("decision", {}).get("reviewed_matches", [])
    }
    writes = EntityWriter(session, actor_id)
    changed = False
    for row in _venue_matches(session, production, item):
        associated = [candidate for candidate in row["candidates"] if candidate["associated"]]
        if _venue_match_digest(row) not in reviewed and not row["existing_id"] and len(associated) == 1:
            writes.create(
                Performance,
                {"production_id": production.id, "date": row["date"], "venue_id": associated[0]["id"]},
            )
            changed = True
    writes.finish()
    matches = [row for row in _venue_matches(session, production, item) if _venue_match_digest(row) not in reviewed]
    key = stable_digest(["performance_venue_review", str(source_id), str(production.id), matches]) if matches else None
    pending = session.exec(
        select(ReconciliationCase).where(
            ReconciliationCase.operation == OPERATION,
            ReconciliationCase.status == "pending",
            ReconciliationCase.source_id == source_id,
            ReconciliationCase.record_key == item["record_key"],
        )
    ).all()
    for case in pending:
        if case.context.get("venue_only") and case.key != key:
            case.status, case.decision_note = "rejected", "Durch neueren Upload ersetzt"
            case.decided_at = dt.datetime.now(dt.UTC)
            session.add(case)
    if not key:
        return changed, False
    case = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
    if case:
        if case.status == "rejected" and case.decision_note == "Durch neueren Upload ersetzt":
            case.status, case.decision_note, case.decided_at = "pending", None, None
            session.add(case)
        return changed, case.status == "pending"
    case = ReconciliationCase(
        key=key,
        entity_type=EntityType.PRODUCTION,
        operation=OPERATION,
        source_id=source_id,
        record_key=item["record_key"],
        incoming=item["incoming"],
        context={
            "venue_only": True,
            "organization_id": str(organization.id),
            "suggested_target_id": str(production.id),
            "credits": [],
            "authors": [],
            "external_url": item["record_key"],
            "venue_dates": [row["date"] for row in matches],
        },
        reason="Spielstätten zuordnen",
        captured_at=captured_at,
        actor_id=actor_id,
    )
    session.add(case)
    session.flush()
    return changed, True


def apply_production(
    session: Session,
    production: Production | None,
    item: dict,
    *,
    organization_id: uuid.UUID,
    source_id: uuid.UUID,
    captured_at: dt.datetime | None,
    choices: dict[str, str],
    actor_id: str | None,
) -> tuple[Production, bool]:
    """Apply prepared theatre evidence with history, never committing the session.

    Matching remains the import adapter's job. Conflicts keep existing values
    unless explicitly chosen; missing fields and relationships are filled.
    """
    writes = EntityWriter(session, actor_id)
    if production is None:
        production = writes.create(Production, {**item["incoming"], "organization_id": organization_id})
        changed, text_conflict, director_choice = True, False, "incoming"
    else:
        if production.organization_id != organization_id:
            raise ValueError("Only productions of the same theatre can be merged")
        comparison = _compare(session, production, item, organization_id, source_id)
        updates = _production_updates(comparison, item, choices)
        if item.get("schedule") is not None:
            updates.pop("performance_dates", None)
            updates.pop("performance_venues", None)
        changed = writes.update(production, updates)
        text_conflict = "text" in comparison["conflicts"]
        director_choice = choices.get("director", "existing") if "director" in comparison["conflicts"] else "incoming"
    if (
        choices.get("director") == "incoming"
        and director_choice == "incoming"
        and any(canonical_role(credit["role"]) == "director" for credit in item["credits"])
    ):
        # Explicitly chosen: the uploaded direction replaces the existing one.
        for membership, _ in _members(session, production):
            if canonical_role(membership.role_name) == "director":
                writes.record(membership, "delete")
                session.delete(membership)
                changed = True
        session.flush()
    for credit in item["credits"]:
        if canonical_role(credit["role"]) == "director" and director_choice != "incoming":
            continue
        person, person_changed = _resolve_person(
            writes,
            credit,
            production=production,
            organization_id=organization_id,
            source_id=source_id,
            captured_at=captured_at,
        )
        _flag_person_name(session, person, credit["name"])
        changed |= person_changed
        changed |= apply_credit(writes, production, person.id, credit["role"], credit["character"])
        session.flush()
    if (not item.get("pasted_evidence") or _item_texts(item)) and (
        not text_conflict or choices.get("text") == "incoming"
    ):
        changed |= _apply_text(session, production, item, replace=text_conflict)
        _flag_text_people(session, item.get("text"))
    changed |= _apply_programme(writes, production, item, source_id, captured_at, actor_id)
    changed |= record_source(
        session,
        SourceObservation(
            source_id=source_id,
            kind=EntityType.PRODUCTION,
            entity_id=production.id,
            record_key=item["record_key"],
            external_url=item.get("external_url", item["record_key"]),
            payload={
                "incoming": item["incoming"],
                "credits": item["credits"],
                **(
                    {"split_author_evidence": item["split_author_evidence"]}
                    if item.get("split_author_evidence")
                    else {}
                ),
                "text": item.get("text"),
                **({"texts": item["texts"]} if item.get("texts") else {}),
                "schedule": item.get("schedule"),
                "season_entries": item.get("season_entries", []),
                **({"pasted_evidence": item["pasted_evidence"]} if item.get("pasted_evidence") else {}),
            },
            captured_at=captured_at,
        ),
        reassign=True,
    )
    writes.finish()
    return production, changed


# --- upload ---------------------------------------------------------------------------------------------------


def _source_production(
    session: Session, source_id: uuid.UUID, record_key: str, organization_id: uuid.UUID
) -> tuple[Production | None, dt.datetime | None]:
    record = session.exec(
        select(SourceRecord).where(
            SourceRecord.source_id == source_id,
            SourceRecord.entity_type == EntityType.PRODUCTION,
            SourceRecord.record_key == record_key,
        )
    ).first()
    if record is None:
        return None, None
    production = session.get(Production, resolve_id(session, EntityType.PRODUCTION, record.entity_id))
    if production is None or production.organization_id != organization_id:
        return None, None
    return production, record.captured_at


def _queue(
    session: Session,
    item: dict,
    *,
    organization: Organization,
    source_id: uuid.UUID,
    captured_at: dt.datetime | None,
    suggested: Production,
    reason: str,
    actor_id: str | None,
) -> ReconciliationCase:
    key = stable_digest([OPERATION, str(source_id), str(organization.id), item, captured_at])
    case = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
    if case:
        return case
    # A newer upload of the same source page supersedes older open cases.
    for older in session.exec(
        select(ReconciliationCase).where(
            ReconciliationCase.operation == OPERATION,
            ReconciliationCase.status == "pending",
            ReconciliationCase.source_id == source_id,
            ReconciliationCase.record_key == item["record_key"],
        )
    ).all():
        older.status, older.decision_note = "rejected", "Durch neueren Upload ersetzt"
        older.decided_at = dt.datetime.now(dt.UTC)
        session.add(older)
    case = ReconciliationCase(
        key=key,
        entity_type=EntityType.PRODUCTION,
        operation=OPERATION,
        source_id=source_id,
        record_key=item["record_key"],
        incoming=item["incoming"],
        context={
            "organization_id": str(organization.id),
            "credits": item["credits"],
            **({"split_author_evidence": item["split_author_evidence"]} if item.get("split_author_evidence") else {}),
            "authors": item["authors"],
            "text": item.get("text"),
            **({"texts": item["texts"]} if item.get("texts") else {}),
            "translators": item.get("translators", []),
            "external_url": item["record_key"],
            "record_key": item["record_key"],
            "suggested_target_id": str(suggested.id),
            "schedule": item.get("schedule"),
            "season_entries": item.get("season_entries", []),
        },
        reason=reason,
        captured_at=captured_at,
        actor_id=actor_id,
    )
    session.add(case)
    session.flush()
    return case


def _conflict_reason(conflicts: list[str]) -> str:
    labels = {**FIELD_LABELS, "text": "Werk / Autor:in", "director": "Regie"}
    return "Abweichend: " + ", ".join(labels[field] for field in conflicts)


def _refresh_linked_programme(
    session: Session,
    production: Production,
    item: dict,
    source_id: uuid.UUID,
    captured_at: dt.datetime | None,
    actor_id: str | None,
) -> None:
    writes = EntityWriter(session, actor_id)
    _apply_programme(writes, production, item, source_id, captured_at, actor_id)
    previous = session.exec(
        select(SourceRecord).where(
            SourceRecord.source_id == source_id,
            SourceRecord.entity_type == EntityType.PRODUCTION,
            SourceRecord.record_key == item["record_key"],
        )
    ).one()
    record_source(
        session,
        SourceObservation(
            source_id=source_id,
            kind=EntityType.PRODUCTION,
            entity_id=production.id,
            record_key=item["record_key"],
            external_url=item["record_key"],
            captured_at=captured_at,
            payload={
                "incoming": {
                    **previous.payload.get("incoming", {}),
                    "performance_dates": item["incoming"]["performance_dates"],
                    "performance_venues": item["incoming"]["performance_venues"],
                },
                "schedule": item["schedule"],
                "season_entries": item.get("season_entries", []),
            },
        ),
    )
    writes.finish()


def _ingest_one(
    session: Session,
    item: dict,
    *,
    organization: Organization,
    productions: list[Production],
    source_id: uuid.UUID,
    captured_at: dt.datetime | None,
    actor_id: str | None,
) -> str:
    def apply(production: Production | None) -> tuple[Production, bool]:
        return apply_production(
            session,
            production,
            item,
            organization_id=organization.id,
            source_id=source_id,
            captured_at=captured_at,
            choices={},
            actor_id=actor_id,
        )

    linked, linked_at = _source_production(session, source_id, item["record_key"], organization.id)
    premiere = item["incoming"].get("premiere")
    year = parse_date(premiere)[0].year if premiere else None
    candidates = [row for row in productions if year is None or row.premiere is None or row.premiere.year == year]
    if linked and linked not in candidates:
        linked = None
    if (
        linked
        and linked_at
        and (captured_at is None or captured_at.replace(tzinfo=dt.UTC) < linked_at.replace(tzinfo=dt.UTC))
    ):
        # Older snapshot of an already imported page: only fill gaps, never override newer source data.
        return "merged" if apply(linked)[1] else "unchanged"
    name = normalize(item["incoming"]["name"])
    exact = [linked] if linked else [row for row in candidates if normalize(row.name) == name]
    compared = [(row, _compare(session, row, item, organization.id, source_id)["conflicts"]) for row in exact]
    clean = [row for row, conflicts in compared if not conflicts]
    if len(clean) == 1:
        production, changed = apply(clean[0])
        venues_changed, review = _sync_venue_review(
            session, production, item, organization, source_id, captured_at, actor_id
        )
        return "review" if review else "merged" if changed or venues_changed else "unchanged"
    if linked and item.get("schedule") is not None:
        _refresh_linked_programme(session, linked, item, source_id, captured_at, actor_id)
    if compared:
        suggested, reason = (
            compared[0][0],
            _conflict_reason(compared[0][1]) if compared[0][1] else "Mehrere gleichnamige Produktionen",
        )
    else:
        scored = [(title_similarity(item["incoming"]["name"], row.name), row) for row in candidates]
        best_score, best = max(scored, key=itemgetter(0), default=(0.0, None))
        if best is None or best_score < TITLE_THRESHOLD:
            production = apply(None)[0]
            productions.append(production)
            _, review = _sync_venue_review(session, production, item, organization, source_id, captured_at, actor_id)
            return "review" if review else "created"
        suggested, reason = best, f"Ähnlicher Titel ({best_score:.0%})"
    case = _queue(
        session,
        item,
        organization=organization,
        suggested=suggested,
        reason=reason,
        source_id=source_id,
        captured_at=captured_at,
        actor_id=actor_id,
    )
    return "review" if case.status == "pending" else "unchanged"


def ingest_records(
    records: object,
    *,
    organization_id: uuid.UUID | str,
    source_name: str,
    actor_id: str | None,
    captured_at: dt.datetime | None = None,
    source_base_url: str | None = None,
    file_name: str | None = None,
    source_id: uuid.UUID | None = None,
    session: Session | None = None,
    scope: str | None = None,
) -> dict[str, list[str]]:
    """Import an uploaded theatre snapshot atomically; return production titles per outcome.

    Outcomes: ``merged`` (existing production enriched), ``unchanged``, ``created`` and
    ``review`` (conflict or similar title queued for :func:`production_review`).
    Every call is logged as an :class:`ImportRun` for the scraping overview.
    A supplied session leaves commit ownership with the caller (crawl checkpoints
    and imported data must commit together). ``source_id`` binds an existing source.
    """
    if not source_name.strip():
        raise ValueError("A source name is required")
    if captured_at and captured_at.tzinfo is None:
        raise ValueError("captured_at must include a timezone")
    captured_at = captured_at.astimezone(dt.UTC) if captured_at else None
    records = validate_records(records)
    items = [prepare_record(record) for record in records]
    result: dict[str, list[str]] = {"merged": [], "unchanged": [], "created": [], "review": []}
    owns_session = session is None
    with get_session() if owns_session else nullcontext(session) as session:
        if session is None:
            raise TypeError("An active import session is required")
        organization = session.get(Organization, uuid.UUID(str(organization_id)))
        if organization is None:
            raise ValueError("Theatre not found")
        source = (
            session.get(Source, source_id)
            if source_id is not None
            else session.exec(select(Source).where(Source.name == source_name.strip())).first()
        )
        if source_id is not None and source is None:
            raise ValueError("Source not found")
        if source is None:
            base_url = (
                canonical_url(source_base_url)
                if source_base_url
                else f"https://{urlsplit(items[0]['record_key']).netloc}/"
            )
            source = Source(name=source_name.strip(), base_url=base_url)
            session.add(source)
            session.flush()
        productions = list(session.exec(select(Production).where(Production.organization_id == organization.id)).all())
        for item in items:
            outcome = _ingest_one(
                session,
                item,
                organization=organization,
                productions=productions,
                source_id=source.id,
                captured_at=captured_at,
                actor_id=actor_id,
            )
            result[outcome].append(item["incoming"]["name"])
        hosts = Counter(url_host(item["record_key"]) for item in items)
        session.add(
            ImportRun(
                organization_id=organization.id,
                source_id=source.id,
                file_name=file_name,
                scope=scope or scrape_scope(file_name),
                website=hosts.most_common(1)[0][0] if hosts else None,
                captured_at=captured_at,
                actor_id=actor_id,
                total=len(items),
                merged=len(result["merged"]),
                created=len(result["created"]),
                review=len(result["review"]),
                unchanged=len(result["unchanged"]),
            )
        )
        if owns_session:
            session.commit()
        else:
            session.flush()
    return result


def url_host(url: str | None) -> str | None:
    """Lower-case host without ``www.`` for comparing a URL with a theatre's website."""
    host = urlsplit(url or "").hostname
    return host.removeprefix("www.") if host else None


def scrape_scope(file_name: str | None) -> str | None:
    """Read the scrape scope (``all`` or ``limit-<n>``) from a snapshot filename written by the scraper."""
    match = re.search(r"_(all|limit-\d+)-(?:no-)?people-[0-9a-f]+_productions\.json$", file_name or "")
    return match[1] if match else None


# --- conflict review ------------------------------------------------------------------------------------------


def production_label(production: Production | dict, theatre: str | None) -> str:
    """Human label for a production: title, premiere date and theatre (never the UUID)."""
    data = production if isinstance(production, dict) else entity_snapshot(production)
    parts = [data["name"]]
    if data.get("premiere"):
        parts.append("Premiere " + dt.date.fromisoformat(str(data["premiere"])[:10]).strftime("%d.%m.%Y"))
    if theatre:
        parts.append(theatre)
    return " · ".join(parts)


def count_production_cases(*, status: str = "pending") -> int:
    """Count upload conflicts without loading case payloads or theatre records."""
    with get_session() as session:
        return session.exec(
            select(func.count())
            .select_from(ReconciliationCase)
            .where(ReconciliationCase.operation == OPERATION, ReconciliationCase.status == status)
        ).one()


def list_production_cases(
    *, status: str = "pending", organization_id: str | None = None, query: str = ""
) -> list[dict]:
    """List upload review cases with theatre names, oldest first."""
    with get_session() as session:
        cases = session.exec(
            select(ReconciliationCase)
            .where(ReconciliationCase.operation == OPERATION, ReconciliationCase.status == status)
            .order_by(col(ReconciliationCase.created_at), col(ReconciliationCase.id))
            .limit(1000)
        ).all()
        theatres = {str(org.id): org.name for org in session.exec(select(Organization)).all()}
        needle = normalize(query) if query.strip() else ""
        return [
            {
                "id": str(case.id),
                "name": case.incoming["name"],
                "theatre": theatres.get(case.context["organization_id"], "Unbekanntes Theater"),
                "organization_id": case.context["organization_id"],
                "reason": case.reason,
            }
            for case in cases
            if (organization_id is None or case.context["organization_id"] == organization_id)
            and needle in normalize(case.incoming["name"])
        ]


def _load_case(session: Session, case_id: uuid.UUID | str, *, lock: bool = False) -> ReconciliationCase:
    case = session.get(ReconciliationCase, uuid.UUID(str(case_id)), with_for_update=lock)
    if case is None or case.operation != OPERATION:
        raise ValueError("Review case not found")
    return case


def _item(case: ReconciliationCase) -> dict:
    return {
        "incoming": case.incoming,
        "credits": [{**credit, "name": normalize_person_name(credit["name"])} for credit in case.context["credits"]],
        **(
            {"split_author_evidence": case.context["split_author_evidence"]}
            if case.context.get("split_author_evidence")
            else {}
        ),
        "authors": list(dict.fromkeys(normalize_person_name(name) for name in case.context["authors"])),
        "text": case.context.get("text"),
        "texts": list(case.context.get("texts") or []),
        "translators": list(dict.fromkeys(normalize_person_name(name) for name in case.context.get("translators", []))),
        "record_key": case.record_key,
        **(
            {"external_url": case.context.get("external_url"), "pasted_evidence": case.context["pasted_evidence"]}
            if case.context.get("pasted_evidence")
            else {}
        ),
        "schedule": case.context.get("schedule"),
        "season_entries": case.context.get("season_entries", []),
    }


def _review(
    session: Session,
    case: ReconciliationCase,
    target_id: uuid.UUID | str | None,
    create: bool,
    *,
    people_lookup: CreditPeople | None = None,
) -> dict:
    organization_id = uuid.UUID(case.context["organization_id"])
    organization = session.get(Organization, organization_id)
    theatre = organization.name if organization else "Unbekanntes Theater"
    item = _item(case)
    if case.context.get("venue_only"):
        if create or (target_id and str(target_id) != case.context["suggested_target_id"]):
            raise ValueError("Venue review must use its original production")
        production = session.get(
            Production, resolve_id(session, EntityType.PRODUCTION, case.context["suggested_target_id"])
        )
        if production is None or production.organization_id != organization_id:
            raise ValueError("Production for venue review not found")
        matches = [
            row for row in _venue_matches(session, production, item) if row["date"] in case.context["venue_dates"]
        ]
        return {
            "case_id": str(case.id),
            "status": case.status,
            "venue_only": True,
            "incoming_label": production_label(production, theatre),
            "target": {"id": str(production.id), "label": production_label(production, theatre)},
            "venue_matches": matches,
            "revision": stable_digest([str(case.id), case.status, entity_snapshot(production), matches]),
        }
    productions = session.exec(select(Production).where(Production.organization_id == organization_id)).all()
    candidates = sorted(
        (
            {
                "id": str(row.id),
                "label": production_label(row, theatre),
                "similarity": title_similarity(item["incoming"]["name"], row.name),
            }
            for row in productions
        ),
        key=lambda row: (-row["similarity"], row["label"]),
    )
    target = None
    if not create:
        default = candidates[0] if candidates else None
        if case.context.get("manual_proposal") and default and float(default["similarity"]) < TITLE_THRESHOLD:
            default = None
        wanted = target_id or case.context.get("suggested_target_id") or (str(default["id"]) if default else None)
        if wanted:
            target = session.get(Production, resolve_id(session, EntityType.PRODUCTION, wanted))
            if target is not None and target.organization_id != organization_id:
                raise ValueError("Only productions of the same theatre can be merged")
    comparison = _compare(session, target, item, organization_id, case.source_id, people_lookup=people_lookup)
    source = session.get(Source, case.source_id) if case.source_id else None
    target_sources = []
    if target:
        for link in session.exec(
            select(EntitySource).where(
                EntitySource.entity_type == EntityType.PRODUCTION, EntitySource.entity_id == target.id
            )
        ).all():
            linked_source = session.get(Source, link.source_id)
            target_sources.append({"source": linked_source.name if linked_source else "?", "url": link.external_url})
    revision = stable_digest(
        [
            str(case.id),
            case.status,
            entity_snapshot(target) if target else None,
            comparison,
            target_sources,
        ]
    )
    return {
        "case_id": str(case.id),
        "status": case.status,
        "reason": case.reason,
        "theatre": theatre,
        "organization_id": str(organization_id),
        "source": {"name": source.name if source else "?", "url": case.context.get("external_url")},
        "captured_at": case.captured_at.date().isoformat() if case.captured_at else None,
        **({"pasted_evidence": case.context["pasted_evidence"]} if case.context.get("pasted_evidence") else {}),
        "incoming_label": production_label(case.incoming, theatre),
        "candidates": candidates,
        "target": (
            {"id": str(target.id), "label": production_label(target, theatre), "sources": target_sources}
            if target
            else None
        ),
        **comparison,
        "revision": revision,
    }


def production_review(
    case_id: uuid.UUID | str,
    *,
    target_id: uuid.UUID | str | None = None,
    create: bool = False,
    omitted_credits: list[int] | None = None,
    edited_credits: dict[int, dict[str, object]] | None = None,
    added_credits: list[dict[str, object]] | None = None,
) -> dict:
    """Side-by-side comparison of an upload with a production of the same theatre.

    Without ``target_id`` the suggested (best fitting) production is used; ``create`` compares
    against nothing, i.e. previews a new production. Draft credits are validated
    and compared without writes; the revision still guards the original evidence.
    """
    with get_session() as session:
        case = _load_case(session, case_id)
        people_lookup = CreditPeople(session)
        review = _review(session, case, target_id, create, people_lookup=people_lookup)
        if omitted_credits or edited_credits or added_credits:
            item = _reviewed_item(case, review, omitted_credits or [], edited_credits or {}, added_credits or [])
            target = session.get(Production, uuid.UUID(review["target"]["id"])) if review["target"] else None
            comparison = _compare(
                session,
                target,
                item,
                uuid.UUID(review["organization_id"]),
                case.source_id,
                people_lookup=people_lookup,
            )
            indices = [
                row["credit_index"]
                for row in review["people"]
                if "credit_index" in row and row["credit_index"] not in (omitted_credits or [])
            ] + list(range(len(case.context["credits"]), len(case.context["credits"]) + len(added_credits or [])))
            for row, index in zip(comparison["people"], indices, strict=False):
                row["credit_index"] = index
            review.update(comparison)
        return review


def resolve_production_case(
    case_id: uuid.UUID | str,
    *,
    revision: str,
    actor_id: str | None,
    target_id: uuid.UUID | str | None = None,
    create: bool = False,
    choices: dict[str, str] | None = None,
    note: str = "",
    overrides: dict | None = None,
    omitted_credits: list[int] | None = None,
    edited_credits: dict[int, dict[str, object]] | None = None,
    added_credits: list[dict[str, object]] | None = None,
    venue_choices: dict[str, str] | None = None,
) -> uuid.UUID:
    """Merge the upload into ``target_id`` (or create it) including people, text and source.

    ``choices`` maps conflicting fields (and ``director``/``text``) to ``"existing"`` or ``"incoming"``;
    conflicts default to the existing value. Gaps are filled and lists are combined automatically.
    ``omitted_credits`` contains preview indices of incoming-only people to leave out.
    ``edited_credits`` corrects their name, role or character before matching.
    ``added_credits`` adds manually supplied name, role and character values.
    """
    with get_session() as session:
        production_id = resolve_production_case_in_session(
            session,
            case_id,
            revision=revision,
            actor_id=actor_id,
            target_id=target_id,
            create=create,
            choices=choices,
            note=note,
            overrides=overrides,
            omitted_credits=omitted_credits,
            edited_credits=edited_credits,
            added_credits=added_credits,
            venue_choices=venue_choices,
        )
        session.commit()
        return production_id


def _resolve_venue_case(
    session: Session,
    case: ReconciliationCase,
    review: dict,
    selections: dict[str, str],
    actor_id: str | None,
    note: str,
) -> uuid.UUID:
    available = {row["date"]: {candidate["id"] for candidate in row["candidates"]} for row in review["venue_matches"]}
    if any(
        date not in available or (venue != "remove" and venue not in available[date])
        for date, venue in selections.items()
    ):
        raise ValueError("Venue selection is not in the preview")
    writes = EntityWriter(session, actor_id)
    production_id = uuid.UUID(review["target"]["id"])
    existing = {
        row.date: row for row in session.exec(select(Performance).where(Performance.production_id == production_id))
    }
    for date, venue in selections.items():
        performance = existing.get(date)
        if venue == "remove":
            if performance:
                writes.record(performance, "delete")
                session.delete(performance)
        elif performance:
            writes.update(performance, {"venue_id": venue})
        else:
            writes.create(Performance, {"production_id": production_id, "date": date, "venue_id": venue})
    writes.finish()
    case.context = {
        **case.context,
        "decision": {
            "venue_choices": selections,
            "reviewed_matches": [_venue_match_digest(row) for row in review["venue_matches"]],
        },
    }
    case.target_id = production_id
    case.status, case.actor_id, case.decision_note = "approved", actor_id, note
    case.decided_at = dt.datetime.now(dt.UTC)
    session.add(case)
    session.flush()
    return production_id


def _sync_reviewed_venues(session: Session, case: ReconciliationCase, production: Production, item: dict) -> None:
    if case.source_id is None:
        raise ValueError("Upload case without source")
    organization_id = uuid.UUID(case.context["organization_id"])
    _, latest_at = _source_production(session, case.source_id, item["record_key"], organization_id)
    if latest_at and (
        case.captured_at is None or case.captured_at.replace(tzinfo=dt.UTC) < latest_at.replace(tzinfo=dt.UTC)
    ):
        return
    organization = session.get(Organization, organization_id)
    if organization is None:
        raise ValueError("Theatre not found")
    _sync_venue_review(session, production, item, organization, case.source_id, case.captured_at, case.actor_id)


def resolve_production_case_in_session(
    session: Session,
    case_id: uuid.UUID | str,
    *,
    revision: str,
    actor_id: str | None,
    target_id: uuid.UUID | str | None = None,
    create: bool = False,
    choices: dict[str, str] | None = None,
    note: str = "",
    overrides: dict | None = None,
    omitted_credits: list[int] | None = None,
    edited_credits: dict[int, dict[str, object]] | None = None,
    added_credits: list[dict[str, object]] | None = None,
    venue_choices: dict[str, str] | None = None,
) -> uuid.UUID:
    """Apply a reviewed theatre upload, leaving commit and rollback to the caller."""
    choices = choices or {}
    if set(choices.values()) - {"existing", "incoming"}:
        raise ValueError("Choices must be 'existing' or 'incoming'")
    case = _load_case(session, case_id, lock=True)
    if case.status != "pending":
        raise ValueError("Case is already decided")
    review = _review(session, case, target_id, create)
    if review["revision"] != revision:
        raise ValueError("Data changed since preview. Refresh and review again.")
    if case.context.get("venue_only"):
        return _resolve_venue_case(session, case, review, venue_choices or {}, actor_id, note)
    item = _reviewed_item(case, review, omitted_credits or [], edited_credits or {}, added_credits or [])
    overrides = dict(overrides or {})
    if overrides.keys() - FIELD_LABELS.keys():
        raise ValueError("Edited fields are not in the preview")
    if "premiere" in overrides:
        overrides["premiere_precision"] = (
            parse_date(overrides["premiere"])[1] if overrides["premiere"] is not None else None
        )
    target = session.get(Production, uuid.UUID(review["target"]["id"])) if review["target"] else None
    before = entity_snapshot(target) if target else None
    if case.source_id is None:
        raise ValueError("Upload case without source")
    conflicts = _compare(session, target, item, uuid.UUID(review["organization_id"]), case.source_id)["conflicts"]
    production, _ = apply_production(
        session,
        target,
        item,
        organization_id=uuid.UUID(review["organization_id"]),
        source_id=case.source_id,
        captured_at=case.captured_at,
        choices={field: choices[field] for field in conflicts if field in choices},
        actor_id=actor_id,
    )
    if overrides:
        writes = EntityWriter(session, actor_id)
        writes.update(production, overrides)
        writes.finish()
    case.context = {
        **case.context,
        "decision": {
            "before": before,
            "after": entity_snapshot(production),
            "choices": choices,
            "omitted_credits": sorted(set(omitted_credits or [])),
            "edited_credits": edited_credits or {},
            "added_credits": added_credits or [],
        },
    }
    case.target_id = production.id
    case.status, case.actor_id, case.decision_note = "approved", actor_id, note
    case.decided_at = dt.datetime.now(dt.UTC)
    session.add(case)
    session.flush()
    _sync_reviewed_venues(session, case, production, item)
    return production.id


def _reviewed_item(
    case: ReconciliationCase,
    review: dict,
    omitted: list[int],
    edits: dict[int, dict[str, object]],
    added: list[dict[str, object]],
) -> dict:
    eligible = {row["credit_index"] for row in review["people"] if row["status"] in {"new_person", "new_known"}}
    if any(type(index) is not int for index in omitted) or set(omitted) - eligible:
        raise ValueError("Only incoming-only credits from the preview can be omitted")
    if any(type(index) is not int for index in edits) or edits.keys() - eligible or edits.keys() & set(omitted):
        raise ValueError("Only retained incoming-only credits from the preview can be edited")
    item = _item(case)
    if not omitted and not edits and not added:
        return item
    credits = item["credits"]
    replacements = {index: _edited_credit(credits[index], changes) for index, changes in edits.items()}
    additions = [
        _edited_credit(
            {
                "name": values.get("name"),
                "role": None,
                "character": None,
                "types": [],
                "urls": [],
                **dict.fromkeys(PERSON_FILL_FIELDS),
            },
            values,
        )
        for values in added
    ]
    item["credits"] = [
        *[replacements.get(index, credit) for index, credit in enumerate(credits) if index not in omitted],
        *additions,
    ]
    excluded = {
        (normalize(credit["name"]), canonical_role(credit["role"]))
        for index, credit in enumerate(credits)
        if index in omitted or index in edits
    } - {(normalize(credit["name"]), canonical_role(credit["role"])) for credit in item["credits"]}
    for field, role in (("authors", "author"), ("translators", "translator")):
        item[field] = list(
            dict.fromkeys(credit["name"] for credit in item["credits"] if canonical_role(credit["role"]) == role)
        )
    if item.get("text"):
        text_edits = {
            index: credit
            for index, credit in replacements.items()
            if (normalize(credit["name"]), canonical_role(credit["role"]))
            != (normalize(credits[index]["name"]), canonical_role(credits[index]["role"]))
        }
        renamed = {
            (normalize(credits[index]["name"]), canonical_role(credits[index]["role"])): credit
            for index, credit in text_edits.items()
            if (normalize(credits[index]["name"]), canonical_role(credits[index]["role"])) in excluded
        }
        item["text"] = _omit_text_people(item["text"], excluded, renamed)
        for field, role in (("authors", "author"), ("translators", "translator"), ("adapters", "adapter")):
            added_names = [
                credit["name"]
                for credit in [*text_edits.values(), *additions]
                if canonical_role(credit["role"]) == role
            ]
            if added_names:
                item["text"][field] = list(dict.fromkeys([*item["text"].get(field, []), *added_names]))
    return item


def _edited_credit(credit: dict, changes: dict[str, object]) -> dict:
    if changes.keys() - {"name", "role", "character"}:
        raise ValueError("Only person name, role and character can be edited")
    updated = {**credit, **changes}
    name, raw_role = updated["name"], updated["role"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Person name must not be empty")
    if not isinstance(raw_role, str) or not raw_role.strip():
        raise ValueError("Role must not be empty")
    name = normalize_person_name(name)
    role_name = credit_role(raw_role)
    updated["name"], updated["role"] = name, role_name
    role = canonical_role(role_name)
    if role not in ROLE_LABELS and role_name != credit["role"]:
        raise ValueError("Unknown credit role")
    if not names_match(credit["name"], name):
        updated["urls"] = []
        updated.update(dict.fromkeys(PERSON_FILL_FIELDS))
    if role_name != credit["role"]:
        updated["types"] = [role]
    character = updated["character"]
    if character is not None and not isinstance(character, str):
        raise ValueError("Character name must be text")
    updated["character"] = normalize_character_name(character) if role in PERFORMER_ROLES else None
    return updated


def _omit_text_people(
    data: dict, excluded: set[tuple[str, str | None]], renamed: dict[tuple[str, str | None], dict]
) -> dict:
    result = dict(data)
    for field, role in (("authors", "author"), ("translators", "translator"), ("adapters", "adapter")):
        if field in result:
            names = []
            for name in result[field]:
                key = (normalize(normalize_person_name(name)), role)
                replacement = renamed.get(key)
                if replacement and canonical_role(replacement["role"]) == role:
                    names.append(replacement["name"])
                elif key not in excluded:
                    names.append(name)
            result[field] = list(dict.fromkeys(names))
    if isinstance(result.get("based_on"), dict):
        result["based_on"] = _omit_text_people(result["based_on"], excluded, renamed)
    return result


def reject_production_case(case_id: uuid.UUID | str, *, actor_id: str, note: str = "") -> None:
    """Discard an upload record without changing any production."""
    decide_case(case_id, status="rejected", actor_id=actor_id, note=note.strip() or "Import verworfen")
