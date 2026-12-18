"""Durable background extraction for Easy Edit."""

import logging
import uuid

from sqlmodel import col, select

from backend import easy_edit
from backend.crawling import queue
from backend.models import EntityType, ReconciliationCase
from backend.user_management import get_session

OPERATION = "easy_edit_extraction"
logger = logging.getLogger(__name__)


def start(text: str, *, actor_id: str) -> uuid.UUID:
    """Save input and enqueue extraction atomically."""
    easy_edit.validate_text(text)
    with get_session() as session:
        case = ReconciliationCase(
            key=f"{OPERATION}:{uuid.uuid4()}",
            entity_type=EntityType.PRODUCTION,
            operation=OPERATION,
            status="queued",
            incoming={},
            context={"pasted_evidence": text},
            reason="Easy Edit: KI-Auswertung",
            actor_id=actor_id,
        )
        session.add(case)
        session.flush()
        job_id = queue.enqueue_easy_edit(session, str(case.id))
        case.context = {**case.context, "job_id": job_id}
        session.add(case)
        session.commit()
        return case.id


def jobs(*, actor_id: str) -> list[dict]:
    """Return this editor's extractions, including completed results."""
    with get_session() as session:
        cases = session.exec(
            select(ReconciliationCase)
            .where(ReconciliationCase.operation == OPERATION, ReconciliationCase.actor_id == actor_id)
            .order_by(col(ReconciliationCase.created_at).desc(), col(ReconciliationCase.id).desc())
        ).all()
        return [case.model_dump(mode="json") for case in cases]


def retry(case_id: uuid.UUID, *, actor_id: str) -> None:
    """Retry a failed extraction without losing its original input."""
    with get_session() as session:
        case = session.get(ReconciliationCase, case_id, with_for_update=True)
        if case is None or case.operation != OPERATION or case.actor_id != actor_id or case.status != "failed":
            raise ValueError("Auswertung fehlt oder kann nicht erneut gestartet werden.")
        job_id = queue.enqueue_easy_edit(session, str(case.id))
        case.status = "queued"
        case.context = {key: value for key, value in case.context.items() if key != "error"} | {"job_id": job_id}
        session.add(case)
        session.commit()


def save_proposals(case_id: uuid.UUID, proposals: list[dict], *, actor_id: str) -> list[uuid.UUID]:
    """Create review cases once, after the editor has checked the extracted JSON."""
    with get_session() as session:
        case = session.get(ReconciliationCase, case_id, with_for_update=True)
        if case is None or case.operation != OPERATION or case.actor_id != actor_id or case.status != "extracted":
            raise ValueError("Auswertung fehlt oder wurde bereits eingereicht.")
        ids = easy_edit.queue(session, case.context["pasted_evidence"], proposals, actor_id=actor_id)
        case.status = "approved"
        case.context = {**case.context, "case_ids": [str(identifier) for identifier in ids]}
        session.add(case)
        session.commit()
        return ids


def execute_extraction(case_id: str) -> None:
    """Extract outside the transaction; persist success or failure for the editor."""
    identity = uuid.UUID(case_id)
    with get_session() as session:
        case = session.get(ReconciliationCase, identity)
        if case is None or case.operation != OPERATION:
            raise ValueError("Easy Edit-Auswertung nicht gefunden.")
        if case.status != "queued":
            return
        text = case.context["pasted_evidence"]
    try:  # ruff: ignore[too-many-statements-in-try-clause]
        proposals = easy_edit.extract(text)
        with get_session() as session:
            case = session.get(ReconciliationCase, identity, with_for_update=True)
            if case is None or case.operation != OPERATION:
                raise ValueError("Easy Edit-Auswertung nicht gefunden.")
            if case.status != "queued":
                return
            case.context = {**case.context, "proposals": proposals}
            case.status = "extracted"
            session.add(case)
            session.commit()
    except Exception as exc:
        logger.exception("Easy Edit extraction failed for case %s", case_id)
        with get_session() as session:
            case = session.get(ReconciliationCase, identity, with_for_update=True)
            if case is not None and case.operation == OPERATION and case.status == "queued":
                case.context = {**case.context, "error": str(exc)}
                case.status = "failed"
                session.add(case)
                session.commit()
        raise
