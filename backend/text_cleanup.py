"""Batch review of text lineage and explicitly approved credit corrections."""

import datetime as dt
import uuid

from sqlalchemy import or_
from sqlmodel import Session, col, select

from backend.config import canonical_role
from backend.models import (
    EntitySource,
    EntityType,
    LineageRelation,
    Person,
    Production,
    ProductionText,
    ReconciliationCase,
    Source,
    SourceRecord,
    Text,
    TextContribution,
    TextLineage,
    TextTitle,
)
from backend.people import person_name_key
from backend.reconciliation import stable_digest
from backend.text_identity import text_title_keys
from backend.texts import _family_components, add_lineage, family_roots_many
from backend.writes import EntityWriter

KEEP = "Behalten"
REMOVE = "Entfernen"
TRANSLATOR = "Übersetzung"
ADAPTER = "Bearbeitung"
REVIEW = "Prüfen"
NO_RELATION = "Kein Bezug"
RELATIONS = {
    TRANSLATOR: LineageRelation.TRANSLATION,
    ADAPTER: LineageRelation.ADAPTATION,
    "Vorlage / nach": LineageRelation.BASED_ON,
}
ROLE_ACTIONS = {TRANSLATOR: "translator", ADAPTER: "adapter"}


def search_cleanup_texts(session: Session, query: str, limit: int = 100) -> tuple[list[Text], bool]:
    """Search titles and attested aliases, with an explicit result limit."""
    if not query.strip():
        return [], False
    pattern = query.strip()
    aliases = select(TextTitle.text_id).where(col(TextTitle.title).icontains(pattern, autoescape=True))
    rows = list(
        session.exec(
            select(Text)
            .where(or_(col(Text.title).icontains(pattern, autoescape=True), col(Text.id).in_(aliases)))
            .order_by(col(Text.title), col(Text.id))
            .limit(limit + 1)
        )
    )
    return rows[:limit], len(rows) > limit


def cleanup_snapshot(session: Session, root_id: uuid.UUID, text_ids: list[uuid.UUID]) -> dict:  # ruff: ignore[complex-structure]
    """Collect review evidence and suggested changes without mutating records."""
    root = session.get(Text, root_id)
    if root is None:
        raise ValueError("Ausgangswerk nicht gefunden.")
    if len(set(text_ids)) != len(text_ids) or root_id in text_ids:
        raise ValueError("Ungültige Textauswahl.")
    ids = {root_id, *text_ids}
    roots_by_text = family_roots_many(session, ids)
    if {item.id for item in roots_by_text[root_id]} != {root_id}:
        raise ValueError("Bitte einen eindeutigen Ursprung der Werkfamilie wählen.")
    texts = {item.id: item for item in session.exec(select(Text).where(col(Text.id).in_(ids)))}
    if set(texts) != ids:
        raise ValueError("Ein Text wurde zwischenzeitlich gelöscht.")
    contributions: dict[uuid.UUID, list[tuple[TextContribution, str]]] = {item: [] for item in ids}
    for credit, name in session.exec(
        select(TextContribution, Person.name)
        .join(Person, col(Person.id) == col(TextContribution.person_id))
        .where(col(TextContribution.text_id).in_(ids))
        .order_by(Person.name, col(TextContribution.id))
    ):
        contributions[credit.text_id].append((credit, name))
    root_authors = {credit.person_id for credit, _ in contributions[root_id] if canonical_role(credit.role) == "author"}
    title_keys = text_title_keys(session, list(texts.values()))
    records: dict[uuid.UUID, list[dict]] = {item: [] for item in ids}
    for record, source in session.exec(
        select(SourceRecord, Source.name)
        .join(Source, col(Source.id) == col(SourceRecord.source_id))
        .where(SourceRecord.entity_type == EntityType.TEXT, col(SourceRecord.entity_id).in_(ids))
        .order_by(col(SourceRecord.id))
    ):
        records[record.entity_id].append(
            {"id": str(record.id), "source": source, "url": record.external_url, "payload": record.payload}
        )
    for link, source in session.exec(
        select(EntitySource, Source.name)
        .join(Source, col(Source.id) == col(EntitySource.source_id))
        .where(EntitySource.entity_type == EntityType.TEXT, col(EntitySource.entity_id).in_(ids))
        .order_by(col(EntitySource.id))
    ):
        if not any(
            record["source"] == source and record["url"] == link.external_url for record in records[link.entity_id]
        ):
            records[link.entity_id].append(
                {"id": str(link.id), "source": source, "url": link.external_url, "payload": {}}
            )
    productions: dict[uuid.UUID, list[str]] = {item: [] for item in ids}
    for text_id, name in session.exec(
        select(ProductionText.text_id, Production.name)
        .join(Production, col(Production.id) == col(ProductionText.production_id))
        .where(col(ProductionText.text_id).in_(ids))
        .order_by(Production.name)
    ):
        productions[text_id].append(name)
    families, _ = _family_components(session, ids)
    root_family = families[root_id]
    direct_edges: dict[uuid.UUID, list[TextLineage]] = {item: [] for item in text_ids}
    for edge in session.exec(
        select(TextLineage).where(TextLineage.source_text_id == root_id, col(TextLineage.derived_text_id).in_(text_ids))
    ):
        direct_edges[edge.derived_text_id].append(edge)
    rejected = {
        case.duplicate_id: case
        for case in session.exec(
            select(ReconciliationCase).where(
                ReconciliationCase.entity_type == EntityType.TEXT,
                ReconciliationCase.operation == "cleanup_no_relation",
                ReconciliationCase.target_id == root_id,
                col(ReconciliationCase.duplicate_id).in_(text_ids),
                ReconciliationCase.status == "rejected",
            )
        )
    }
    rows = []
    for text_id in text_ids:
        text = texts[text_id]
        credits = contributions[text_id]
        existing_roles = {canonical_role(credit.role) for credit, _ in credits}
        evidence: dict[str, set[str]] = {"authors": set(), "translators": set(), "adapters": set()}
        for record in records[text_id]:
            for key, names in evidence.items():
                values = record["payload"].get(key)
                if isinstance(values, list):
                    names.update(person_name_key(value) for value in values if isinstance(value, str))
        role_hint = (
            ADAPTER
            if "adapter" in existing_roles or evidence["adapters"]
            else (TRANSLATOR if "translator" in existing_roles or evidence["translators"] else REVIEW)
        )
        direct = direct_edges[text_id]
        if len(direct) == 1:
            role_hint = next(label for label, relation in RELATIONS.items() if relation == direct[0].relation)
        family = families[text_id]
        roots = {item.id for item in roots_by_text[text_id]}
        authors = {credit.person_id for credit, _ in credits if canonical_role(credit.role) == "author"}
        suggested_match = bool(
            root_authors
            and root_authors == authors
            and title_keys[root_id] & title_keys[text_id]
            and (not root.genre or not text.genre or root.genre == text.genre)
            and (text_id in root_family or roots == {text_id})
        )
        author_actions = []
        for credit, name in credits:
            if canonical_role(credit.role) != "author":
                continue
            action = KEEP
            key = person_name_key(name)
            if credit.person_id in root_authors and role_hint in (TRANSLATOR, ADAPTER):
                action = REMOVE
            elif (
                key not in evidence["authors"]
                and len({item.person_id for item, item_name in credits if person_name_key(item_name) == key}) == 1
            ):
                matches = [
                    label
                    for field, label in (("translators", TRANSLATOR), ("adapters", ADAPTER))
                    if key in evidence[field]
                ]
                if len(matches) == 1:
                    action = matches[0]
            author_actions.append({"id": str(credit.id), "name": name, "action": action})
        rows.append(
            {
                "id": str(text_id),
                "title": text.title,
                "languages": text.languages,
                "genre": text.genre,
                "credits": [
                    {"id": str(credit.id), "person_id": str(credit.person_id), "name": name, "role": credit.role}
                    for credit, name in credits
                ],
                "authors": author_actions,
                "suggestion": role_hint,
                "suggested_match": suggested_match,
                "sources": records[text_id],
                "productions": productions[text_id],
                "family": sorted(map(str, family)),
                "roots": sorted(map(str, roots)),
                "already_family": text_id in root_family,
                "rejection": rejected[text_id].model_dump(mode="json") if text_id in rejected else None,
                "direct": [{"id": str(edge.id), "relation": edge.relation.value} for edge in direct],
            }
        )
    return {
        "root": root.model_dump(mode="json"),
        "root_credits": [credit.model_dump(mode="json") for credit, _ in contributions[root_id]],
        "root_family": sorted(map(str, root_family)),
        "rows": rows,
    }


def apply_cleanup(  # ruff: ignore[complex-structure]
    session: Session, root_id: uuid.UUID, decisions: list[dict], expected_snapshot: str, actor_id: str | None
) -> None:
    """Apply one reviewed batch atomically; the caller commits or rolls back."""
    if not decisions:
        raise ValueError("Keine Fassungen ausgewählt.")
    ids = [uuid.UUID(item["id"]) for item in decisions]
    session.exec(select(Text).where(col(Text.id).in_({root_id, *ids})).order_by(col(Text.id)).with_for_update()).all()
    snapshot = cleanup_snapshot(session, root_id, ids)
    if stable_digest(snapshot) != expected_snapshot:
        raise ValueError("Daten haben sich seit der Vorschau geändert. Bitte erneut prüfen.")
    writer = EntityWriter(session, actor_id)
    for decision, row in zip(decisions, snapshot["rows"], strict=True):
        relation = RELATIONS.get(decision["relation"])
        if relation is None and decision["relation"] != NO_RELATION:
            raise ValueError("Für jede Auswahl eine Beziehung wählen.")
        actions = decision["authors"]
        if set(actions) != {author["id"] for author in row["authors"]}:
            raise ValueError("Autoren-Auswahl ist unvollständig.")
        if decision["relation"] == NO_RELATION:
            if row["already_family"] or row["direct"]:
                raise ValueError(f"{row['title']}: Bestehende Beziehung zuerst einzeln prüfen.")
            if any(value != KEEP for value in actions.values()):
                raise ValueError("Ohne Bezug bleiben Autoren unverändert.")
            key = stable_digest(["cleanup_no_relation", str(root_id), row["id"]])
            case = session.exec(select(ReconciliationCase).where(ReconciliationCase.key == key)).first()
            values = {
                "status": "rejected",
                "actor_id": actor_id,
                "decided_at": dt.datetime.now(dt.UTC),
                "decision_note": "Kein Bezug zum gewählten Werk.",
            }
            if case is None:
                writer.create(
                    ReconciliationCase,
                    {
                        "key": key,
                        "entity_type": EntityType.TEXT,
                        "operation": "cleanup_no_relation",
                        "target_id": root_id,
                        "duplicate_id": uuid.UUID(row["id"]),
                        "reason": "Kein Bezug",
                        **values,
                    },
                )
            else:
                writer.update(case, values)
            continue
        if relation is None:
            raise ValueError("Ungültige Beziehung.")
        if row["direct"] and any(edge["relation"] != relation.value for edge in row["direct"]):
            raise ValueError(f"{row['title']}: Bestehende Beziehung zuerst einzeln prüfen.")
        if row["already_family"] and relation == LineageRelation.BASED_ON:
            raise ValueError(f"{row['title']}: Bereits Teil derselben Werkfamilie.")
        if relation != LineageRelation.BASED_ON and not row["already_family"] and row["roots"] != [row["id"]]:
            raise ValueError(f"{row['title']}: Andere Werkfamilie; Verbindung einzeln prüfen.")
        if relation == LineageRelation.BASED_ON and any(value != KEEP for value in actions.values()):
            raise ValueError("Bei Vorlage / nach bleiben Autoren unverändert.")
        for credit_id, action in actions.items():
            if action not in (KEEP, REMOVE, TRANSLATOR, ADAPTER):
                raise ValueError("Ungültige Credit-Aktion.")
            if action == KEEP:
                continue
            credit = session.get(TextContribution, uuid.UUID(credit_id))
            if credit is None or credit.text_id != uuid.UUID(row["id"]) or canonical_role(credit.role) != "author":
                raise ValueError("Credit wurde zwischenzeitlich geändert.")
            if action == REMOVE:
                writer.record(credit, "delete")
                session.delete(credit)
            else:
                target_role = ROLE_ACTIONS[action]
                existing = any(
                    item.id != credit.id and canonical_role(item.role) == target_role
                    for item in session.exec(
                        select(TextContribution).where(
                            TextContribution.text_id == credit.text_id,
                            TextContribution.person_id == credit.person_id,
                        )
                    )
                )
                if existing:
                    writer.record(credit, "delete")
                    session.delete(credit)
                else:
                    writer.update(credit, {"role": target_role})
        if not row["direct"] and (relation == LineageRelation.BASED_ON or not row["already_family"]):
            edge = add_lineage(session, root_id, uuid.UUID(row["id"]), relation)
            writer.record(edge, "insert")
        if row["rejection"]:
            case = session.get(ReconciliationCase, uuid.UUID(row["rejection"]["id"]))
            if case is None:
                raise ValueError("Prüfentscheidung wurde zwischenzeitlich gelöscht.")
            writer.update(
                case,
                {
                    "status": "approved",
                    "actor_id": actor_id,
                    "decided_at": dt.datetime.now(dt.UTC),
                    "decision_note": "Kein-Bezug-Entscheidung durch Zuordnung ersetzt.",
                },
            )
    writer.finish()
