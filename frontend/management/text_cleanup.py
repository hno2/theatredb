"""Batch review UI for work families."""

from uuid import UUID

import pandas as pd
import streamlit as st
from sqlmodel import Session

from backend.config import canonical_role
from backend.reconciliation import stable_digest
from backend.text_cleanup import (
    ADAPTER,
    KEEP,
    NO_RELATION,
    RELATIONS,
    REMOVE,
    REVIEW,
    TRANSLATOR,
    apply_cleanup,
    cleanup_snapshot,
    search_cleanup_texts,
)
from backend.texts import labels_for_texts
from backend.user_management import get_session
from frontend.management.uifactory import _actor_id


@st.fragment
def render_text_cleanup() -> None:
    """Review many versions and their author credits in one transaction."""
    panel = st.expander("Fassungen aufräumen", on_change="rerun")
    if not panel.open:
        return
    with panel:
        st.caption(
            "Texte verknüpfen, nicht zusammenführen. Quellen und Produktionen bleiben am bisherigen Text. "
            "Vorschläge prüfen; gleiche Titel sind kein Identitätsnachweis."
        )
        query = st.text_input("Titel für Aufräumen suchen", type="search", live="500ms", key="cleanup_query").strip()
        if not query:
            return
        with get_session() as session:
            texts, truncated = search_cleanup_texts(session, query)
            if truncated:
                st.warning("Mehr als 100 Treffer. Bitte Suche einschränken.")
            if not texts:
                st.info("Keine Texte gefunden. Fehlendes Ausgangswerk zuerst in der Textverwaltung anlegen.")
                return
            root_query = st.text_input(
                "Ausgangswerk suchen", value=query, type="search", live="500ms", key="cleanup_root_query"
            ).strip()
            roots, roots_truncated = search_cleanup_texts(session, root_query)
            if roots_truncated:
                st.warning("Mehr als 100 Ausgangswerke. Bitte Suche einschränken.")
            labels = labels_for_texts(session, roots)
            root = st.selectbox(
                "Ausgangswerk wählen",
                [None, *labels],
                format_func=lambda value: labels[value] if value else "Bitte wählen",
                key="cleanup_root",
            )
            if not root:
                return
            ids = [text.id for text in texts if str(text.id) != root]
            if not ids:
                st.info("Keine weiteren Treffer.")
                return
            try:
                snapshot = cleanup_snapshot(session, UUID(root), ids)
            except ValueError as exc:
                st.error(str(exc))
                return
            _review(session, root, query, snapshot)


def _review(session: Session, root: str, query: str, snapshot: dict) -> None:  # ruff: ignore[complex-structure]
    rows = snapshot["rows"]
    prefix = f"cleanup_{root}_{stable_digest(query)[:12]}"
    hide_rejected = st.checkbox("Als kein Bezug geprüfte Texte ausblenden", value=True, key=f"{prefix}_hide_rejected")
    if hide_rejected:
        rows = [row for row in rows if not row["rejection"]]
    if not rows:
        st.info("Keine ungeprüften Texte in dieser Suche.")
        return
    select_suggested = st.checkbox(
        "Vorgeschlagene Fassungen auswählen",
        help="Gleicher Titel und vollständige Autoren sowie vorhandene Übersetzungs- oder Bearbeitungscredits.",
        key=f"{prefix}_suggested",
    )
    table = pd.DataFrame(
        [
            {
                "id": row["id"],
                "Auswahl": select_suggested
                and not row["rejection"]
                and row["suggested_match"]
                and row["suggestion"] in (TRANSLATOR, ADAPTER),
                "Titel": row["title"],
                "Sprache": ", ".join(row["languages"]),
                "Credits": " · ".join(f"{credit['name']} ({credit['role'] or '?'})" for credit in row["credits"]),
                "Quellen": ", ".join(source["source"] for source in row["sources"]),
                "Produktionen": len(row["productions"]),
                "Beziehung": NO_RELATION if row["rejection"] else row["suggestion"],
                "Status": "Kein Bezug"
                if row["rejection"]
                else ("Bereits verknüpft" if row["already_family"] else "Prüfen"),
            }
            for row in rows
        ]
    )
    edited = st.data_editor(
        table,
        key=f"{prefix}_rows_{select_suggested}",
        hide_index=True,
        disabled=["id", "Titel", "Sprache", "Credits", "Quellen", "Produktionen", "Status"],
        column_config={
            "id": None,
            "Beziehung": st.column_config.SelectboxColumn(
                "Beziehung", options=[REVIEW, *RELATIONS, NO_RELATION], required=True
            ),
        },
        alt="Kandidaten und Beziehungen zum Ausgangswerk",
    )
    selected = edited[edited["Auswahl"]].to_dict("records")
    if not selected:
        st.caption("Fassungen in der Tabelle auswählen.")
        return
    bulk = st.selectbox(
        "Beziehung für alle ausgewählten Texte",
        ["Einzelne Auswahl verwenden", *RELATIONS, NO_RELATION],
        key=f"{prefix}_bulk",
    )
    by_id = {row["id"]: row for row in rows}
    for selected_row in selected:
        if bulk != "Einzelne Auswahl verwenden":
            selected_row["Beziehung"] = bulk
    if any(row["Beziehung"] not in (*RELATIONS, NO_RELATION) for row in selected):
        st.warning("Für jede ausgewählte Fassung eine Beziehung wählen.")
        return
    author_rows = []
    root_authors = {
        str(credit["person_id"]) for credit in snapshot["root_credits"] if canonical_role(credit["role"]) == "author"
    }
    for selected_row in selected:
        row = by_id[selected_row["id"]]
        for author in row["authors"]:
            credit = next(credit for credit in row["credits"] if credit["id"] == author["id"])
            action = author["action"]
            if selected_row["Beziehung"] in ("Vorlage / nach", NO_RELATION):
                action = KEEP
            elif credit["person_id"] in root_authors:
                action = REMOVE
            author_rows.append(
                {
                    "id": author["id"],
                    "text_id": row["id"],
                    "Text": version_label(row),
                    "Person": author["name"],
                    "Bisher": "Autor",
                    "Aktion": action,
                }
            )
    if author_rows:
        st.markdown("**Autoren-Credits prüfen**")
        st.caption(
            "Entfernen betrifft nur den Credit dieser Fassung. Umwandlung wird nur bei Quellenbeleg vorgeschlagen; "
            "jede Aktion kann geändert werden."
        )
        actions = st.data_editor(
            pd.DataFrame(author_rows),
            key=f"{prefix}_authors_{stable_digest(selected)[:12]}",
            hide_index=True,
            disabled=["id", "text_id", "Text", "Person", "Bisher"],
            column_config={
                "id": None,
                "text_id": None,
                "Aktion": st.column_config.SelectboxColumn(
                    "Aktion", options=[KEEP, REMOVE, TRANSLATOR, ADAPTER], required=True
                ),
            },
            alt="Vorgeschlagene Änderungen an Autoren-Credits",
        ).to_dict("records")
    else:
        actions = []
    with st.expander("Quellen und Produktionen der Auswahl", on_change="rerun") as evidence:
        if evidence.open:
            for selection in selected:
                row = by_id[selection["id"]]
                st.write(f"**{row['title']}** · {labels_for_evidence(row)}")
                for source in row["sources"]:
                    st.write({"Quelle": source["source"], "URL": source["url"], "Angaben": source["payload"]})
                if row["productions"]:
                    st.write("Produktionen: " + ", ".join(row["productions"]))
                if not row["sources"]:
                    st.caption("Kein gespeicherter Quellenbeleg.")
    decisions = [
        {
            "id": row["id"],
            "relation": row["Beziehung"],
            "authors": {action["id"]: action["Aktion"] for action in actions if action["text_id"] == row["id"]},
        }
        for row in selected
    ]
    selected_ids = [UUID(row["id"]) for row in selected]
    current_snapshot = cleanup_snapshot(session, UUID(root), selected_ids)
    digest = stable_digest(current_snapshot)
    preview = {"root": root, "decisions": decisions, "snapshot": digest}
    if st.button("Vorschau erstellen", key=f"{prefix}_preview"):
        st.session_state["cleanup_preview"] = preview
    saved = st.session_state.get("cleanup_preview")
    if saved != preview:
        st.caption("Nach Änderungen erneut Vorschau erstellen.")
        return
    st.markdown("**Vorschau**")
    for decision in decisions:
        row = by_id[decision["id"]]
        connection = "bereits zur Werkfamilie verknüpft" if row["already_family"] else decision["relation"]
        st.write(f"{version_label(row)} → {connection} · {len(row['productions'])} Produktionen bleiben zugeordnet")
        for author in row["authors"]:
            action = decision["authors"][author["id"]]
            if action != KEEP:
                st.write(f"  {author['name']}: Autor → {action}")
    st.caption("Keine Texte werden zusammengeführt. Quellen und Produktionszuordnungen bleiben erhalten.")
    if st.button("Geprüfte Änderungen speichern", type="primary", key=f"{prefix}_save"):
        try:
            apply_cleanup(session, UUID(root), decisions, digest, _actor_id())
            session.commit()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]
            session.rollback()
            st.error(f"Änderungen nicht gespeichert: {exc}")
        else:
            st.session_state.pop("cleanup_preview", None)
            st.success(f"{len(decisions)} Fassungen geprüft und gespeichert.")
            st.rerun()


def labels_for_evidence(row: dict) -> str:
    """Summarize why a row was suggested."""
    credits = ", ".join(f"{credit['name']} ({credit['role'] or '?'})" for credit in row["credits"])
    return " · ".join(filter(None, (", ".join(row["languages"]), credits, row["suggestion"])))


def version_label(row: dict) -> str:
    """Distinguish similarly titled versions in the confirmation."""
    details = [", ".join(row["languages"]), ", ".join(source["source"] for source in row["sources"])]
    return f"{row['title']} · {' · '.join(filter(None, details))} [{row['id'][:8]}]"
