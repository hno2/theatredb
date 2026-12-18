"""German review desk: theatre uploads, production conflicts and manually submitted duplicates."""

import datetime as dt
import json
import re
from urllib.parse import quote, urlsplit
from uuid import UUID

import pandas as pd
import streamlit as st
from procrastinate.exceptions import ProcrastinateException
from sqlalchemy.exc import SQLAlchemyError
from streamlit.typing import DataEditorState

from backend import easy_edit_jobs
from backend.ai import AIError, rerank_merge_candidates
from backend.ai import enabled as ai_enabled
from backend.config import ENTITY_LABELS as KINDS
from backend.config import (
    FIELD_STATUS,
    IMPORT_RESULT_LABELS,
    PEOPLE_STATUS,
    REVIEW_STATUS_LABELS,
    role_label,
)
from backend.config import ROLE_LABELS as ROLES
from backend.config import SCRAPE_FRESHNESS as FRESHNESS
from backend.config import SCRAPE_SCOPES as SCOPES
from backend.data_quality import public_summary, season_label
from backend.easy_edit import EASY_EDIT, MAX_INPUT, proposal_theatre, suggested_theatre
from backend.easy_edit import prepare_review as prepare_easy_edit_review
from backend.entity_management import entities_by_ids, entity_page
from backend.import_status import FIELDS, scrape_overview, theatre_status
from backend.models import Organization
from backend.orif import as_staged
from backend.production_import import (
    OPERATION,
    ingest_records,
    production_review,
    resolve_production_case,
)
from backend.reconciliation import (
    approve_case,
    approve_quick_text_merges,
    count_cases,
    decide_case,
    discover_duplicates,
    latest_merge_undo,
    list_cases,
    list_mergeable_cases,
    preview_case,
    queue_duplicate,
    quick_text_merge_cases,
    search_entities,
    split_all_credit_cases,
    split_credit_case,
    undo_merge,
    undo_merge_batch,
)
from backend.reconciliation_jobs import enqueue_keep_both
from backend.texts import TEXT_METADATA_FIELDS
from backend.user_management import get_session
from frontend.management.mentions import render as render_mentions
from frontend.management.merge import FIELD_LABELS, format_organization_names
from frontend.management.merge import format_value as _format
from frontend.management.merge import styled as _styled
from frontend.management.review_shortcuts import review_shortcut as _review_shortcut
from frontend.management.theatertexte_mapping import organization_name_fields
from frontend.management.theatertexte_mapping import render as render_theatertexte_mapping
from frontend.management.uifactory import _actor_id
from frontend.views.helpers import theatre_city, theatre_label
from frontend.views.organization import (
    is_theapolis_url,
    load_organization_profile,
    render_quality_summary,
    render_web_link,
)

NEW_PRODUCTION = "__new__"


@st.cache_data(ttl=30, max_entries=256)
def _theatre_name(organization_id: str) -> str:
    organizations = entities_by_ids(Organization, {UUID(organization_id)})
    return theatre_label(organizations[0].name, organizations[0].address_locality) if organizations else ""


def _label(record: dict) -> str:
    name = record.get("name") or record.get("title") or "Ohne Titel"
    details = [
        theatre_city(name, record.get("address_locality"))
        or (_format("premiere", record["premiere"], record.get("premiere_precision")) if record.get("premiere") else "")
        or record.get("born")
        or ""
    ]
    if record.get("organization_id"):
        details.append(_theatre_name(record["organization_id"]))
    return " · ".join([name, *[detail for detail in details if detail]])


def _unique(labels: dict) -> dict:
    """Streamlit keys selectbox state by label: number repeated labels (namesakes) instead of showing UUIDs."""
    seen: dict[str, int] = {}
    result = {}
    for key, label in labels.items():
        seen[label] = seen.get(label, 0) + 1
        result[key] = label if seen[label] == 1 else f"{label} ({seen[label]})"
    return result


def _actor() -> str:
    return _actor_id() or "reconciliation-ui"


def _easy_edit_tab() -> None:
    st.write("Text einfügen und KI-Vorschläge erstellen. Erst nach Prüfung werden Daten übernommen.")
    st.caption("Der Worker sendet den Text an den konfigurierten KI-Dienst; er wird dauerhaft gespeichert.")
    with st.form("easy_edit_form"):
        text = st.text_area("Vorlage", height=240, max_chars=MAX_INPUT, key="easy_edit_text")
        submitted = st.form_submit_button("Vorschläge erzeugen", key="easy_edit_extract")
    if submitted:
        try:
            job_id = easy_edit_jobs.start(text or "", actor_id=_actor())
        except (ValueError, TypeError, SQLAlchemyError, ProcrastinateException) as exc:
            st.error(f"Auswertung konnte nicht gestartet werden: {exc}")
        else:
            st.session_state["easy_edit_job"] = str(job_id)
            st.success("Auswertung vorgemerkt. Sie läuft im Hintergrund.")
    _easy_edit_jobs()


def _easy_edit_jobs() -> None:  # ruff: ignore[complex-structure]
    jobs = easy_edit_jobs.jobs(actor_id=_actor())
    if not jobs:
        return
    labels = {
        "queued": "Wartet auf den Worker oder wird ausgewertet",
        "extracted": "Vorschläge prüfen",
        "failed": "Fehlgeschlagen",
        "approved": "Zur Prüfung gespeichert",
    }
    by_id = {job["id"]: job for job in jobs}
    selected = st.selectbox(
        "Meine Auswertungen",
        list(by_id),
        format_func=lambda key: (
            f"{by_id[key]['created_at'][:19].replace('T', ' ')} · "
            f"{labels.get(by_id[key]['status'], by_id[key]['status'])} · {key[:8]}"
        ),
        key="easy_edit_job",
    )
    job = by_id[selected]
    with st.expander("Eingefügter Ausgangstext"):
        st.text(job["context"]["pasted_evidence"])
    if job["status"] == "queued":
        _easy_edit_progress(selected)
    elif job["status"] == "failed":
        st.error(f"Auswertung fehlgeschlagen: {job['context'].get('error', 'Unbekannter Fehler')}")
        if st.button("Auswertung erneut starten", key=f"easy_retry_{selected}"):
            try:
                easy_edit_jobs.retry(UUID(selected), actor_id=_actor())
            except (ValueError, TypeError, SQLAlchemyError, ProcrastinateException) as exc:
                st.error(f"Auswertung konnte nicht gestartet werden: {exc}")
            else:
                st.rerun()
    elif job["status"] == "extracted":
        edited = st.text_area(
            "Vorschläge (JSON, vor dem Einreichen korrigierbar)",
            value=json.dumps(job["context"]["proposals"], ensure_ascii=False, indent=2),
            height=300,
            key=f"easy_edit_json_{selected}",
        )
        if st.button("Vorschläge zur Prüfung speichern", key=f"easy_edit_queue_{selected}"):
            try:
                proposals = json.loads(edited)
                if not isinstance(proposals, list):
                    raise TypeError("Eine Liste von Produktionen ist erforderlich.")
                easy_edit_jobs.save_proposals(UUID(selected), proposals, actor_id=_actor())
            except (ValueError, KeyError, TypeError, SQLAlchemyError) as exc:
                st.error(f"Vorschläge konnten nicht gespeichert werden: {exc}")
            else:
                st.rerun()
    elif job["status"] == "approved":
        st.success(f"{len(job['context']['case_ids'])} Vorschläge gespeichert. Weiter unter Produktionen prüfen.")


@st.fragment(run_every="5s")
def _easy_edit_progress(case_id: str) -> None:
    job = next((job for job in easy_edit_jobs.jobs(actor_id=_actor()) if job["id"] == case_id), None)
    if job is None or job["status"] != "queued":
        st.rerun()
    st.info("Wartet auf den Hintergrund-Worker oder wird ausgewertet. Status wird automatisch aktualisiert.")


def _easy_edit_case(case: dict) -> None:
    proposal = case["context"]["proposal"]
    with st.expander("Eingefügter Ausgangstext"):
        st.text(case["context"]["pasted_evidence"])
    edited = st.text_area(
        "Vorschlag (JSON)",
        value=json.dumps(proposal, ensure_ascii=False, indent=2),
        height=300,
        key=f"easy_review_json_{case['id']}",
    )
    query = st.text_input(
        "Theater suchen", value=proposal_theatre(proposal) or "", key=f"easy_theatre_query_{case['id']}"
    )
    theatres, _ = entity_page(Organization, query, limit=50, offset=0)
    options = {org.id: theatre_label(org.name, org.address_locality) for org in theatres}
    with get_session() as session:
        suggested = suggested_theatre(session, proposal_theatre(proposal))
    selected = st.selectbox(
        "Produzierendes Theater",
        list(options),
        index=list(options).index(suggested) if suggested in options else None,
        format_func=options.__getitem__,
        placeholder="Theater auswählen",
        key=f"easy_theatre_{case['id']}",
    )
    if st.button("Weiter zum Produktionsvergleich", disabled=selected is None, key=f"easy_next_{case['id']}"):
        try:  # ruff: ignore[too-many-statements-in-try-clause]
            edited_proposal = json.loads(edited)
            if not isinstance(edited_proposal, dict):
                raise TypeError("Ein Produktionsobjekt ist erforderlich.")
            if selected is None:
                raise ValueError("Bitte ein Theater auswählen.")
            with get_session() as session:
                prepare_easy_edit_review(session, UUID(case["id"]), edited_proposal, selected, actor_id=_actor())
                session.commit()
        except (ValueError, KeyError, TypeError, SQLAlchemyError) as exc:
            st.error(f"Vorschlag konnte nicht vorbereitet werden: {exc}")
        else:
            st.rerun()
    if st.button("Vorschlag ablehnen", key=f"easy_reject_{case['id']}"):
        decide_case(case["id"], status="rejected", actor_id=_actor(), note="Easy Edit abgelehnt")
        st.rerun()


def _import_tab() -> None:
    st.write(
        "Theater wählen und JSON hochladen. Gleiche Produktionen dieses Theaters werden automatisch ergänzt, "
        "neue Produktionen angelegt. Unterschiedliche bekannte Premierenjahre bleiben getrennt. "
        "Nur echte Widersprüche landen im Reiter **Produktionen**."
    )
    query = st.text_input("Theater suchen", key="upload_theatre_search", type="search", live="500ms")
    theatres, total = entity_page(Organization, query, limit=50, offset=0)
    if not total:
        st.info("Noch kein Theater vorhanden. Bitte zuerst unter Verwaltung → Organisationen anlegen.")
        return
    by_id = {str(org.id): org for org in theatres}
    theatre_labels = _unique({key: theatre_label(org.name, org.address_locality) for key, org in by_id.items()})
    theatre = st.selectbox(
        "Theater",
        list(by_id),
        index=None,
        placeholder="Theater auswählen",
        format_func=theatre_labels.__getitem__,
        key="upload_theatre",
    )
    if theatre:
        _theatre_status(theatre)
    uploaded = st.file_uploader(
        "Produktionsdatei (JSON)",
        type=["json"],
        help="Staged-Produktionsliste oder Open-Repertoire-Dokument (ORIF v2).",
    )
    records = None
    if uploaded is not None:
        try:
            records = as_staged(json.loads(uploaded.getvalue()))
        except ValueError as exc:  # includes json.JSONDecodeError
            st.error(f"Keine gültige JSON- oder ORIF-Datei: {exc}")
    first_url = (
        records[0].get("url", "") if isinstance(records, list) and records and isinstance(records[0], dict) else ""
    )
    source = st.text_input(
        "Quelle",
        value=urlsplit(first_url).netloc,
        key=f"upload_source_{uploaded.name if uploaded else ''}",
        help="Wird als zusätzliche Quelle an jeder Produktion gespeichert.",
    )
    match = re.match(r"(\d{8})_", uploaded.name) if uploaded else None
    inferred_date = dt.datetime.strptime(match[1], "%Y%m%d").replace(tzinfo=dt.UTC).date() if match else None
    known_date = st.checkbox("Erfassungsdatum bekannt", value=bool(inferred_date))
    capture = st.date_input("Stand der Quelldaten (nicht Importdatum)", value=inferred_date) if known_date else None
    ready = isinstance(records, list) and theatre is not None and bool(source.strip())
    if st.button("Importieren", type="primary", disabled=not ready) and ready and isinstance(records, list):
        with st.spinner(f"{len(records)} Produktionen werden geprüft und mit dem Bestand abgeglichen …"):
            result = ingest_records(
                records,
                organization_id=theatre,
                source_name=source,
                actor_id=_actor(),
                captured_at=dt.datetime.combine(capture, dt.time(), tzinfo=dt.UTC) if capture else None,
                file_name=uploaded.name if uploaded else None,
            )
        st.session_state["upload_result"] = (by_id[theatre].name, result)
        # Rerun so the conflict tab (rendered before this tab) shows the new cases; stay on this tab.
        st.session_state["show_import_tab"] = True
        st.rerun()
    _import_summary()
    _scrape_overview()


def _import_summary() -> None:
    saved = st.session_state.get("upload_result")
    if saved:
        theatre_name, result = saved
        st.success(f"Import für {theatre_name} abgeschlossen.")
        labels = IMPORT_RESULT_LABELS
        for column, (key, label) in zip(st.columns(len(labels)), labels.items(), strict=True):
            column.metric(label, len(result[key]))
        for key, label in labels.items():
            if result[key]:
                with st.expander(f"{label}: {len(result[key])}"):
                    st.write("\n".join(f"- {name} · {theatre_name}" for name in result[key]))
        if result["review"]:
            st.info("Offene Konflikte im Reiter **Produktionen** bearbeiten.")


def _scope(scope: str | None) -> str:
    if scope is None:
        return "Umfang unbekannt"
    return SCOPES.get(scope, f"Teil-Scrape (max. {scope.removeprefix('limit-')})")


def _age(days: int) -> str:
    icon = next((icon for limit, icon in FRESHNESS if days <= limit), "🔴")
    return f"{icon} heute" if days <= 0 else f"{icon} vor {days} Tagen"


def _share(count: int, total: int) -> str:
    return f"{count} ({count / total:.0%})" if total else "-"


def _theatre_status(organization_id: str) -> None:
    status = theatre_status(organization_id)
    latest = status["latest"]
    with st.container(border=True):
        if latest is None:
            st.markdown(f"**{status['theatre']}**: noch kein Upload.")
        else:
            date_label = "Stand" if latest["captured_known"] else "Hochgeladen (Stand unbekannt)"
            st.markdown(
                f"**{status['theatre']}** · {date_label} {latest['data_date']:%d.%m.%Y} ({_age(latest['age_days'])}) · "
                f"{_scope(latest['scope'])} · {latest['total']} Produktionen · Quelle {latest['source']}"
            )
        total = status["productions"]
        columns = st.columns(4)
        columns[0].metric("Produktionen", total)
        columns[1].metric("mit Upload-Quelle", _share(status["scraped"], total))
        columns[2].metric(
            "von eigener Website",
            _share(status["own_website"], total),
            help="Website: " + (", ".join(status["own_hosts"]) or "unbekannt - beim Theater hinterlegen"),
        )
        columns[3].metric("offene Konflikte", status["open_conflicts"])
        if total:
            st.dataframe(
                pd.DataFrame(
                    {"Feld": list(FIELDS.values()), "Vollständig": [n / total for n in status["fields"].values()]}
                ),
                column_config={
                    "Vollständig": st.column_config.ProgressColumn(format="percent", min_value=0, max_value=1)
                },
                hide_index=True,
                width="stretch",
            )
        if status["runs"]:
            with st.expander(f"Bisherige Uploads ({len(status['runs'])})"):
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Stand": run["data_date"].strftime("%d.%m.%Y"),
                                "Hochgeladen": run["imported_at"].strftime("%d.%m.%Y %H:%M"),
                                "Umfang": _scope(run["scope"]),
                                "Produktionen": run["total"],
                                "Ergänzt": run["merged"],
                                "Neu": run["created"],
                                "Konflikte": run["review"],
                                "Unverändert": run["unchanged"],
                                "Datei": run["file_name"] or "",
                            }
                            for run in status["runs"]
                        ]
                    ),
                    hide_index=True,
                    width="stretch",
                )


def _scrape_overview() -> None:
    st.divider()
    st.subheader("Scraping-Stand aller Theater")
    days = st.segmented_control(
        "Als aktuell gilt",
        [30, 90, 365],
        default=90,
        format_func=lambda value: f"≤ {value} Tage",
        key="overview_days",
    )
    overview = scrape_overview(recent_days=days or 90)
    columns = st.columns(3)
    columns[0].metric(f"Aktuell (≤ {overview['recent_days']} Tage)", _share(overview["recent"], overview["theatres"]))
    columns[1].metric("Jemals hochgeladen", _share(overview["uploaded"], overview["theatres"]))
    columns[2].metric("Theater mit Produktionen", overview["theatres"])
    if not overview["rows"]:
        st.info("Noch keine Uploads.")
        return
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Theater": row["theatre"],
                    "Stand": row["latest"]["data_date"].strftime("%d.%m.%Y"),
                    "Alter": _age(row["latest"]["age_days"]),
                    "Umfang": _scope(row["latest"]["scope"]),
                    "Produktionen": row["productions"],
                    "mit Upload-Quelle": row["scraped"] / row["productions"] if row["productions"] else 0.0,
                    "eigene Website": row["own_website"] / row["productions"] if row["productions"] else 0.0,
                    "Konflikte": row["open_conflicts"],
                }
                for row in overview["rows"]
            ]
        ),
        column_config={
            column: st.column_config.ProgressColumn(format="percent", min_value=0, max_value=1)
            for column in ("mit Upload-Quelle", "eigene Website")
        },
        hide_index=True,
        width="stretch",
    )
    st.caption("Älteste zuerst. 🟢 ≤ 30 Tage · 🟡 ≤ 90 Tage · 🔴 älter. Stand = Erfassungsdatum der Daten.")


def _field_table(review: dict) -> None:
    rows = [row for row in review["fields"] if row["status"] != "empty"]
    frame = pd.DataFrame(
        [
            {
                "Feld": row["label"],
                "Bestand": _format(row["field"], row["existing"], row.get("existing_precision"))
                if review["target"]
                else "—",
                "Upload": _format(row["field"], row["incoming"], row.get("incoming_precision")),
                "Ergebnis": FIELD_STATUS[row["status"]] if review["target"] else "🆕 neu",
            }
            for row in rows
        ]
    )
    if review["target"] is None:
        st.dataframe(frame, hide_index=True, width="stretch")
        return
    st.dataframe(_styled(frame, [row["status"] for row in rows]), hide_index=True, width="stretch")


def _consume_people_edits(draft: dict, editor_key: str) -> None:
    state: DataEditorState | None = st.session_state.get(editor_key)
    if state is None or not any(state.values()):
        return
    fields = {"Person": "name", "Funktion": "role", "Figur": "character"}
    for position, changes in state["edited_rows"].items():
        for column, field in fields.items():
            if column in changes:
                draft["rows"][position][field] = changes[column]
    draft["rows"] = [row for position, row in enumerate(draft["rows"]) if position not in state["deleted_rows"]]
    draft["rows"].extend(
        {
            "credit_index": None,
            "name": row.get("Person", ""),
            "role": row.get("Funktion", "actor"),
            "character": row.get("Figur", ""),
        }
        for row in state["added_rows"]
    )
    # Consume each native delta once; the next editor displays the persisted draft and fresh results.
    draft["epoch"] += 1


def _people_adjustments(incoming: dict, rows: list[dict]) -> dict:
    retained = {row["credit_index"] for row in rows if row["credit_index"] is not None}
    edits, added = {}, []
    for row in rows:
        index = row["credit_index"]
        values = {field: row[field] for field in ("name", "role", "character")}
        if index is None:
            added.append(values)
        else:
            changes = {field: value for field, value in values.items() if value != (incoming[index][field] or "")}
            if changes:
                edits[index] = changes
    return {
        "omitted_credits": [index for index in incoming if index not in retained],
        "edited_credits": edits,
        "added_credits": added,
    }


def _people_table(review: dict, key: str) -> tuple[dict, dict, bool]:
    incoming = {row["credit_index"]: row for row in review["people"] if row["status"] in {"new_person", "new_known"}}
    draft_key = f"{key}_draft_{review['revision']}"
    draft = st.session_state.setdefault(
        draft_key,
        {
            "rows": [
                {
                    field: row[field] if field != "character" else row[field] or ""
                    for field in ("credit_index", "name", "role", "character")
                }
                for row in incoming.values()
            ],
            "epoch": 0,
        },
    )
    _consume_people_edits(draft, f"{draft_key}_editor_{draft['epoch']}")
    adjustments = _people_adjustments(incoming, draft["rows"])
    live, valid = review, True
    if any(adjustments.values()):
        try:
            live = production_review(
                review["case_id"],
                target_id=review["target"]["id"] if review["target"] else None,
                create=review["target"] is None,
                **adjustments,
            )
        except ValueError as exc:
            st.error(f"Beteiligte prüfen: {exc}")
            valid = False
    statuses = {row["credit_index"]: row["status"] for row in live["people"] if "credit_index" in row}
    next_index = max((row["credit_index"] for row in review["people"] if "credit_index" in row), default=-1) + 1
    data, row_statuses = [], []
    for row in draft["rows"]:
        index = row["credit_index"]
        if index is None:
            index, next_index = next_index, next_index + 1
        row_statuses.append(statuses[index] if valid else "conflict")
        data.append(
            {
                "Person": row["name"],
                "Funktion": row["role"],
                "Figur": row["character"],
                "Ergebnis": PEOPLE_STATUS[statuses[index]] if valid else "⚠️ Angaben prüfen",
            }
        )
    st.caption(
        "Neue Verknüpfungen: Angaben bearbeiten, unten Personen hinzufügen oder Zeilen über das Papierkorb-Symbol auslassen."
    )
    st.data_editor(
        _styled(pd.DataFrame(data, columns=["Person", "Funktion", "Figur", "Ergebnis"]), row_statuses),
        num_rows="dynamic",
        disabled=["_index", "Ergebnis"],
        column_config={
            "Person": st.column_config.TextColumn(required=True),
            "Funktion": st.column_config.SelectboxColumn(
                options=list(dict.fromkeys([*ROLES, *[row["role"] for row in draft["rows"]]])),
                format_func=lambda value: role_label(str(value)),
                required=True,
                default="actor",
            ),
            "Figur": st.column_config.TextColumn(),
        },
        hide_index=True,
        width="stretch",
        key=f"{draft_key}_editor_{draft['epoch']}",
        alt="Neue Beteiligte mit live abgeglichenen Ergebnissen; Namen, Funktionen und Figuren sind bearbeitbar",
    )
    existing = [row for row in review["people"] if row["status"] in {"same", "kept"}]
    if existing:
        st.caption("Bereits verknüpft · bleibt erhalten")
        st.dataframe(
            _styled(
                pd.DataFrame(
                    [
                        {
                            "Person": row["name"],
                            "Funktion": role_label(row["role"]),
                            "Figur": row["character"] or "",
                            "Ergebnis": PEOPLE_STATUS[row["status"]],
                        }
                        for row in existing
                    ]
                ),
                [row["status"] for row in existing],
            ),
            hide_index=True,
            width="stretch",
            alt="Bestehende Beteiligte, deren Verknüpfungen erhalten bleiben",
        )
    st.caption(
        "Ergebnis wird nach jeder bestätigten Änderung neu abgeglichen. Gespeichert wird erst beim Zusammenführen."
    )
    return live, adjustments, valid


def _header(review: dict) -> None:
    left, right = st.columns(2)
    with left:
        st.caption("BESTAND (Datenbank)")
        if review["target"]:
            st.markdown(f"#### {review['target']['label']}")
            _record_link("production", review["target"]["id"])
            sources = review["target"]["sources"]
            st.write("Quellen: " + (", ".join(s["source"] for s in sources) if sources else "keine"))
            _source_links([{"name": source["source"], "url": source["url"]} for source in sources])
        else:
            st.markdown("#### 🆕 Neue Produktion")
            st.write(f"Wird bei {review['theatre']} angelegt.")
    with right:
        st.caption("UPLOAD")
        st.markdown(f"#### {review['incoming_label']}")
        stand = (
            dt.date.fromisoformat(review["captured_at"]).strftime("%d.%m.%Y") if review["captured_at"] else "unbekannt"
        )
        st.write(f"Quelle: {review['source']['name']} · Stand {stand}")
        render_web_link("Quelle öffnen", review["source"]["url"])


@st.fragment
def _conflict_case(case_id: str) -> None:
    try:
        _render_conflict_case(case_id)
    except (ValueError, KeyError, TypeError, SQLAlchemyError, ProcrastinateException) as exc:
        st.error(f"Datenabgleich fehlgeschlagen: {exc}")


def _venue_conflict_case(case_id: str, review: dict) -> None:
    st.subheader(review["incoming_label"])
    st.caption("Spielstätten anhand der importierten Bezeichnung zuordnen oder unzugeordnet lassen.")
    selections = {}
    for row in review["venue_matches"]:
        labels = _unique(
            {
                candidate["id"]: " · ".join(
                    part
                    for part in (
                        candidate["name"],
                        candidate["operator"],
                        candidate["street_address"],
                        candidate["postal_code"],
                        candidate["locality"],
                        candidate["country"],
                    )
                    if part
                )
                + f" [{candidate['id'][:8]}]"
                for candidate in row["candidates"]
            }
        )
        labels[""] = (
            f"Bestand behalten: {row['existing_name']} [{row['existing_id'][:8]}]"
            if row["existing_id"]
            else "Nicht zuordnen"
        )
        if row["existing_id"]:
            labels["remove"] = "Bestehende Zuordnung entfernen"
        selected = st.selectbox(
            f"{row['date']} · {row['label']}",
            ["", *[key for key in labels if key]],
            format_func=labels.__getitem__,
            key=f"venue_review_{case_id}_{row['date']}",
        )
        if selected:
            selections[row["date"]] = selected
    revision_key = f"venue_revision_{case_id}"
    shown_revision = st.session_state.get(revision_key, review["revision"])
    st.session_state[revision_key] = review["revision"]
    if st.button("Spielstätten speichern", key=f"venue_resolve_{case_id}"):
        resolve_production_case(case_id, revision=shown_revision, actor_id=_actor(), venue_choices=selections)
        st.session_state["_flash"] = f"Gespeichert: {review['incoming_label']}"
        st.session_state.pop("conflict_case", None)
        st.rerun()


def _render_conflict_case(case_id: str) -> None:
    suggested = production_review(case_id)
    if suggested.get("pasted_evidence"):
        with st.expander("Eingefügter Ausgangstext"):
            st.text(suggested["pasted_evidence"])
    if suggested.get("venue_only"):
        _venue_conflict_case(case_id, suggested)
        return
    candidates = {row["id"]: row for row in suggested["candidates"]}
    options = [*candidates, NEW_PRODUCTION]
    default = suggested["target"]["id"] if suggested["target"] else NEW_PRODUCTION
    target_labels = _unique(
        {
            **{key: f"{row['label']}  ({row['similarity']:.0%} ähnlich)" for key, row in candidates.items()},
            NEW_PRODUCTION: "🆕 Keine davon - als neue Produktion anlegen",
        }
    )
    selected_target = st.empty()
    with st.expander("Andere Produktion auswählen"):
        choice = st.selectbox(
            "Links · Bestehende Produktion",
            options,
            index=options.index(default),
            format_func=target_labels.__getitem__,
            key=f"conflict_target_{case_id}",
            help="Nur Produktionen desselben Theaters; tippen zum Suchen.",
        )
    selected_target.caption(f"Links · Vergleich mit: {target_labels[choice]}")
    create = choice == NEW_PRODUCTION
    review = (
        suggested
        if choice == default
        else production_review(case_id, target_id=None if create else choice, create=create)
    )
    _header(review)
    st.subheader("Felder")
    fields = st.empty()
    st.subheader("Beteiligte")
    review, adjustments, valid = _people_table(review, f"omit_credits_{case_id}_{choice}")
    with fields.container():
        _field_table(review)
    revision_key = f"conflict_revision_{case_id}_{choice}"
    shown_revision = st.session_state.get(revision_key, review["revision"])
    st.session_state[revision_key] = review["revision"]
    left_col, right_col, both_col = st.columns(3)
    shortcut = _review_shortcut(case_id, {"left": valid and not create, "right": valid, "both": valid and not create})
    use_left = left_col.button(
        "Zusammenführen · Bestand bevorzugen",
        icon=":material/arrow_back:",
        disabled=create or not valid,
        width="stretch",
        key=f"left_{case_id}",
        wrap=True,
    ) or (shortcut == "left" and not create)
    save = (
        right_col.button(
            "Zusammenführen · Upload bevorzugen" if not create else "Neue Produktion anlegen",
            icon=":material/arrow_forward:",
            width="stretch",
            key=f"resolve_{case_id}",
            wrap=True,
            disabled=not valid,
        )
        or shortcut == "right"
    )
    add_anyway = both_col.button(
        "Beide behalten",
        icon=":material/call_split:",
        width="stretch",
        key=f"add_anyway_{case_id}",
        disabled=create or not valid,
        wrap=True,
        help="Upload als eigene Produktion anlegen und den bestehenden Datensatz unverändert behalten.",
    ) or (shortcut == "both" and not create)
    st.caption("Tastatur: ← Bestand · → Upload · ↑ beide behalten (nicht bei fokussierten Bedienelementen).")
    if not create:
        st.caption(
            "Beide Angaben werden in der bestehenden Produktion zusammengeführt. Bei abweichenden Werten "
            "entscheidet die gewählte Seite; fehlende Werte und Listen werden ergänzt."
        )
    if valid and (save or use_left or add_anyway):
        choices = dict.fromkeys(review["conflicts"], "existing" if use_left else "incoming")
        try:
            if add_anyway:
                review = production_review(case_id, create=True)
                shown_revision, create, choices = review["revision"], True, {}
            resolve_production_case(
                case_id,
                revision=shown_revision,
                actor_id=_actor(),
                target_id=None if create else choice,
                create=create,
                choices=choices,
                **adjustments,
            )
        except ValueError as exc:
            if "Data changed" in str(exc):
                st.error(
                    "Daten wurden zwischenzeitlich geändert. Der Vergleich ist aktualisiert - bitte erneut prüfen."
                )
            else:
                st.error(f"Zusammenführung fehlgeschlagen: {exc}")
        else:
            st.session_state["_flash"] = f"Gespeichert: {review['incoming_label']}"
            st.session_state.pop("conflict_case", None)
            st.rerun()


def _duplicates_tab() -> None:
    kind = st.selectbox(
        "Bereich",
        ["person", "organization", "text", "production", "award"],
        format_func=KINDS.__getitem__,
        key="duplicate_kind",
    )
    query = st.text_input("Name, Titel oder UUID suchen", key="duplicate_query", type="search", live="500ms")
    meaningful = len(query.strip()) >= 2 or len(query.strip()) == 36
    records = search_entities(kind, query, limit=50)
    st.caption(
        "Maximal 50 Treffer. Mit 2 Zeichen oder UUID gezielt suchen."
        if not meaningful
        else "Bis zu 50 gezielte Treffer."
    )
    _duplicate_pairs(kind, query, records)


def _duplicate_pairs(kind: str, query: str, records: list[dict]) -> None:
    st.write("Bestehende Duplikate finden oder zwei bekannte Datensätze manuell zur Prüfung einreichen.")
    st.caption("Bei gleichen Namen helfen Ort, Datum und Theater.")
    choices = {row["id"]: row for row in records}
    left_labels = _unique({None: "Bitte wählen", **{key: _label(row) for key, row in choices.items()}})
    left = st.selectbox(
        "Bevorzugter Datensatz",
        [None, *choices],
        format_func=left_labels.__getitem__,
        key=f"duplicate_left_{kind}",
    )
    right_query = st.text_input(
        "Zweiten Datensatz suchen (auch anderer Name möglich)",
        key="duplicate_right_query",
        type="search",
        live="500ms",
    )
    right_records = search_entities(kind, right_query, limit=50) if len(right_query.strip()) >= 2 else records
    right_choices = {row["id"]: row for row in right_records if row["id"] != left}
    right_labels = _unique({None: "Bitte wählen", **{key: _label(row) for key, row in right_choices.items()}})
    right = st.selectbox(
        "Mögliches Duplikat",
        [None, *right_choices],
        format_func=right_labels.__getitem__,
        key=f"duplicate_right_{kind}",
    )
    reason = st.text_input("Begründung", key="duplicate_reason")
    if (
        st.button("Duplikat zur Prüfung einreichen", disabled=not (left and right and reason.strip()))
        and left
        and right
    ):
        case = queue_duplicate(kind, left, right, reason=reason, actor_id=_actor())
        st.session_state["_flash"] = (
            "Duplikat gespeichert. Im passenden Typ-Reiter prüfen; noch nichts zusammengeführt."
        )
        st.rerun()
    st.divider()
    st.caption(
        "Ähnlichkeitssuche ist begrenzt, kein vollständiger Datenbankscan. Vorschläge werden nie automatisch gemergt."
    )
    if st.button(
        "Ähnliche Datensätze suchen",
        disabled=len(query.strip()) < 2 and len(query.strip()) != 36,
    ):
        st.session_state.duplicate_results = (kind, query, discover_duplicates(kind, query, limit=30))
    saved = st.session_state.get("duplicate_results")
    if saved and saved[:2] == (kind, query):
        if not saved[2]:
            st.info("Keine Vorschläge im untersuchten Ausschnitt.")
        for pair in saved[2]:
            candidate = pair["right"]
            with st.expander(f"{_label(pair['left'])} ↔ {candidate['label']}"):
                confidence = {"high": "Hoch", "medium": "Mittel", "low": "Niedrig"}.get(
                    candidate.get("confidence_band"), "Unbekannt"
                )
                st.write(
                    f"Entscheidung: **{confidence}** · Punktzahl {candidate.get('score', 0):.0f}/100 · "
                    f"Titel-/Namensähnlichkeit {candidate['similarity']:.0%}"
                )
                if candidate.get("safe_to_confirm"):
                    st.success("Eindeutig genug für Schnellbestätigung; Konflikte werden weiterhin gesperrt.")
                st.write("Belege:", candidate["evidence"])
                if candidate["conflicts"]:
                    st.warning(" · ".join(candidate["conflicts"]))
                st.json({"links": pair["left"], "rechts": candidate["record"]}, expanded=False)
                if st.button("Als Prüffall speichern", key=f"pair_{pair['left']['id']}_{candidate['id']}"):
                    case = queue_duplicate(
                        kind,
                        pair["left"]["id"],
                        candidate["id"],
                        reason="Ähnlichkeitssuche: " + "; ".join(candidate["evidence"]),
                        actor_id=_actor(),
                        candidate=candidate,
                    )
                    st.success(f"Prüffall {case.id} gespeichert.")
                    st.rerun()


def _select_target(case: dict, initial: dict) -> str | None:
    if case["operation"] == "merge":
        st.caption(f"Links · Vergleich mit: {_label(initial['current'])}")
        return initial["target_id"]
    selected_target = st.empty()
    with st.expander("Anderen Datensatz auswählen"):
        query = st.text_input(
            "Name, Titel oder UUID",
            key=f"target_query_{case['id']}",
            type="search",
            live="500ms",
        )
        candidates = {c["id"]: c for c in initial["candidates"]}
        ai_key = f"target_ai_candidates_{case['id']}"
        if (
            ai_enabled()
            and len(candidates) > 1
            and st.button("Unsichere Kandidaten lokal mit AI neu ordnen", key=f"{ai_key}_run", width="stretch")
        ):
            try:
                st.session_state[ai_key] = rerank_merge_candidates(
                    case["entity_type"],
                    case["incoming"],
                    list(candidates.values()),
                )
            except AIError as exc:
                st.error(f"AI-Neubewertung fehlgeschlagen: {exc}")
        if ai_key in st.session_state:
            candidates = {candidate["id"]: candidate for candidate in st.session_state[ai_key]}
        options = {key: candidate["record"] for key, candidate in candidates.items()}
        if initial["target_state"]:
            record = initial["target_state"]["record"]
            options[record["id"]] = record
        if len(query.strip()) >= 2 or len(query.strip()) == 36:
            options.update({row["id"]: row for row in search_entities(case["entity_type"], query, limit=50)})
        labels = _unique(
            {
                "choose": "Bitte wählen",
                **(
                    {"new": "Neuen Datensatz anlegen (nur nach Zustimmung)"}
                    if case["operation"] != "text_lineage" and not case["context"].get("pending_derived")
                    else {}
                ),
                **{
                    key: _label(row)
                    + (
                        " · Autor: " + (", ".join(candidates[key].get("authors", [])) or "unbekannt")
                        if case["entity_type"] == "text" and key in candidates
                        else ""
                    )
                    + (
                        f" · AI: {candidates[key]['ai_decision']} - {candidates[key]['ai_reason']}"
                        if key in candidates and "ai_decision" in candidates[key]
                        else ""
                    )
                    for key, row in options.items()
                },
            }
        )
        choice = st.selectbox(
            "Links · Bestehender Datensatz",
            list(labels),
            format_func=labels.__getitem__,
            index=list(labels).index(initial["target_id"])
            if initial["target_id"] in labels
            else list(labels).index(next(iter(options)))
            if options
            else 0,
            key=f"target_{case['id']}",
        )
    selected_target.caption(f"Links · Vergleich mit: {labels[choice]}")
    return choice


def _record_link(kind: str, record_id: str) -> None:
    page = {
        "person": "persons",
        "text": "texts",
        "production": "productions",
        "organization": "organizations",
        "award": "awards",
    }[kind]
    st.markdown(f"[Datensatz bearbeiten](./{page}?{kind}={record_id})")


def _source_links(sources: list[dict]) -> None:
    seen_urls: set[str] = set()
    theapolis_shown = False
    for source in sources:
        url = source["url"]
        if url and url in seen_urls:
            continue
        if url and is_theapolis_url(url):
            if theapolis_shown:
                continue
            theapolis_shown = True
        if url:
            seen_urls.add(url)
        render_web_link(source["name"], url)


def _review_header(case: dict, preview: dict) -> None:
    left, right = st.columns(2)
    for column, side in ((left, "left"), (right, "right")):
        with column:
            state = preview["target_state"] if side == "left" else preview["duplicate_state"]
            if state:
                _record_link(case["entity_type"], state["record"]["id"])
            _source_links(preview["sources"][side])
            if not preview["sources"][side]:
                st.caption("Keine Quelle hinterlegt.")
    if preview.get("credit_target"):
        st.info(
            f"Person für Credit wählen: {_label(preview['credit_target'])}. Andere Namensvetter bleiben unverändert."
        )


def _format_titles(titles: list[dict]) -> str:
    return _format("titles", [f"{t['title']} ({t['language']})" if t.get("language") else t["title"] for t in titles])


def _publisher_rows(case: dict, preview: dict) -> tuple[list[dict], list[str]]:
    compared, statuses = [], []
    fields = {row["field"]: row["incoming"] for row in preview["fields"]}
    observations = case["context"].get("publisher_observations", [])
    seen_fields: set[str] = set()
    for index, observation in enumerate(observations, start=1):
        source_label = f"Quelle {index}" if len(observations) > 1 else "Quelle"
        for field in TEXT_METADATA_FIELDS:
            if field.endswith("_precision"):
                continue
            value = observation.get(field)
            current = preview["current"].get(field)
            precision = observation.get(f"{field}_precision")
            current_precision = preview["current"].get(f"{field}_precision")
            earlier_value = field in seen_fields
            if value not in (None, "", [], {}):
                seen_fields.add(field)
            if value in (None, "", [], {}) or fields.get(field) == value:
                continue
            if value == current and (not precision or current_precision):
                continue
            label = FIELD_LABELS.get(field, field.replace("_", " "))
            compared.append(
                {
                    "Feld": f"{label} ({source_label}, nur bei Lücke)",
                    "Links": _format(field, current, current_precision),
                    "Rechts": _format(field, value, precision),
                }
            )
            statuses.append("unchanged" if earlier_value else "new" if current in (None, "", [], {}) else "conflict")
        titles = observation.get("titles", [])
        if titles:
            existing = (preview["target_state"] or {}).get("references", {}).get("texttitle.text_id", [])
            compared.append(
                {
                    "Feld": f"Titelvarianten ({source_label}, werden ergänzt)",
                    "Links": _format_titles(existing),
                    "Rechts": _format_titles(titles),
                }
            )
            statuses.append("extended")
        if original_subtitle := observation.get("original_subtitle"):
            compared.append(
                {
                    "Feld": f"Originaluntertitel ({source_label}, nur bei leerer Werkfassung)",
                    "Links": "Siehe Werkfassung",
                    "Rechts": original_subtitle,
                }
            )
            statuses.append("unchanged")
    return compared, statuses


def _comparison_rows(case: dict, preview: dict) -> tuple[list[dict], list[str]]:
    rows = preview["fields"]
    compared = [
        {
            "Feld": FIELD_LABELS.get(row["field"], row["field"].replace("_", " ")),
            "Links": _format(row["field"], row["current"], row.get("current_precision")),
            "Rechts": _format(row["field"], row["incoming"], row.get("precision")),
        }
        for row in rows
    ]
    statuses = [
        "new" if row["current"] in (None, "", [], {}) else "extended" if isinstance(row["value"], list) else "conflict"
        for row in rows
    ]
    if case["entity_type"] == "organization":
        current = (preview["target_state"] or {}).get("references", {}).get("organizationname.organization_id", [])
        incoming = (preview["duplicate_state"] or {}).get("references", {}).get("organizationname.organization_id", [])
        if current or incoming:
            compared.append(
                {
                    "Feld": "Weitere Namen",
                    "Links": format_organization_names(current),
                    "Rechts": format_organization_names(incoming),
                }
            )
            statuses.append("extended" if incoming else "unchanged")
    if case["entity_type"] == "text":
        if not any(row["field"] == "title" for row in rows):
            compared.insert(
                0,
                {
                    "Feld": "Titel",
                    "Links": _format("title", preview["current"].get("title")),
                    "Rechts": _format("title", preview["incoming"].get("title")),
                },
            )
            statuses.insert(0, "unchanged")
        for role in ("author", "translator", "composer", "lyricist", "adapter", "editor"):
            current = preview["text_credits"].get(role, [])
            incoming = (
                preview["duplicate_text_credits"].get(role, [])
                if preview["duplicate_state"]
                else case["incoming"].get(f"{role}s", [])
            )
            if role == "author" or current or incoming:
                row = {
                    "Feld": "Autor:innen" if role == "author" else ROLES.get(role, role),
                    "Links": _format(role, current),
                    "Rechts": _format(role, incoming),
                }
                status = (
                    "unchanged" if set(current) == set(incoming) or not incoming else "conflict" if current else "new"
                )
                if role == "author":
                    compared.insert(1, row)
                    statuses.insert(1, status)
                else:
                    compared.append(row)
                    statuses.append(status)
        publisher_rows, publisher_statuses = _publisher_rows(case, preview)
        compared.extend(publisher_rows)
        statuses.extend(publisher_statuses)
    return compared, statuses


def _render_blockers(case: dict, preview: dict) -> None:
    if not preview["blocked"]:
        return
    st.warning("Noch nicht genehmigbar: Abhängige Prüffälle zuerst bearbeiten.")
    for detail in preview["blocked_details"]:
        st.markdown(detail["message"])
        if not detail.get("entity_type"):
            continue
        st.link_button(
            f"{KINDS[detail['entity_type']]}: {detail['label']} prüfen",
            url=(
                "?tab="
                + quote(KINDS[detail["entity_type"]])
                + "&case="
                + detail["case_id"]
                + "&return_tab="
                + quote(KINDS[case["entity_type"]])
                + "&return_case="
                + case["id"]
            ),
            icon=":material/open_in_new:",
            width="content",
        )
    st.caption("Abhängige Prüffälle zuerst bearbeiten. Fehlende Angaben gelten nicht als Widerspruch.")


def _comparison(case: dict, preview: dict) -> list[str]:
    _review_header(case, preview)
    if case["operation"] == "link_text" and case["reason"] == "Several works share this title; select a text.":
        st.warning(
            "Mehrere Werke haben diesen Titel. Der Vergleich zeigt nur das links gewählte Werk; "
            "andere mögliche Werke und ihre Autoren stehen unter „Anderen Datensatz auswählen“. Identität bitte prüfen."
        )
    _render_blockers(case, preview)
    if preview["credits"]:
        st.subheader("Beteiligte Personen & Credits")
        st.dataframe(preview["credits"], hide_index=True)
        st.caption(
            "Bestehende Credits bleiben erhalten. Neue Credits werden nur mit genehmigter Personenidentität ergänzt."
        )
    if case["operation"] == "merge":
        st.warning(
            "Beim Zusammenführen wird das Duplikat gelöscht. Alle Verknüpfungen werden auf den gewählten Datensatz "
            "umgehängt; Quellbelege, Weiterleitungen und Änderungsverlauf bleiben erhalten. "
            "Nicht ausgewählte Konfliktwerte bleiben nur im Verlauf erhalten."
        )
        with st.expander("Betroffene Verknüpfungen und Quellen"):
            st.json({"Ziel": preview["target_state"], "Duplikat": preview["duplicate_state"]})
    st.caption("Grün: neu ergänzt · Blau: Liste erweitert · Rot: abweichender bekannter Wert.")
    compared, statuses = _comparison_rows(case, preview)
    if case["entity_type"] == "text":
        st.caption("Credits und Fassungen werden mitgeprüft; bestehende Credits werden nicht gelöscht.")
        if case["context"].get("publisher_observations"):
            st.caption(
                "Verlagsangaben ergänzen nur leere Felder; vorhandene Werte bleiben erhalten. "
                "Bei mehreren Quellen füllt der erste vorhandene Wert die Lücke. "
                "Ein Originaluntertitel ergänzt nur eine leere Angabe der eindeutigen Werkfassung."
            )
    if compared:
        frame = pd.DataFrame(compared)
        st.dataframe(_styled(frame, statuses), hide_index=True, width="stretch", alt="Feldvergleich links und rechts")
    selected = [row["field"] for row in preview["fields"] if row["selected"]]
    if not preview["fields"] and not case["context"].get("publisher_observations"):
        st.info("Keine Feldänderungen. Quellzuordnung und neue, geprüfte Credits können trotzdem übernommen werden.")
    with st.expander("Vollständige Quelldaten und Credits"):
        st.json({"Daten": preview["incoming"], "Kontext": case["context"], "Quellen": preview["sources"]})
    return selected


def _assessment_choices(preview: dict) -> dict[str, str]:
    result = preview.get("assessment_result")
    if result is None:
        return {}
    st.subheader("Datenqualität nach der Zusammenführung")
    st.caption(
        "Prüfungen werden als zusammengehörige Blöcke übernommen. "
        "Unterschiedliche Historienzeiträume werden nicht automatisch vereinigt."
    )
    labels = {
        preview["target_state"]["record"]["id"]: "Bevorzugter Datensatz",
        preview["duplicate_state"]["record"]["id"]: "Duplikat",
    }
    blocks, checks = dict(result["blocks"]), dict(result["season_checks"])
    choices = {}
    for conflict in preview["assessment_conflicts"]:
        key = conflict["key"]
        title = (
            f"Spielzeit {season_label(int(key.removeprefix('season:')))}"
            if key.startswith("season:")
            else {"general": "Allgemeine Angaben", "history": "Produktionshistorie", "update": "Aktualisierung"}[key]
        )
        st.markdown(f"**{title}: Welche Prüfung bleibt gültig?**")
        for column, option in zip(st.columns(2), conflict["options"], strict=True):
            with column.container(border=True):
                st.caption(labels[option["entity_id"]])
                value = option["value"]
                summary = public_summary(value, [value] if key.startswith("season:") else [])
                if key.startswith("season:"):
                    st.text(summary["season_label"])
                elif key == "update":
                    st.text(summary["update_reason"])
                else:
                    st.text(summary["general_label"] if key == "general" else summary["history_label"])
                for evidence in summary["evidence"]:
                    st.text(evidence)
                st.json(value, expanded=False)
        choice = st.selectbox(
            f"{title}: Prüfung übernehmen von",
            conflict["sources"],
            index=None,
            placeholder="Prüfung auswählen",
            format_func=labels.__getitem__,
            key=f"assessment_{preview['revision']}_{key}",
        )
        if choice is not None:
            choices[key] = choice
            value = next(option["value"] for option in conflict["options"] if option["entity_id"] == choice)
            (checks if key.startswith("season:") else blocks)[key] = value
    if len(choices) == len(preview["assessment_conflicts"]):
        merged = {field: value for block in blocks.values() if block for field, value in block.items()}
        render_quality_summary({**merged, "season_checks": list(checks.values())})
    else:
        st.info("Bitte alle Prüfungskonflikte lösen. Danach wird der endgültige Prüfstand angezeigt.")
    return choices


def _decision_buttons(
    case_id: str,
    preview: dict,
    target_choice: str | None,
    selected: list[str],
    assessment_choices: dict[str, str],
    new_preview: dict | None = None,
    organization_name: dict | None = None,
) -> None:
    case = preview["case"]
    quick_text = (
        case.get("entity_type") == "text"
        and case["operation"] == "merge"
        and not preview.get("blocked")
        and not preview.get("assessment_conflicts")
        and all(
            field.get("current") == field.get("incoming") or field.get("conflict") is False
            for field in preview.get("fields", [])
        )
        and bool(preview.get("text_credits", {}).get("author"))
        and set(preview["text_credits"]["author"]) == set(preview.get("duplicate_text_credits", {}).get("author", []))
        and preview.get("target_state", {}).get("record", {}).get("title")
        == preview.get("duplicate_state", {}).get("record", {}).get("title")
    )
    confirmed = True
    if case["operation"] == "merge" and not quick_text:
        confirmed = st.checkbox(
            "Identität geprüft; Zusammenführung und Löschen des Duplikats bestätigen",
            key=f"confirm_{case_id}_{target_choice}_{preview['revision']}",
        )
    elif quick_text:
        st.caption("Schnellbestätigung: gleicher Titel, gleiche vollständige Autor:innen, keine Konflikte.")
    if target_choice == "new":
        st.info("Neuanlage übernimmt alle Quelldaten.")
    allowed = (
        confirmed
        and target_choice not in {None, "choose"}
        and not preview["blocked"]
        and len(assessment_choices) == len(preview.get("assessment_conflicts", []))
    )
    left, right, both = st.columns(3)
    can_create = new_preview is not None and not new_preview["blocked"]
    can_keep_both = case["operation"] == "merge" or (can_create and target_choice not in {None, "choose", "new"})
    shortcut = _review_shortcut(
        case_id, {"left": allowed and target_choice != "new", "right": allowed, "both": can_keep_both}
    )
    use_left = left.button(
        "Zusammenführen · Links bleibt" if case["operation"] == "merge" else "Bestand bevorzugen",
        icon=":material/arrow_back:",
        disabled=not allowed or target_choice == "new",
        width="stretch",
        key=f"left_{case_id}",
        wrap=True,
    ) or (shortcut == "left" and allowed and target_choice != "new")
    use_right = right.button(
        "Zusammenführen · Rechts bleibt"
        if case["operation"] == "merge"
        else "Neuen Datensatz anlegen"
        if target_choice == "new"
        else "Vorschlag bevorzugen",
        icon=":material/arrow_forward:",
        disabled=not allowed,
        width="stretch",
        key=f"right_{case_id}",
        wrap=True,
    ) or (shortcut == "right" and allowed)
    keep_both = both.button(
        "Beide behalten",
        icon=":material/call_split:",
        width="stretch",
        key=f"discard_{case_id}",
        disabled=not can_keep_both,
        wrap=True,
        help=(
            "Beide Datensätze unverändert behalten."
            if case["operation"] == "merge"
            else "Bestehenden Datensatz behalten und den Vorschlag als neuen Datensatz anlegen, sofern möglich."
        ),
    ) or (shortcut == "both" and can_keep_both)
    st.caption("Tastatur: ← links · → rechts · ↑ beide behalten (nicht bei fokussierten Bedienelementen).")
    if use_left or use_right:
        entity_id = _save_review(preview, target_choice, selected, assessment_choices, use_left, organization_name)
        token = latest_merge_undo(case["entity_type"], entity_id) if case["operation"] == "merge" else None
        st.session_state["review_merge_undo"] = token["id"] if token else None
        load_organization_profile.clear()
        st.session_state["_flash"] = f"Gespeichert: {entity_id}"
        _navigate_back_after_review()
        st.rerun()
    if case["operation"] == "merge":
        st.caption(
            "Die gewählte Seite bleibt als Datensatz bestehen; die andere wird zusammengeführt und gelöscht. "
            "Fehlende Angaben werden ergänzt, Listen vereinigt. Bei widersprüchlichen Werten gewinnt die gewählte Seite."
        )
    elif target_choice != "new":
        st.caption(
            "Der Vorschlag wird mit dem linken Datensatz verknüpft. Fehlende Angaben werden ergänzt, Listen vereinigt. "
            "Bei widersprüchlichen Werten gewinnt Bestand oder Vorschlag, je nach Auswahl."
        )
    if case["operation"] != "merge" and target_choice not in {None, "choose", "new"} and not can_create:
        reason = (
            " · ".join(detail["message"] for detail in new_preview.get("blocked_details", []))
            if new_preview and new_preview["blocked"]
            else ("Für diesen Prüffall ist keine separate Neuanlage möglich.")
        )
        st.caption(f"Beide behalten nicht möglich: {reason}")
    if keep_both:
        enqueue_keep_both(case_id, (new_preview or preview)["revision"], _actor())
        st.session_state["_flash"] = "Entscheidung wird im Hintergrund verarbeitet."
        _navigate_back_after_review()
        st.rerun()


def _save_review(
    preview: dict,
    target_choice: str | None,
    selected: list[str],
    assessment_choices: dict[str, str],
    use_left: bool,
    organization_name: dict | None = None,
) -> UUID:
    case_id = preview["case"]["id"]
    if not use_left and preview["case"]["operation"] == "merge":
        preview = st.session_state[f"reverse_{case_id}_{preview['revision']}"]
        selected = [row["field"] for row in preview["fields"] if row["selected"]]
    fields = (
        selected if use_left or preview["case"]["operation"] == "merge" else [row["field"] for row in preview["fields"]]
    )
    if organization_name is not None:
        fields = [field for field in fields if field != "name"]
    return approve_case(
        case_id,
        revision=preview["revision"],
        target_id=preview["target_id"],
        fields=fields,
        allow_create=target_choice == "new",
        actor_id=_actor(),
        note="Links übernommen." if use_left else "Rechts übernommen.",
        assessment_choices=assessment_choices,
        organization_name=organization_name,
    )


def _pending_case(case: dict) -> None:  # ruff: ignore[complex-structure]
    case_id = case["id"]
    if error := case["context"].get("review_error"):
        st.error(f"Hintergrundverarbeitung fehlgeschlagen: {error}. Bitte erneut prüfen.")
    initial_key = f"initial_preview_{case_id}"
    if initial_key not in st.session_state or st.session_state[initial_key]["case"] != case:
        st.session_state[initial_key] = preview_case(case_id)
        st.session_state.pop(f"new_preview_{case_id}", None)
    initial = st.session_state[initial_key]
    target_choice = _select_target(case, initial)
    target_id = target_choice if target_choice not in {None, "choose", "new"} else None
    preview_key = f"preview_{case_id}_{target_id}"
    if st.button("Vergleich aktualisieren", key=f"refresh_{case_id}"):
        st.session_state.pop(initial_key, None)
        st.session_state.pop(preview_key, None)
        st.session_state.pop(f"new_preview_{case_id}", None)
        st.rerun()
    if preview_key in st.session_state and st.session_state[preview_key]["case"] != initial["case"]:
        st.session_state.pop(preview_key)
        st.session_state.pop(f"new_preview_{case_id}", None)
    if preview_key not in st.session_state:
        st.session_state[preview_key] = preview_case(case_id, target_id=target_id) if target_id else initial
    preview = st.session_state[preview_key]
    if case["operation"] == "ambiguous_credits":
        st.warning(
            "Alter Sammelfall: Nur die Personen dieses Datensatzes werden als einzelne Personen-Prüffälle angelegt. "
            "Noch keine Person wird zugeordnet."
        )
        single, bulk = st.columns(2)
        if single.button("Diesen Fall aufteilen", key=f"split_{case_id}", width="stretch"):
            split_credit_case(case_id, revision=preview["revision"], actor_id=_actor())
            st.rerun()
        if bulk.button("Alle alten Sammelfälle aufteilen", key="split_all_credits", type="primary", width="stretch"):
            st.session_state["_flash"] = f"{split_all_credit_cases(actor_id=_actor())} Sammelfälle aufgeteilt."
            st.rerun()
        return
    if case["operation"] == "merge":
        reverse_key = f"reverse_{case_id}_{preview['revision']}"
        if reverse_key not in st.session_state:
            reverse = preview_case(case_id, target_id=preview["duplicate_state"]["record"]["id"])
            if (
                reverse["target_state"] != preview["duplicate_state"]
                or reverse["duplicate_state"] != preview["target_state"]
                or reverse["case"] != preview["case"]
            ):
                raise ValueError("Data changed since preview. Refresh and review again.")
            st.session_state[reverse_key] = reverse
    selected = _comparison(case, preview)
    assessment_choices = _assessment_choices(preview)
    name = None
    if case["entity_type"] == "organization" and case["operation"] == "import" and target_id:
        name = organization_name_fields(f"review_{case_id}_{target_id}", case["incoming"]["name"])
        if name is not None:
            st.caption("Der bisherige Hauptname bleibt erhalten.")
    new_preview = None
    if (
        case["operation"] in {"import", "credit", "link_text"}
        and not case["target_id"]
        and not case["context"].get("pending_derived")
    ):
        new_preview = st.session_state.setdefault(f"new_preview_{case_id}", initial)
    _decision_buttons(case_id, preview, target_choice, selected, assessment_choices, new_preview, name)


def _review_undo_banner() -> None:
    token_ids = st.session_state.get("review_merge_undo_batch", [])
    if token_ids:
        st.success(f"{len(token_ids)} Zusammenführungen gespeichert. Der gesamte Schnellstapel ist rückgängig machbar.")
        if st.button(
            "Schnellstapel rückgängig",
            icon=":material/undo:",
            key="undo_review_merge_batch",
            width="stretch",
        ):
            try:
                undo_merge_batch(token_ids, actor_id=_actor())
            except (TypeError, ValueError, SQLAlchemyError) as exc:
                st.error(f"Rückgängig machen fehlgeschlagen: {exc}")
            else:
                st.session_state.pop("review_merge_undo_batch", None)
                st.session_state["_flash"] = "Schnellstapel rückgängig gemacht."
                st.rerun()
        return
    token_id = st.session_state.get("review_merge_undo")
    if not token_id:
        return
    st.success("Zusammenführung gespeichert. Änderungen können sofort vollständig rückgängig gemacht werden.")
    if st.button("Zusammenführung rückgängig", icon=":material/undo:", key="undo_review_merge", width="stretch"):
        try:
            undo_merge(token_id, actor_id=_actor())
        except (TypeError, ValueError, SQLAlchemyError) as exc:
            st.error(f"Rückgängig machen fehlgeschlagen: {exc}")
        else:
            st.session_state.pop("review_merge_undo", None)
            st.session_state["_flash"] = "Zusammenführung rückgängig gemacht."
            st.rerun()


def _return_review_link() -> tuple[str, str] | None:
    return_tab = st.query_params.get("return_tab")
    return_case = st.query_params.get("return_case")
    return (return_tab, return_case) if return_tab and return_case else None


def _render_return_review_link() -> None:
    target = _return_review_link()
    if target is None:
        return
    tab, case_id = target
    st.info(f"Nach dieser Prüfung zurück zu: {tab}")
    st.link_button(
        "Zur ursprünglichen Produktion zurück",
        url="?tab=" + quote(tab) + "&case=" + case_id,
        icon=":material/arrow_back:",
        width="content",
    )


def _navigate_back_after_review() -> None:
    target = _return_review_link()
    if target is None:
        return
    tab, case_id = target
    st.query_params["tab"] = tab
    st.query_params["case"] = case_id
    st.query_params.pop("return_tab", None)
    st.query_params.pop("return_case", None)


def _select_review_case(selector_key: str, case_id: str | None = None) -> None:
    selected = case_id if case_id is not None else st.session_state.get(selector_key)
    if selected:
        st.session_state[selector_key] = selected
        st.query_params["case"] = selected


def _quick_text_merge_panel(kind: str) -> None:
    if kind != "text":
        return
    with st.expander("Schnellstapel für eindeutige Textduplikate"):
        st.caption(
            "Nur gleicher Titel, vollständig gleiche Autor:innen und keine widersprüchlichen Felder. "
            "Der gesamte Stapel ist atomar und direkt rückgängig machbar."
        )
        if st.button("Sichere Textduplikate vorbereiten", key="prepare_quick_text_merges"):
            st.session_state["quick_text_merge_plans"] = quick_text_merge_cases(limit=30)
        plans = st.session_state.get("quick_text_merge_plans", [])
        if not plans:
            st.caption("Noch kein Schnellstapel vorbereitet.")
            return
        selected = st.multiselect(
            "Bestätigen und zusammenführen",
            list(range(len(plans))),
            default=list(range(len(plans))),
            format_func=lambda index: (
                f"{plans[index]['title']} · {', '.join(plans[index]['authors'])} · {plans[index]['duplicate_id'][:8]}"
            ),
            key="quick_text_merge_selection",
        )
        if st.button(
            f"{len(selected)} Textduplikate jetzt zusammenführen",
            type="primary",
            disabled=not selected,
            key="apply_quick_text_merges",
            width="stretch",
        ):
            try:
                tokens = approve_quick_text_merges([plans[index] for index in selected], actor_id=_actor())
            except (TypeError, ValueError, SQLAlchemyError) as exc:
                st.error(f"Schnellstapel fehlgeschlagen: {exc}")
            else:
                st.session_state.pop("quick_text_merge_plans", None)
                st.session_state["review_merge_undo_batch"] = tokens
                st.session_state["_flash"] = f"{len(tokens)} Textduplikate zusammengeführt."
                st.rerun()


def _queue_filters(kind: str) -> tuple[str, str, int, int, bool]:
    with st.expander("Suche und Verlauf"):
        status = st.selectbox(
            "Status",
            ["pending", "approved", "rejected"],
            format_func=REVIEW_STATUS_LABELS.__getitem__,
        )
        query = st.text_input("Prüffälle suchen (Name, Titel, Grund oder Fall-UUID)", type="search", live="500ms")
        total = sum(count_cases(status=status, kind=None if kind == "all" else kind).values())
        page = st.number_input("Seite", min_value=1, value=1, step=1) if total > 200 else 1
        mergeable_only = st.toggle(
            "Nur genehmigungsfähige Produktionen",
            value=st.query_params.get("mergeable") == "1",
            key=f"mergeable_{kind}_{status}",
            disabled=kind != "production" or status != "pending",
        )
        if mergeable_only:
            st.query_params["mergeable"] = "1"
        else:
            st.query_params.pop("mergeable", None)
    return status, query, page, total, mergeable_only


def render_review_queue(kind: str | None = None) -> None:  # ruff: ignore[complex-structure]
    """Render the same review workflow for every entity type and its management page."""
    _review_undo_banner()
    _render_return_review_link()
    _quick_text_merge_panel(kind or st.session_state.get("review_kind", "all"))
    st.caption("Vorschläge sind Hinweise, keine automatischen Entscheidungen. Namen allein beweisen keine Identität.")
    kind = kind or st.selectbox(
        "Typ filtern",
        ["all", *KINDS],
        format_func=lambda k: "Alle Typen" if k == "all" else KINDS[k],
        key="review_kind",
    )
    status, query, page, total, mergeable_only = _queue_filters(kind)
    cases = (
        list_mergeable_cases(kind="production", query=query)
        if mergeable_only
        else list_cases(
            status=status,
            kind=None if kind == "all" else kind,
            query=query,
            offset=(page - 1) * 200,
        )
    )
    if not cases:
        st.info("Keine Prüffälle für diesen Filter.")
        return
    by_id = {case["id"]: case for case in cases}
    st.caption(
        (
            f"{len(cases)} genehmigungsfähige Produktionsfälle (maximal 200)"
            if mergeable_only
            else f"{total} {REVIEW_STATUS_LABELS[status].lower()}"
        )
        + " · Nach dem Speichern folgt der nächste Fall. Abhängige Personen zuerst prüfen."
    )
    case_labels = _unique(
        {
            key: f"{KINDS[case['entity_type']]} · "
            f"{case['incoming'].get('name') or case['incoming'].get('title') or case['reason']}"
            for key, case in by_id.items()
        }
    )
    case_ids = list(by_id)
    selector_key = f"review_case_{kind}_{status}"
    requested_case = st.query_params.get("case")
    if requested_case in case_ids and st.session_state.get(selector_key) != requested_case:
        st.session_state[selector_key] = requested_case
    selector, previous, following = st.columns([5, 2, 2], vertical_alignment="bottom")
    case_id = selector.selectbox(
        "Prüffall auswählen",
        case_ids,
        format_func=case_labels.__getitem__,
        key=selector_key,
        on_change=_select_review_case,
        args=(selector_key,),
    )
    if case_id is None:
        return
    if st.query_params.get("case") != case_id:
        st.query_params["case"] = case_id
    position = case_ids.index(case_id)
    previous.button(
        "Zurück",
        icon=":material/arrow_back:",
        disabled=position == 0,
        on_click=_select_review_case,
        args=(selector_key, case_ids[max(position - 1, 0)]),
        key=f"review_previous_{kind}_{status}",
        width="stretch",
    )
    following.button(
        "Nächster",
        icon=":material/arrow_forward:",
        disabled=position == len(case_ids) - 1,
        on_click=_select_review_case,
        args=(selector_key, case_ids[min(position + 1, len(case_ids) - 1)]),
        key=f"review_next_{kind}_{status}",
        width="stretch",
    )
    if total > 200:
        st.caption("Weitere Prüffälle über Suche und Verlauf → Seite auswählen.")
    case = by_id[case_id]
    if case["reason"] != "Several works share this title; select a text.":
        st.write(case["reason"])
    if status == "pending":
        if case["operation"] == OPERATION:
            _conflict_case(case_id)
        elif case["operation"] == EASY_EDIT:
            _easy_edit_case(case)
        else:
            with st.spinner("Vergleich wird geladen …"):
                _pending_case(case)
    else:
        st.json(case)
        if status == "rejected":
            note = st.text_input("Begründung für erneute Prüfung")
            if st.button("Erneut öffnen", disabled=not note.strip()):
                decide_case(case_id, status="pending", actor_id=_actor(), note=note)
                st.rerun()


IMPORT_TAB = "Theater-JSON hochladen"
MAPPING_TAB = "Theatertexte: Theater zuordnen"


@st.fragment(run_every=3)
def _review_progress(processing: int) -> None:
    current = sum(count_cases(status="processing").values())
    if current != processing:
        st.rerun()
    st.info(f"{current} Entscheidung(en) warten auf den Hintergrund-Worker oder werden gerade verarbeitet.")


def _reconciliation_tab_name(label: str) -> str:
    return label.split(" (", maxsplit=1)[0]


def _sync_reconciliation_tab_url() -> None:
    selected = st.session_state.get("reconciliation_tab")
    if not selected:
        return
    name = _reconciliation_tab_name(selected)
    if name == KINDS["production"]:
        st.query_params.pop("tab", None)
    else:
        st.query_params["tab"] = name
    st.session_state["_reconciliation_tab_url"] = st.query_params.get("tab")


def _render_tabs() -> None:
    counts = count_cases()
    processing = sum(count_cases(status="processing").values())
    if processing:
        _review_progress(processing)
    kinds = ["production", "person", "text", "organization", "award"]
    other_tabs = {
        "Easy Edit": _easy_edit_tab,
        MAPPING_TAB: render_theatertexte_mapping,
        IMPORT_TAB: _import_tab,
        "Duplikate suchen / melden": _duplicates_tab,
        "Erwähnungen in Beschreibungen": render_mentions,
    }
    labels = [
        *[f"{KINDS[kind]} ({counts.get(kind, 0)})" for kind in kinds],
        *other_tabs,
    ]
    st.caption(f"{sum(counts.values())} insgesamt offen · Jeder Typ zeigt seine gesamte Prüfwarteschlange.")
    key = "reconciliation_tab"
    url_tab = st.query_params.get("tab")
    previous_url_tab = st.session_state.get("_reconciliation_tab_url")
    requested = (
        url_tab
        if url_tab and url_tab != previous_url_tab
        else _reconciliation_tab_name(st.session_state.get(key, labels[0]))
    )
    selected = next((label for label in labels if _reconciliation_tab_name(label) == requested), labels[0])
    if st.session_state.pop("show_import_tab", False):
        selected = IMPORT_TAB
    elif selected not in labels:
        selected = next((label for label in labels if label.split(" (")[0] == selected.split(" (")[0]), labels[0])
    if st.session_state.get(key) != selected:
        st.session_state[key] = selected
    _sync_reconciliation_tab_url()
    for index, tab in enumerate(st.tabs(labels, key=key, on_change=_sync_reconciliation_tab_url)):
        if tab.open:
            with tab:
                if index < len(kinds):
                    render_review_queue(kinds[index])
                else:
                    other_tabs[labels[index]]()


def render() -> None:
    """Render the review desk and surface validation/database failures explicitly."""
    st.title("Datenabgleich & Duplikate")
    st.write("Import prüfen, bestehende Daten ergänzen und Duplikate kontrolliert zusammenführen.")
    try:
        _render_tabs()
    except (ValueError, KeyError, TypeError, SQLAlchemyError, ProcrastinateException) as exc:
        st.error(f"Datenabgleich fehlgeschlagen: {exc}")


if __name__ == "__main__":
    render()
