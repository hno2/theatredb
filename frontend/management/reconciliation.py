"""German review desk: theatre uploads, production conflicts and manually submitted duplicates."""

import datetime as dt
import json
import re
from urllib.parse import urlsplit

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from backend.config import (
    CONFLICT_CHOICE_LABELS,
    ENTITY_MODELS,
    FIELD_STATUS,
    IMPORT_RESULT_LABELS,
    PEOPLE_STATUS,
    REVIEW_STATUS_LABELS,
)
from backend.config import ENTITY_LABELS as KINDS
from backend.config import ROLE_LABELS as ROLES
from backend.config import SCRAPE_FRESHNESS as FRESHNESS
from backend.config import SCRAPE_SCOPES as SCOPES
from backend.data_quality import public_summary, season_label
from backend.entity_management import list_entities
from backend.import_status import FIELDS, scrape_overview, theatre_status
from backend.models import EntityType, Organization
from backend.orif import as_staged
from backend.production_import import (
    OPERATION,
    ingest_records,
    production_review,
    reject_production_case,
    resolve_production_case,
)
from backend.reconciliation import (
    approve_case,
    count_cases,
    decide_case,
    discover_duplicates,
    list_cases,
    preview_case,
    queue_duplicate,
    search_entities,
    split_all_credit_cases,
    split_credit_case,
)
from frontend.management.merge import FIELD_LABELS
from frontend.management.merge import format_value as _format
from frontend.management.merge import styled as _styled
from frontend.management.uifactory import _actor_id, _build_fields, _render_field
from frontend.views.helpers import theatre_city, theatre_label
from frontend.views.organization import load_organization_profile, render_quality_summary, render_web_link

NEW_PRODUCTION = "__new__"


@st.cache_data(ttl=30)
def _theatre_names() -> dict[str, str]:
    return {str(org.id): theatre_label(org.name, org.address_locality) for org in list_entities(Organization)}


def _label(record: dict) -> str:
    name = record.get("name") or record.get("title") or "Ohne Titel"
    details = [
        theatre_city(name, record.get("address_locality"))
        or (_format("premiere", record["premiere"], record.get("premiere_precision")) if record.get("premiere") else "")
        or record.get("born")
        or ""
    ]
    if record.get("organization_id"):
        details.append(_theatre_names().get(record["organization_id"], ""))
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


def _import_tab() -> None:
    st.write(
        "Theater wählen und JSON hochladen. Gleiche Produktionen dieses Theaters werden automatisch ergänzt, "
        "neue Produktionen angelegt. Unterschiedliche bekannte Premierenjahre bleiben getrennt. "
        "Nur echte Widersprüche landen im Reiter **Produktionen**."
    )
    theatres = sorted(list_entities(Organization), key=lambda org: org.name.casefold())
    if not theatres:
        st.info("Noch kein Theater vorhanden. Bitte zuerst unter Verwaltung → Organisationen anlegen.")
        return
    by_id = {str(org.id): org for org in theatres}
    theatre_labels = _unique({key: theatre_label(org.name, org.address_locality) for key, org in by_id.items()})
    theatre = st.selectbox(
        "Theater",
        list(by_id),
        index=None,
        placeholder="Theater suchen und wählen",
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


def _people_table(review: dict) -> None:
    if not review["people"]:
        st.caption("Keine Beteiligten im Upload.")
        return
    frame = pd.DataFrame(
        [
            {
                "Person": row["name"],
                "Funktion": ROLES.get(row["role"], row["role"] or "—"),
                "Figur": row["character"] or "",
                "Ergebnis": PEOPLE_STATUS[row["status"]],
            }
            for row in review["people"]
        ]
    )
    st.dataframe(_styled(frame, [row["status"] for row in review["people"]]), hide_index=True, width="stretch")
    st.caption("Personen werden über Name, Quelle und Theater wiedererkannt - es entstehen keine Dubletten.")


def _conflict_choices(review: dict) -> dict[str, str]:
    choices = {}
    rows = {row["field"]: row for row in review["fields"]}
    directors = {
        "existing": ", ".join(p["name"] for p in review["people"] if p["role"] == "director" and p["status"] == "kept"),
        "incoming": ", ".join(p["name"] for p in review["people"] if p["role"] == "director" and p["status"] != "kept"),
    }
    for field in review["conflicts"]:
        if field == "director":
            label, values = "Regie", directors
        else:
            row = rows[field]
            label = row["label"]
            values = {
                "existing": _format(field, row["existing"], row.get("existing_precision")),
                "incoming": _format(field, row["incoming"], row.get("incoming_precision")),
            }
        with st.container(border=True):
            st.markdown(f"**⚠️ {label}**")
            left, right = st.columns(2)
            left.caption("Bestand")
            left.write(values["existing"])
            right.caption("Upload")
            right.write(values["incoming"])
            choices[field] = st.radio(
                f"Welcher Wert gilt für {label}?",
                ["existing", "incoming"],
                format_func=CONFLICT_CHOICE_LABELS.__getitem__,
                horizontal=True,
                key=f"choice_{review['case_id']}_{review['target']['id']}_{field}",
            )
    return choices


def _header(review: dict) -> None:
    left, right = st.columns(2)
    with left.container(border=True):
        st.caption("BESTAND (Datenbank)")
        if review["target"]:
            st.markdown(f"#### {review['target']['label']}")
            sources = review["target"]["sources"]
            st.write("Quellen: " + (", ".join(s["source"] for s in sources) if sources else "keine"))
            for source in sources:
                render_web_link(source["source"], source["url"])
        else:
            st.markdown("#### 🆕 Neue Produktion")
            st.write(f"Wird bei {review['theatre']} angelegt.")
    with right.container(border=True):
        st.caption("UPLOAD")
        st.markdown(f"#### {review['incoming_label']}")
        stand = (
            dt.date.fromisoformat(review["captured_at"]).strftime("%d.%m.%Y") if review["captured_at"] else "unbekannt"
        )
        st.write(f"Quelle: {review['source']['name']} · Stand {stand}")
        render_web_link("Quelle öffnen", review["source"]["url"])


def _conflict_case(case_id: str) -> None:
    suggested = production_review(case_id)
    candidates = {row["id"]: row for row in suggested["candidates"]}
    options = [*candidates, NEW_PRODUCTION]
    default = suggested["target"]["id"] if suggested["target"] else NEW_PRODUCTION
    target_labels = _unique(
        {
            **{key: f"{row['label']}  ({row['similarity']:.0%} ähnlich)" for key, row in candidates.items()},
            NEW_PRODUCTION: "🆕 Keine davon - als neue Produktion anlegen",
        }
    )
    choice = st.selectbox(
        "Vergleichen mit (nur Produktionen desselben Theaters; tippen zum Suchen)",
        options,
        index=options.index(default),
        format_func=target_labels.__getitem__,
        key=f"conflict_target_{case_id}",
    )
    create = choice == NEW_PRODUCTION
    review = (
        suggested
        if choice == default
        else production_review(case_id, target_id=None if create else choice, create=create)
    )
    _header(review)
    st.subheader("Felder")
    _field_table(review)
    editing = st.session_state.get(f"editing_{case_id}", False)
    choices = _conflict_choices(review) if review["target"] and editing else {}
    st.subheader("Beteiligte")
    _people_table(review)
    overrides = _production_edits(review, choices) if editing else {}
    revision_key = f"conflict_revision_{case_id}_{choice}"
    shown_revision = st.session_state.get(revision_key, review["revision"])
    st.session_state[revision_key] = review["revision"]
    left_col, right_col, edit_col = st.columns(3)
    use_left = left_col.button("Links übernehmen", disabled=create, width="stretch", key=f"left_{case_id}")
    save = right_col.button(
        "Änderungen speichern" if editing else "Rechts übernehmen",
        type="primary",
        width="stretch",
        key=f"resolve_{case_id}",
    )
    if edit_col.button("Bearbeiten", width="stretch", key=f"edit_{case_id}"):
        st.session_state[f"editing_{case_id}"] = not editing
        st.rerun()
    st.caption("Links: bekannte Werte behalten. Rechts: Upload-Werte übernehmen. Lücken und Listen werden ergänzt.")
    add_anyway = st.button(
        "Upload trotzdem hinzufügen",
        width="stretch",
        key=f"add_anyway_{case_id}",
        disabled=create,
        help="Upload als eigene Produktion anlegen und den bestehenden Datensatz unverändert behalten.",
    )
    if save or use_left or add_anyway:
        if not add_anyway and (not editing or use_left):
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
                overrides=overrides if editing and not use_left and not add_anyway else {},
            )
        except ValueError as exc:
            if "Data changed" not in str(exc):
                raise
            st.error("Daten wurden zwischenzeitlich geändert. Der Vergleich ist aktualisiert - bitte erneut prüfen.")
        else:
            st.session_state["_flash"] = f"Gespeichert: {review['incoming_label']}"
            st.session_state.pop("conflict_case", None)
            st.rerun()
    if st.button("Upload verwerfen", key=f"reject_{case_id}"):
        reject_production_case(case_id, actor_id=_actor())
        st.session_state["_flash"] = f"Verworfen: {review['incoming_label']}"
        st.session_state.pop("conflict_case", None)
        st.rerun()


def _production_edits(review: dict, choices: dict[str, str]) -> dict:
    preview = {
        "case": {"id": review["case_id"], "entity_type": "production"},
        "revision": review["revision"],
        "current": {row["field"]: row["existing"] for row in review["fields"]},
        "fields": [
            {
                "field": row["field"],
                "value": row["existing"] if choices.get(row["field"]) == "existing" else row["incoming"],
            }
            for row in review["fields"]
        ],
    }
    return _review_edits(preview, list(choices))


def _duplicates_tab() -> None:
    kind = st.selectbox(
        "Bereich",
        ["person", "organization", "text", "production", "award"],
        format_func=KINDS.__getitem__,
        key="duplicate_kind",
    )
    query = st.text_input("Name, Titel oder UUID suchen", key="duplicate_query", type="search", live="500ms")
    _duplicate_pairs(kind, query, search_entities(kind, query))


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
    right_records = search_entities(kind, right_query) if right_query else records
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
    if st.button("Ähnliche Datensätze suchen"):
        st.session_state.duplicate_results = (kind, query, discover_duplicates(kind, query, limit=30))
    saved = st.session_state.get("duplicate_results")
    if saved and saved[:2] == (kind, query):
        if not saved[2]:
            st.info("Keine Vorschläge im untersuchten Ausschnitt.")
        for pair in saved[2]:
            candidate = pair["right"]
            with st.expander(f"{_label(pair['left'])} ↔ {candidate['label']}"):
                st.write(f"Titel-/Namensähnlichkeit: {candidate['similarity']:.0%}")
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
                    )
                    st.success(f"Prüffall {case.id} gespeichert.")
                    st.rerun()


def _select_target(case: dict, initial: dict) -> str | None:
    if case["operation"] == "merge":
        return initial["target_id"]
    with st.expander("Anderen Datensatz suchen"):
        query = st.text_input(
            "Name, Titel oder UUID",
            key=f"target_query_{case['id']}",
            type="search",
            live="500ms",
        )
    options = {c["id"]: c["record"] for c in initial["candidates"]}
    if initial["target_state"]:
        record = initial["target_state"]["record"]
        options[record["id"]] = record
    if query:
        options.update({row["id"]: row for row in search_entities(case["entity_type"], query)})
    labels = _unique(
        {
            "choose": "Bitte wählen",
            **(
                {"new": "Neuen Datensatz anlegen (nur nach Zustimmung)"}
                if case["operation"] != "text_lineage" and not case["context"].get("pending_derived")
                else {}
            ),
            **{key: _label(row) for key, row in options.items()},
        }
    )
    choice = st.selectbox(
        "Ziel auswählen",
        list(labels),
        format_func=labels.__getitem__,
        index=list(labels).index(initial["target_id"])
        if initial["target_id"] in labels
        else list(labels).index(next(iter(options)))
        if options
        else 0,
        key=f"target_{case['id']}",
    )
    return choice


def _review_header(case: dict, preview: dict) -> None:
    left, right = st.columns(2)
    for column, side, record in (
        (left, "left", preview["current"]),
        (right, "right", preview["incoming"]),
    ):
        with column.container(border=True):
            st.caption("LINKS · Bestand" if side == "left" else "RECHTS · Duplikat / Quelle")
            st.subheader(_label(record) if record else "Neuer Datensatz")
            for source in preview["sources"][side]:
                render_web_link(source["name"], source["url"])
            if not preview["sources"][side]:
                st.caption("Keine Quelle hinterlegt.")
            credits = preview["text_credits"] if side == "left" else preview["duplicate_text_credits"]
            if side == "right" and case["entity_type"] == "text" and not credits:
                credits = {role: case["incoming"].get(f"{role}s", []) for role in ("author", "translator", "adapter")}
            for role, names in credits.items():
                if names:
                    st.caption(f"{ROLES.get(role, role)}: {', '.join(names)}")
    if preview.get("credit_target"):
        st.info(
            f"Person für Credit wählen: {_label(preview['credit_target'])}. Andere Namensvetter bleiben unverändert."
        )


def _comparison(case: dict, preview: dict, target_id: str | None) -> list[str]:
    case_id = case["id"]
    _review_header(case, preview)
    if preview["blocked"]:
        st.warning("Noch nicht genehmigbar: " + " · ".join(preview["blocked"]))
        st.caption("Abhängige Prüffälle zuerst bearbeiten. Fehlende Angaben gelten nicht als Widerspruch.")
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
    if case["entity_type"] == "text":
        for role in ("author", "translator", "composer", "lyricist", "adapter", "editor"):
            current = preview["text_credits"].get(role, [])
            incoming = preview["duplicate_text_credits"].get(role, case["incoming"].get(f"{role}s", []))
            if incoming and set(current) != set(incoming):
                compared.append(
                    {"Feld": ROLES.get(role, role), "Links": _format(role, current), "Rechts": _format(role, incoming)}
                )
                statuses.append("conflict" if current else "new")
        st.caption("Credits und Fassungen werden mitgeprüft; bestehende Credits werden nicht gelöscht.")
    if compared:
        frame = pd.DataFrame(compared)
        st.dataframe(_styled(frame, statuses), hide_index=True, width="stretch", alt="Feldvergleich links und rechts")
    selected = [row["field"] for row in rows if row["selected"]]
    if st.session_state.get(f"editing_{case_id}"):
        selected = [
            row["field"]
            for row in rows
            if st.checkbox(
                f"{FIELD_LABELS.get(row['field'], row['field'])}: rechts übernehmen",
                value=row["selected"],
                key=f"field_{case_id}_{target_id}_{row['field']}_{preview['revision']}",
            )
        ]
    if not preview["fields"]:
        st.info("Keine Feldänderungen. Quellzuordnung und neue, geprüfte Credits können trotzdem übernommen werden.")
    with st.expander("Vollständige Quelldaten und Credits"):
        st.json({"Daten": preview["incoming"], "Kontext": case["context"]})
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
) -> None:
    case = preview["case"]
    editing = st.session_state.get(f"editing_{case_id}", False)
    overrides = _review_edits(preview, selected) if editing else {}
    confirmed = True
    if case["operation"] == "merge":
        confirmed = st.checkbox(
            "Identität geprüft; Zusammenführung und Löschen des Duplikats bestätigen",
            key=f"confirm_{case_id}_{target_choice}_{preview['revision']}",
        )
    if target_choice == "new":
        st.info("Neuanlage übernimmt alle Quelldaten. Feldhäkchen gelten nur für Updates / Zusammenführungen.")
    allowed = (
        confirmed
        and target_choice not in {None, "choose"}
        and not preview["blocked"]
        and len(assessment_choices) == len(preview.get("assessment_conflicts", []))
    )
    left, right, edit = st.columns(3)
    use_left = left.button(
        "Links übernehmen", disabled=not allowed or target_choice == "new", width="stretch", key=f"left_{case_id}"
    )
    use_right = right.button(
        "Änderungen speichern" if editing else "Rechts übernehmen",
        type="primary",
        disabled=not allowed,
        width="stretch",
        key=f"right_{case_id}",
    )
    if edit.button("Bearbeiten", width="stretch", key=f"edit_{case_id}"):
        st.session_state[f"editing_{case_id}"] = not editing
        st.rerun()
    if use_left or use_right:
        entity_id = _save_review(preview, target_choice, selected, assessment_choices, overrides, use_left, editing)
        load_organization_profile.clear()
        st.session_state["_flash"] = f"Gespeichert: {entity_id}"
        st.rerun()
    st.caption(
        "Links behält den Bestand, rechts übernimmt den Vorschlag. Bearbeiten erlaubt eigene Feldwerte. "
        "Listen und bestehende Verknüpfungen bleiben erhalten."
    )
    if st.button(
        "Getrennt lassen" if case["operation"] == "merge" else "Vorschlag verwerfen", key=f"discard_{case_id}"
    ):
        decide_case(case_id, status="rejected", actor_id=_actor(), note="Vorschlag manuell verworfen.")
        st.rerun()


def _review_edits(preview: dict, selected: list[str]) -> dict:
    case_id = preview["case"]["id"]
    custom = st.multiselect(
        "Werte selbst bearbeiten",
        [row["field"] for row in preview["fields"]],
        format_func=lambda name: FIELD_LABELS.get(name, name),
        key=f"custom_{case_id}_{preview['revision']}",
    )
    defaults = {
        **preview["current"],
        **{row["field"]: row["value"] for row in preview["fields"] if row["field"] in selected},
    }
    for row in preview["fields"]:
        if row["field"] in selected and "precision" in row:
            defaults[f"{row['field']}_precision"] = row["precision"]
    return {
        field.name: _render_field(field, defaults, form_key=f"review_edit_{case_id}_{preview['revision']}", errors={})
        for field in _build_fields(
            ENTITY_MODELS[EntityType(preview["case"]["entity_type"])],
            field_overrides={name: {"label": FIELD_LABELS.get(name, name)} for name in custom},
        )
        if field.name in custom
    }


def _save_review(
    preview: dict,
    target_choice: str | None,
    selected: list[str],
    assessment_choices: dict[str, str],
    overrides: dict,
    use_left: bool,
    editing: bool,
) -> object:
    case_id = preview["case"]["id"]
    if not use_left and preview["case"]["operation"] == "merge" and not editing:
        preview = st.session_state[f"reverse_{case_id}_{preview['revision']}"]
        selected = [row["field"] for row in preview["fields"] if row["selected"]]
    fields = (
        selected
        if editing or use_left or preview["case"]["operation"] == "merge"
        else [row["field"] for row in preview["fields"]]
    )
    return approve_case(
        case_id,
        revision=preview["revision"],
        target_id=preview["target_id"],
        fields=fields,
        allow_create=target_choice == "new",
        actor_id=_actor(),
        note="Bearbeitete Werte geprüft." if editing else "Links übernommen." if use_left else "Rechts übernommen.",
        assessment_choices=assessment_choices,
        overrides=overrides,
    )


def _pending_case(case: dict) -> None:
    case_id = case["id"]
    initial = preview_case(case_id)
    target_choice = _select_target(case, initial)
    target_id = target_choice if target_choice not in {None, "choose", "new"} else None
    preview_key = f"preview_{case_id}_{target_id}"
    if st.button("Vergleich aktualisieren", key=f"refresh_{case_id}"):
        st.session_state.pop(preview_key, None)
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
    selected = _comparison(case, preview, target_id)
    assessment_choices = _assessment_choices(preview)
    _decision_buttons(case_id, preview, target_choice, selected, assessment_choices)


def render_review_queue(kind: str | None = None) -> None:
    """Render the same review workflow for every entity type and its management page."""
    st.caption("Vorschläge sind Hinweise, keine automatischen Entscheidungen. Namen allein beweisen keine Identität.")
    kind = kind or st.selectbox(
        "Typ filtern",
        ["all", *KINDS],
        format_func=lambda k: "Alle Typen" if k == "all" else KINDS[k],
        key="review_kind",
    )
    with st.expander("Suche und Verlauf"):
        status = st.selectbox(
            "Status",
            ["pending", "approved", "rejected"],
            format_func=REVIEW_STATUS_LABELS.__getitem__,
        )
        query = st.text_input("Prüffälle suchen (Name, Titel, Grund oder Fall-UUID)", type="search", live="500ms")
        total = sum(count_cases(status=status, kind=None if kind == "all" else kind).values())
        page = st.number_input("Seite", min_value=1, value=1, step=1) if total > 200 else 1
    cases = list_cases(
        status=status,
        kind=None if kind == "all" else kind,
        query=query,
        offset=(page - 1) * 200,
    )
    if not cases:
        st.info("Keine Prüffälle für diesen Filter.")
        return
    by_id = {case["id"]: case for case in cases}
    st.caption(
        f"{total} {REVIEW_STATUS_LABELS[status].lower()} · "
        "Nach dem Speichern folgt der nächste Fall. Abhängige Personen zuerst prüfen."
    )
    case_labels = _unique(
        {
            key: f"{KINDS[case['entity_type']]} · "
            f"{case['incoming'].get('name') or case['incoming'].get('title') or case['reason']}"
            for key, case in by_id.items()
        }
    )
    case_id = st.selectbox(
        "Prüffall",
        list(by_id),
        format_func=case_labels.__getitem__,
        key=f"review_case_{kind}_{status}",
    )
    if case_id is None:
        return
    case = by_id[case_id]
    st.write(case["reason"])
    if status == "pending":
        if case["operation"] == OPERATION:
            _conflict_case(case_id)
        else:
            _pending_case(case)
    else:
        st.json(case)
        if status == "rejected":
            note = st.text_input("Begründung für erneute Prüfung")
            if st.button("Erneut öffnen", disabled=not note.strip()):
                decide_case(case_id, status="pending", actor_id=_actor(), note=note)
                st.rerun()


IMPORT_TAB = "Theater-JSON hochladen"


def _render_tabs() -> None:
    counts = count_cases()
    kinds = ["production", "person", "text", "organization", "award"]
    labels = [*[f"{KINDS[kind]} ({counts.get(kind, 0)})" for kind in kinds], IMPORT_TAB, "Duplikate suchen / melden"]
    st.caption(f"{sum(counts.values())} insgesamt offen · Jeder Typ zeigt seine gesamte Prüfwarteschlange.")
    key = "reconciliation_tab"
    selected = st.session_state.get(key, labels[0])
    if st.session_state.pop("show_import_tab", False):
        selected = IMPORT_TAB
    elif selected not in labels:
        selected = next((label for label in labels if label.split(" (")[0] == selected.split(" (")[0]), labels[0])
    if st.session_state.get(key) != selected:
        st.session_state[key] = selected
    for index, tab in enumerate(st.tabs(labels, key=key, on_change="rerun")):
        if tab.open:
            with tab:
                if index < len(kinds):
                    render_review_queue(kinds[index])
                elif index == len(kinds):
                    _import_tab()
                else:
                    _duplicates_tab()


def render() -> None:
    """Render the review desk and surface validation/database failures explicitly."""
    st.title("Datenabgleich & Duplikate")
    st.write("Import prüfen, bestehende Daten ergänzen und Duplikate kontrolliert zusammenführen.")
    try:
        _render_tabs()
    except (ValueError, KeyError, TypeError, SQLAlchemyError) as exc:
        st.error(f"Datenabgleich fehlgeschlagen: {exc}")


if __name__ == "__main__":
    render()
