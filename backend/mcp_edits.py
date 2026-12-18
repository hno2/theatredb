"""Reversible, additive catalogue edits for the local MCP server."""

import datetime as dt
from collections.abc import Sequence
from uuid import UUID, uuid4

from sqlmodel import Session, SQLModel, select

from backend.models import (
    EntitySource,
    EntityType,
    Outing,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    ReconciliationCase,
    TextContribution,
    TextLineage,
    TextTitle,
)
from backend.reconciliation import _current_merge_undo_state, stable_digest
from backend.writes import EntityWriter, entity_snapshot

OPERATION = "mcp_edit"
_ROWS = {
    model.__tablename__: model
    for model in (
        EntitySource,
        Person,
        Production,
        ProductionMembership,
        ProductionText,
        TextContribution,
        TextLineage,
        TextTitle,
    )
}


def save_edit(
    writes: EntityWriter,
    kind: EntityType,
    target: UUID,
    reason: str,
    changes: Sequence[tuple[SQLModel, dict | None]],
    *,
    production_case: ReconciliationCase | None = None,
) -> dict:
    """Commit the edit and its user-facing changelog together."""
    writes.finish()
    for row, _ in changes:
        writes.session.refresh(row)
    rows = [
        {"table": row.__tablename__, "before": before, "after": after}
        for row, before in changes
        if (after := entity_snapshot(row)) != before
    ]
    if not rows:
        return {"changed": False, "target_id": str(target)}
    now = dt.datetime.now(dt.UTC)
    case = ReconciliationCase(
        key=f"{OPERATION}:{uuid4()}",
        entity_type=kind,
        operation=OPERATION,
        target_id=target,
        status="approved",
        reason=reason,
        actor_id=writes.actor_id,
        decided_at=now,
        context={"rows": rows},
    )
    if production_case is not None:
        production_case.status = "approved"
        production_case.target_id = target
        production_case.decided_at = now
        case.context = {
            **case.context,
            "proposal_id": str(production_case.id),
            "production_revision": stable_digest(
                _current_merge_undo_state(writes.session, EntityType.PRODUCTION, [str(target)])
            ),
        }
        writes.session.add(production_case)
    writes.session.add(case)
    writes.session.commit()
    return {"changed": True, **edit_summary(case)}


def edit_summary(case: ReconciliationCase) -> dict:
    """Expose the audit record, never input evidence or private undo state."""
    return {
        "id": str(case.id),
        "target_id": str(case.target_id),
        "kind": case.entity_type.value,
        "status": case.status,
        "actor": case.actor_id,
        "created_at": case.created_at.isoformat(),
        "reason": case.reason,
        "changes": case.context["rows"],
        "undo_id": str(case.id) if case.status == "approved" else None,
        **({key: case.context[key] for key in ("undone_by", "undone_at")} if case.status == "undone" else {}),
    }


def undo_edit(session: Session, case: ReconciliationCase, *, actor_id: str) -> dict:
    """Reverse only the recorded rows, rejecting intervening edits and dependencies."""
    if case.status != "approved":
        raise ValueError("This edit is not applied")
    writes = EntityWriter(session, actor_id)
    rows = []
    for change in case.context["rows"]:
        model = _ROWS[change["table"]]
        row = session.get(model, UUID(change["after"]["id"]), with_for_update=True)
        if row is None or entity_snapshot(row) != change["after"]:
            raise ValueError("Catalog data changed after this edit; undo would overwrite it")
        rows.append((row, change["before"]))
    if "production_revision" in case.context:
        current = _current_merge_undo_state(session, EntityType.PRODUCTION, [str(case.target_id)])
        if (
            stable_digest(current) != case.context["production_revision"]
            or session.exec(select(Outing.id).where(Outing.production_id == case.target_id).limit(1)).first()
        ):
            raise ValueError("Production has changed or gained dependencies; undo would remove them")
        proposal = session.get(ReconciliationCase, UUID(case.context["proposal_id"]), with_for_update=True)
        if proposal is None or proposal.status != "approved" or proposal.target_id != case.target_id:
            raise ValueError("Production proposal has changed since publication")
        proposal.status, proposal.target_id, proposal.decided_at = "pending", None, None
        session.add(proposal)
    for row, before in reversed(rows):
        if before is None:
            writes.record(row, "delete")
            session.delete(row)
            session.flush()
        else:
            writes.update(row, {key: value for key, value in before.items() if key != "id"})
    case.status = "undone"
    case.context = {**case.context, "undone_by": actor_id, "undone_at": dt.datetime.now(dt.UTC).isoformat()}
    session.add(case)
    writes.finish()
    session.commit()
    return edit_summary(case)
