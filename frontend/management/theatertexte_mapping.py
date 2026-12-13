"""Fast admin review of source-scoped Theatertexte theatre groups."""

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from backend.models import EntityType
from backend.reconciliation import find_candidates, search_entities, stable_digest
from backend.theatertexte_mapping import apply_mappings, organization_groups
from backend.user_management import get_session
from frontend.auth import principal


@st.cache_data(ttl=30, max_entries=1)
def _groups() -> list[dict]:
    with get_session() as session:
        return organization_groups(session)


@st.cache_data(ttl=30, max_entries=256)
def _candidates(incoming: dict) -> list[dict]:
    return find_candidates(EntityType.ORGANIZATION, incoming)


def _refresh() -> None:
    _groups.clear()
    _candidates.clear()


def _label(record: dict) -> str:
    return f"{record['name']} · {record.get('address_locality') or 'Ort unbekannt'} · {record['id'][:8]}"


def organization_name_fields(key: str, name: str) -> dict | None:
    """Optionally capture the reviewed source name and its known period."""
    if not st.checkbox("Quellnamen als weiteren Theaternamen speichern", key=f"name_capture_{key}"):
        return None
    st.caption(f"Quellname: {name}. Zeitraum und Beleg nur eintragen, wenn bekannt.")
    kind = st.selectbox(
        "Namensart",
        ["historical", "alternative"],
        format_func={"historical": "Historischer Name", "alternative": "Alternativname / Abkürzung"}.__getitem__,
        key=f"name_kind_{key}",
    )
    start = st.text_input("Gültig ab", key=f"name_start_{key}", help="YYYY, YYYY-MM oder YYYY-MM-DD")
    end = st.text_input("Gültig bis", key=f"name_end_{key}", help="YYYY, YYYY-MM oder YYYY-MM-DD")
    evidence = st.text_input("Quelle / Beleg für den Namen oder Zeitraum", key=f"name_evidence_{key}")
    return {
        "kind": kind,
        "start_date": start.strip() or None,
        "end_date": end.strip() or None,
        "evidence": evidence.strip() or None,
    }


def _save(choices: list[dict], actor_id: str) -> None:
    try:
        with get_session() as session, st.spinner("Theatergruppen werden zugeordnet …"):
            count = apply_mappings(session, choices, actor_id=actor_id)
            session.commit()
    except (ValueError, TypeError, SQLAlchemyError) as exc:
        st.error(f"Zuordnung nicht gespeichert: {exc}")
        return
    _refresh()
    st.session_state["tt_mapping_notice"] = f"{len(choices)} Theatergruppen zugeordnet · {count} Prüffälle erledigt."
    st.rerun()


def _safe_matches(groups: list[dict], actor_id: str) -> None:
    safe = [group for group in groups if group["suggestion"]][:25]
    if not safe:
        return
    panel = st.expander(f"Sichere Vorschläge gesammelt übernehmen ({len(safe)})", expanded=True, on_change="rerun")
    if not panel.open:
        return
    with panel:
        st.caption("Nur gespeicherte Zuordnungen oder eindeutiger Name + Ort. Bis zu 25 Theater pro Schritt.")
        editor_key = "tt_mapping_exact_" + stable_digest(
            [[group["key"], group["revision"], group["suggestion"]] for group in safe]
        )
        edited = st.data_editor(
            [
                {
                    "Übernehmen": True,
                    "Quelltheater": group["incoming"]["name"],
                    "Ort": group["incoming"].get("address_locality") or "",
                    "Bestehendes Theater": _label(group["suggestion"]),
                    "Produktionen": group["performance_count"],
                    "Beleg": group["reason"],
                }
                for group in safe
            ],
            disabled=["Quelltheater", "Ort", "Bestehendes Theater", "Produktionen", "Beleg"],
            hide_index=True,
            key=editor_key,
            alt="Eindeutige Theatertexte-Zuordnungen zur gemeinsamen Bestätigung",
        )
        choices = [
            {"key": group["key"], "revision": group["revision"], "target": group["suggestion"]}
            for group, row in zip(safe, edited, strict=True)
            if row["Übernehmen"]
        ]
        if st.button(
            f"Sichere Auswahl übernehmen ({len(choices)} Theater)",
            disabled=not choices,
            key="tt_mapping_apply_safe",
        ):
            _save(choices, actor_id)


def render() -> None:
    """Map source theatres and optionally record reviewed names."""
    user = principal()
    if user is None or not user.is_admin:
        st.error("Nur Administratoren dürfen Theatertexte-Zuordnungen bearbeiten.")
        return
    st.subheader("Theatertexte: Theater zuordnen")
    st.caption(
        "Einmal je Quellname und Ort entscheiden; gilt für alle offenen Aufführungen und künftige Importe. "
        "Theaterdaten werden nicht überschrieben; weitere Namen können ausdrücklich ergänzt werden. "
        "Personen und Produktionen bleiben separat in Prüfung."
    )
    if notice := st.session_state.pop("tt_mapping_notice", None):
        st.success(notice)
    st.button("Vorschläge aktualisieren", icon=":material/refresh:", on_click=_refresh, key="tt_mapping_refresh")
    groups = _groups()
    if not groups:
        st.info("Keine offenen Theatertexte-Theaterzuordnungen. Kein Reset oder Reimport nötig.")
        return
    st.caption(
        f"{len(groups)} Theatergruppen · {sum(group['performance_count'] for group in groups)} offene Produktionen"
    )
    _safe_matches(groups, str(user.id))
    by_key = {group["key"]: group for group in groups}
    key = st.selectbox(
        "Quelltheater (größte Gruppen zuerst)",
        list(by_key),
        format_func=lambda value: (
            f"{by_key[value]['incoming']['name']} · "
            f"{by_key[value]['incoming'].get('address_locality') or 'Ort unbekannt'} · "
            f"{by_key[value]['performance_count']} Produktionen"
        ),
        key="tt_mapping_group",
    )
    group = by_key[key]
    for index, url in enumerate(group["evidence_urls"]):
        st.link_button(f"Quellbeleg {index + 1}", url)
    query = st.text_input(
        "Bestehendes Theater suchen (Name, Ort oder UUID)",
        key=f"tt_mapping_search_{key}",
        type="search",
        live="500ms",
    )
    candidates = _candidates(group["incoming"])
    options = {candidate["id"]: candidate["record"] for candidate in candidates}
    suggestion = group["suggestion"]
    if suggestion:
        options[suggestion["id"]] = suggestion
    if query:
        options.update({record["id"]: record for record in search_entities(EntityType.ORGANIZATION, query)})
    default = list(options).index(suggestion["id"]) if suggestion else None
    target_id = st.selectbox(
        "Zuordnen zu",
        list(options),
        index=default,
        format_func=lambda value: _label(options[value]),
        placeholder="Theater auswählen; unsichere Treffer werden nicht vorausgewählt",
        key=f"tt_mapping_target_{key}_{group['revision']}",
    )
    conflicts = next((candidate["conflicts"] for candidate in candidates if candidate["id"] == target_id), [])
    if conflicts:
        st.warning("Abweichende Angaben: " + " · ".join(conflicts))
    name = organization_name_fields(f"tt_{key}", group["incoming"]["name"]) if target_id is not None else None
    if (
        st.button("Gruppe zuordnen und weiter", type="primary", disabled=target_id is None, key="tt_mapping_apply")
        and target_id is not None
    ):
        _save(
            [{"key": key, "revision": group["revision"], "target": options[target_id], "organization_name": name}],
            str(user.id),
        )
