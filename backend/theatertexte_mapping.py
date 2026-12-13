"""Source-scoped theatre aliases and grouped review for Theatertexte performances."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import or_
from sqlmodel import Session, col, select

from backend.models import EntityType, Organization, ReconciliationCase, Source, SourceRecord
from backend.reconciliation import (
    _preview,
    add_reviewed_organization_name,
    approve_case_in_session,
    normalize,
    propose_record,
    save_source_record,
    stable_digest,
)
from backend.writes import EntityWriter, entity_snapshot, resolve_id


def organization_key(name: str, city: str | None = None) -> str:
    """Keep approved aliases scoped to the source spelling and city, including unknown city."""
    return "organization:" + stable_digest([normalize(name), normalize(city or "")])


def organization_mappings(session: Session, source_id: uuid.UUID) -> dict[str, Organization]:
    """Load remembered mappings, following approved entity merges."""
    records = session.exec(
        select(SourceRecord).where(
            SourceRecord.source_id == source_id,
            SourceRecord.entity_type == EntityType.ORGANIZATION,
            col(SourceRecord.record_key).startswith("organization:"),
        )
    ).all()
    result = {}
    for record in records:
        target = session.get(Organization, resolve_id(session, EntityType.ORGANIZATION, record.entity_id))
        if target is None:
            raise ValueError("Gespeicherte Theatertexte-Zuordnung verweist auf ein fehlendes Theater.")
        result[record.record_key] = target
    return result


def organization_case(session: Session, source_id: uuid.UUID, incoming: dict, evidence_url: str) -> ReconciliationCase:
    """Reuse one review case across all performances of the same source alias."""
    key = organization_key(incoming["name"], incoming.get("address_locality"))
    existing = session.exec(
        select(ReconciliationCase).where(
            ReconciliationCase.source_id == source_id,
            ReconciliationCase.entity_type == EntityType.ORGANIZATION,
            ReconciliationCase.operation == "import",
            ReconciliationCase.record_key == key,
        )
    ).first()
    if existing is not None:
        return existing
    return propose_record(
        EntityType.ORGANIZATION,
        incoming,
        source_id=source_id,
        record_key=key,
        external_id=key,
        context={"evidence_url": evidence_url},
        session=session,
    )


def organization_groups(session: Session) -> list[dict]:
    """Group pending legacy and current cases; only unique exact name+city matches are defaults."""
    source = session.exec(select(Source).where(Source.name == "theatertexte.de")).first()
    if source is None:
        return []
    cases = session.exec(
        select(ReconciliationCase).where(
            ReconciliationCase.source_id == source.id,
            ReconciliationCase.entity_type == EntityType.ORGANIZATION,
            ReconciliationCase.operation == "import",
            ReconciliationCase.status == "pending",
            or_(
                col(ReconciliationCase.record_key).like("performance:%:organization"),
                col(ReconciliationCase.record_key).startswith("organization:"),
            ),
        )
    ).all()
    if not cases:
        return []
    by_key: dict[str, list[ReconciliationCase]] = {}
    for case in cases:
        key = organization_key(case.incoming["name"], case.incoming.get("address_locality"))
        by_key.setdefault(key, []).append(case)
    key_by_case = {str(case.id): key for key, members in by_key.items() for case in members}
    performance_counts = dict.fromkeys(by_key, 0)
    for context in session.exec(
        select(ReconciliationCase.context).where(
            ReconciliationCase.source_id == source.id,
            ReconciliationCase.entity_type == EntityType.PRODUCTION,
            ReconciliationCase.status == "pending",
        )
    ):
        for key in {
            key_by_case[dependency["case_id"]]
            for dependency in context.get("dependencies", [])
            if dependency.get("field") == "organization_id" and dependency.get("case_id") in key_by_case
        }:
            performance_counts[key] += 1
    exact: dict[tuple[str, str], list[Organization]] = {}
    for organization in session.exec(select(Organization)):
        if organization.address_locality:
            exact.setdefault((normalize(organization.name), normalize(organization.address_locality)), []).append(
                organization
            )
    mappings = organization_mappings(session, source.id)
    groups = []
    for key, members in by_key.items():
        members.sort(key=lambda case: str(case.id))
        incoming = members[0].incoming
        city = incoming.get("address_locality") or ""
        matches = exact.get((normalize(incoming["name"]), normalize(city)), [])
        target = mappings.get(key) or (matches[0] if len(matches) == 1 else None)
        groups.append(
            {
                "key": key,
                "source_id": str(source.id),
                "incoming": incoming,
                "case_ids": [str(case.id) for case in members],
                "performance_count": performance_counts[key],
                "revision": stable_digest(
                    [[entity_snapshot(case) for case in members], entity_snapshot(target) if target else None]
                ),
                "evidence_urls": list(
                    dict.fromkeys(case.context["evidence_url"] for case in members if case.context.get("evidence_url"))
                )[:3],
                "suggestion": entity_snapshot(target) if target else None,
                "reason": "Gespeicherte Zuordnung" if key in mappings else "Name und Ort eindeutig gleich",
            }
        )
    return sorted(
        groups,
        key=lambda group: (
            -group["performance_count"],
            -len(group["case_ids"]),
            normalize(group["incoming"]["name"]),
            group["key"],
        ),
    )


def _apply_group_name(session: Session, choice: dict, group: dict, target: Organization, actor_id: str) -> None:
    details = choice.get("organization_name")
    if details is None:
        return
    if not isinstance(details, dict):
        raise TypeError("Ungültige Angaben zum weiteren Namen.")
    writes = EntityWriter(session, actor_id)
    add_reviewed_organization_name(writes, target, group["incoming"]["name"], details)
    writes.finish()


def apply_mappings(session: Session, choices: Sequence[dict], *, actor_id: str) -> int:
    """Approve reviewed mappings and any explicitly requested name in the caller's transaction."""
    if not actor_id.strip() or not choices:
        raise ValueError("Bearbeiter und mindestens eine Zuordnung sind erforderlich.")
    if len({choice["key"] for choice in choices}) != len(choices):
        raise ValueError("Eine Theatergruppe darf nur einmal ausgewählt werden.")
    groups = {group["key"]: group for group in organization_groups(session)}
    count = 0
    for choice in choices:
        group = groups.get(choice["key"])
        if group is None or group["revision"] != choice["revision"]:
            raise ValueError("Prüffälle wurden geändert. Bitte Vorschläge aktualisieren.")
        target = session.get(
            Organization, uuid.UUID(choice["target"]["id"]), with_for_update=True, populate_existing=True
        )
        if target is None or entity_snapshot(target) != choice["target"]:
            raise ValueError("Theater wurde geändert. Bitte Vorschläge aktualisieren.")
        members = session.exec(
            select(ReconciliationCase)
            .where(col(ReconciliationCase.id).in_([uuid.UUID(case_id) for case_id in group["case_ids"]]))
            .order_by(col(ReconciliationCase.id))
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        if stable_digest([[entity_snapshot(case) for case in members], group["suggestion"]]) != group["revision"]:
            raise ValueError("Prüffälle wurden geändert. Bitte Vorschläge aktualisieren.")
        for case in members:
            preview = _preview(session, case, target.id)
            approve_case_in_session(
                session,
                case.id,
                revision=preview["revision"],
                target_id=target.id,
                fields=[],
                actor_id=actor_id,
                note="Theatertexte: gemeinsam nach Quellname und Ort zugeordnet.",
            )
            count += 1
        stored = session.exec(
            select(SourceRecord).where(
                SourceRecord.source_id == uuid.UUID(group["source_id"]),
                SourceRecord.entity_type == EntityType.ORGANIZATION,
                SourceRecord.record_key == group["key"],
            )
        ).first()
        if stored is not None and resolve_id(session, EntityType.ORGANIZATION, stored.entity_id) != target.id:
            raise ValueError("Gespeicherte Zuordnung gehört zu einem anderen Theater; zuerst Duplikate prüfen.")
        if stored is None:
            save_source_record(
                session,
                kind=EntityType.ORGANIZATION,
                source_id=uuid.UUID(group["source_id"]),
                record_key=group["key"],
                entity_id=target.id,
                incoming=group["incoming"],
                context={"actor_id": actor_id, "case_ids": group["case_ids"], "evidence_urls": group["evidence_urls"]},
                captured_at=None,
            )
        _apply_group_name(session, choice, group, target, actor_id)
    return count
