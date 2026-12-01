"""Durable background execution of keep-both review decisions."""

import datetime as dt
import logging
import uuid

from backend.crawling import queue
from backend.models import ReconciliationCase
from backend.reconciliation import approve_case_in_session
from backend.user_management import get_session

logger = logging.getLogger(__name__)


def enqueue_keep_both(case_id: str, revision: str, actor_id: str) -> None:
    """Reserve a pending case and enqueue its decision atomically."""
    with get_session() as session:
        case = session.get(ReconciliationCase, uuid.UUID(case_id), with_for_update=True)
        if case is None or case.status != "pending":
            raise ValueError("Prüffall ist nicht mehr offen.")
        if case.operation not in {"merge", "import", "credit", "link_text"}:
            raise ValueError("Beide behalten ist für diesen Prüffall nicht möglich.")
        if case.operation != "merge" and (case.target_id or case.context.get("pending_derived")):
            raise ValueError("Für diesen Prüffall ist keine separate Neuanlage möglich.")
        case.status = "processing"
        session.add(case)
        queue.enqueue_review(session, case_id, revision, actor_id)
        session.commit()


def execute_keep_both(case_id: str, revision: str, actor_id: str) -> None:
    """Apply the queued decision atomically; return failures to the review queue."""
    identity = uuid.UUID(case_id)
    try:  # ruff: ignore[too-many-statements-in-try-clause]
        with get_session() as session:
            case = session.get(ReconciliationCase, identity, with_for_update=True)
            if case is None or case.status != "processing":
                raise ValueError("Prüffall ist nicht mehr in Bearbeitung.")
            case.status = "pending"
            session.add(case)
            if case.operation == "merge":
                case.status, case.actor_id = "rejected", actor_id
                case.decision_note = "Beide Datensätze getrennt behalten."
                case.decided_at = dt.datetime.now(dt.UTC)
            else:
                session.flush()
                approve_case_in_session(
                    session,
                    case_id,
                    revision=revision,
                    target_id=None,
                    allow_create=True,
                    actor_id=actor_id,
                    note="Beide Datensätze getrennt behalten.",
                )
            if "review_error" in case.context:
                case.context = {key: value for key, value in case.context.items() if key != "review_error"}
                session.add(case)
            session.commit()
    except Exception as exc:
        logger.exception("Keep-both review failed for case %s", case_id)
        with get_session() as session:
            case = session.get(ReconciliationCase, identity, with_for_update=True)
            if case is not None and case.status == "processing":
                case.status = "pending"
                case.context = {**case.context, "review_error": str(exc)}
                session.add(case)
                session.commit()
        raise
