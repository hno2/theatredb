"""Season programme and ensemble editor for a selected theatre."""

from datetime import date
from uuid import UUID

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import col, func, select

from backend import config
from backend.data_quality import season_label
from backend.date_precision import DatePrecision, format_date
from backend.models import Organization, Person, Production, SeasonPerson, SeasonProduction
from backend.seasons import (
    add_matching_premieres,
    create_season,
    matching_premieres,
    remove_entry,
    save_person,
    save_production,
    search_people,
    search_productions,
    season_entries,
    season_years,
)
from backend.user_management import get_session
from frontend.management.uifactory import _actor_id
from frontend.views.helpers import entity_link
from frontend.views.organization import load_organization_profile


def current_season_count(organization_id: UUID) -> int:
    """Count explicitly recorded productions in the configured current season."""
    with get_session() as session:
        return session.exec(
            select(func.count())
            .select_from(SeasonProduction)
            .where(
                SeasonProduction.organization_id == organization_id,
                SeasonProduction.season_start_year == config.CURRENT_SEASON_START_YEAR,
            )
        ).one()


def _done() -> None:
    load_organization_profile.clear()
    st.session_state["_flash"] = "Spielzeit gespeichert."
    st.rerun()


def _remove(model: type[SeasonPerson | SeasonProduction], row: dict, organization_id: UUID) -> None:
    confirmed = st.checkbox("Eintrag entfernen bestätigen", key=f"season_confirm_{row['id']}")
    if st.button("Aus Spielzeit entfernen", key=f"season_remove_{row['id']}", disabled=not confirmed):
        try:
            with get_session() as session:
                remove_entry(session, model, UUID(row["id"]), organization_id=organization_id, actor_id=_actor_id())
                session.commit()
        except (ValueError, PermissionError, SQLAlchemyError) as exc:
            st.error(f"Eintrag konnte nicht entfernt werden: {exc}")
            return
        _done()


def _person_editor(organization_id: UUID, year: int, entries: list[dict]) -> None:
    query = st.text_input("Person suchen", key=f"season_person_search_{organization_id}_{year}")
    with get_session() as session:
        found = search_people(session, query)
        previous = session.exec(
            select(Person)
            .join(SeasonPerson, col(SeasonPerson.person_id) == col(Person.id))
            .where(SeasonPerson.organization_id == organization_id, SeasonPerson.season_start_year == year - 1)
            .order_by(col(Person.name), col(Person.id))
            .limit(50)
        ).all()
    options = {row["person_id"]: f"{row['name']} [{row['person_id'][:8]}]" for row in entries}
    options.update({str(person.id): f"{person.name} · letzte Spielzeit [{str(person.id)[:8]}]" for person in previous})
    options.update({str(person.id): f"{person.name} [{str(person.id)[:8]}]" for person in found})
    if len(query.strip()) >= 2:
        st.caption("Bis zu 50 Suchtreffer; bereits erfasste Personen bleiben auswählbar.")
    selected = st.selectbox(
        "Person auswählen",
        list(options),
        index=None,
        format_func=lambda value: options[value],
        key=f"season_person_pick_{organization_id}_{year}",
    )
    if not selected:
        return
    entry = next((row for row in entries if row["person_id"] == selected), None)
    with st.form(f"season_person_form_{organization_id}_{year}_{selected}"):
        ensemble = st.checkbox("Ensemble", value=entry["ensemble"] if entry else True)
        functions = st.text_area(
            "Weitere Funktionen am Haus (eine pro Zeile)",
            value="\n".join(entry["functions"]) if entry else "",
            help="Zum Beispiel Intendanz oder Dramaturgie. Rollen in Produktionen bleiben bei der Produktion.",
        )
        if st.form_submit_button("Person speichern"):
            try:
                with get_session() as session:
                    save_person(
                        session,
                        organization_id,
                        UUID(selected),
                        year,
                        ensemble=ensemble,
                        functions=functions.splitlines(),
                        actor_id=_actor_id(),
                    )
                    session.commit()
            except (ValueError, PermissionError, SQLAlchemyError) as exc:
                st.error(f"Person konnte nicht gespeichert werden: {exc}")
            else:
                _done()
    if entry:
        _remove(SeasonPerson, entry, organization_id)


def _production_editor(organization_id: UUID, year: int, entries: list[dict], candidates: list[Production]) -> None:
    st.markdown("#### Produktion oder Wiederaufnahme hinzufügen / bearbeiten")
    st.caption("Produktion suchen und auswählen, dann unter Art „Wiederaufnahme“ wählen und speichern.")
    query = st.text_input("Produktion suchen", key=f"season_production_search_{organization_id}_{year}")
    with get_session() as session:
        found = search_productions(session, query)
        suggested = session.exec(
            select(Production, Organization.name)
            .join(Organization, col(Organization.id) == col(Production.organization_id))
            .where(Production.organization_id == organization_id)
            .order_by(col(Production.premiere).desc().nulls_last(), col(Production.name), col(Production.id))
            .limit(50)
        ).all()
    options = {
        row["production_id"]: f"{row['name']} · {row['theatre'] or 'Theater unbekannt'} "
        f"· {(row['premiere'] or 'Jahr unbekannt')[:4]} [{row['production_id'][:8]}]"
        for row in entries
    }
    options.update(
        {
            str(production.id): f"{production.name} · {theatre or 'Theater unbekannt'} "
            f"· {production.premiere.year if production.premiere else 'Jahr unbekannt'} [{str(production.id)[:8]}]"
            for production, theatre in [*((production, None) for production in candidates), *suggested, *found]
        }
    )
    if len(query.strip()) >= 2:
        st.caption("Bis zu 50 Suchtreffer, auch Koproduktionen anderer Häuser.")
    else:
        st.caption("Vorschläge: bis zu 50 Produktionen dieses Hauses. Weitere Produktionen über die Suche finden.")
    selected = st.selectbox(
        "Produktion auswählen",
        list(options),
        index=None,
        format_func=lambda value: options[value],
        key=f"season_production_pick_{organization_id}_{year}",
    )
    if not selected:
        return
    entry = next((row for row in entries if row["production_id"] == selected), None)
    with st.form(f"season_production_form_{organization_id}_{year}_{selected}"):
        kind = st.selectbox(
            "Art",
            ["premiere", "revival"],
            index=1 if entry and entry["kind"] == "revival" else 0,
            format_func=lambda value: {"premiere": "Premiere", "revival": "Wiederaufnahme"}[value],
        )
        day = st.date_input(
            "Datum in dieser Spielzeit (optional)",
            value=date.fromisoformat(entry["date"]) if entry and entry["date"] else None,
            min_value=date(1000, 1, 1),
            max_value=date(9999, 12, 31),
            format="DD.MM.YYYY",
        )
        if st.form_submit_button("Produktion speichern"):
            try:
                with get_session() as session:
                    save_production(
                        session, organization_id, UUID(selected), year, kind=kind, date=day, actor_id=_actor_id()
                    )
                    session.commit()
            except (ValueError, PermissionError, SQLAlchemyError) as exc:
                st.error(f"Produktion konnte nicht gespeichert werden: {exc}")
            else:
                _done()


def _programme(organization_id: UUID, year: int, productions: list[dict]) -> None:
    with get_session() as session:
        candidates = matching_premieres(session, organization_id, year)
    st.subheader(f"Programm ({len(productions)})")
    st.caption(
        f"{len(candidates)} noch nicht erfasste Produktionen dieses Hauses mit passendem Premierendatum. "
        "Ungenaue Daten werden bei Überschneidung einbezogen und können in mehreren Spielzeiten erscheinen. "
        "Wiederaufnahmen bitte manuell hinzufügen."
    )
    if st.button(
        "Passende Premieren hinzufügen",
        key=f"season_add_premieres_{organization_id}_{year}",
        disabled=not candidates,
        help="Fügt alle passenden Premieren hinzu, ohne bestehende Einträge zu ändern.",
    ):
        try:
            with get_session() as session:
                count = add_matching_premieres(session, organization_id, year, actor_id=_actor_id())
                session.commit()
        except (ValueError, PermissionError, SQLAlchemyError) as exc:
            st.error(f"Premieren konnten nicht hinzugefügt werden: {exc}")
        else:
            st.session_state["_flash"] = f"{count} Premieren hinzugefügt."
            load_organization_profile.clear()
            st.rerun()
    if candidates:
        with st.expander(f"Passende Premieren ansehen ({len(candidates)})"):
            for production in candidates:
                when = (
                    format_date(production.premiere, production.premiere_precision or DatePrecision.MINUTE)
                    if production.premiere
                    else "Datum unbekannt"
                )
                st.text(f"{production.name} · {when}")
    for entry in productions:
        label = "Premiere" if entry["kind"] == "premiere" else "Wiederaufnahme"
        with st.container(horizontal=True, vertical_alignment="center"):
            entity_link(entry["name"], "production", entry["production_id"])
            st.text(label + (f" · {entry['date']}" if entry["date"] else ""))
            if st.button(
                ":material/delete:",
                key=f"season_remove_{entry['id']}",
                type="tertiary",
                help=f"{entry['name']} aus dieser Spielzeit entfernen; die Produktion bleibt erhalten.",
            ):
                try:
                    with get_session() as session:
                        remove_entry(
                            session,
                            SeasonProduction,
                            UUID(entry["id"]),
                            organization_id=organization_id,
                            actor_id=_actor_id(),
                        )
                        session.commit()
                except (ValueError, PermissionError, SQLAlchemyError) as exc:
                    st.error(f"Eintrag konnte nicht entfernt werden: {exc}")
                else:
                    _done()
    _production_editor(organization_id, year, productions, candidates)


def _create_season(organization_id: UUID, key: str) -> None:
    with st.expander("Weitere Spielzeit anlegen"), st.form(f"season_create_{organization_id}"):
        new_year = st.number_input(
            "Startjahr der weiteren Spielzeit",
            min_value=1000,
            max_value=9998,
            value=config.CURRENT_SEASON_START_YEAR - 1,
            help="Beispiel: 2024 für Spielzeit 2024/25.",
        )
        if st.form_submit_button("Spielzeit anlegen"):
            try:
                with get_session() as session:
                    create_season(session, organization_id, new_year, actor_id=_actor_id())
                    session.commit()
            except (ValueError, PermissionError, SQLAlchemyError) as exc:
                st.error(f"Spielzeit konnte nicht angelegt werden: {exc}")
            else:
                st.session_state[f"{key}_pending"] = new_year
                _done()


def render_season_editor(row: dict) -> None:
    """Edit a selected theatre's explicitly recorded seasons."""
    organization_id = UUID(str(row["id"]))
    if not _actor_id():
        st.info("Bitte anmelden, um Spielzeiten zu bearbeiten.")
        return
    with get_session() as session:
        people, productions = season_entries(session, organization_id)
        years = sorted(season_years(session, organization_id) | {config.CURRENT_SEASON_START_YEAR}, reverse=True)
    key = f"season_selected_{organization_id}"
    pending = st.session_state.pop(f"{key}_pending", None)
    if pending is not None:
        st.session_state[key] = pending
    year = st.selectbox(
        "Spielzeit",
        years,
        index=years.index(config.CURRENT_SEASON_START_YEAR),
        format_func=season_label,
        key=key,
        persist_state="session",
    )
    st.caption(f"Spielzeit {season_label(year)} · 1. September bis 31. August.")
    people = [entry for entry in people if entry["season_start_year"] == year]
    productions = [entry for entry in productions if entry["season_start_year"] == year]
    _programme(organization_id, year, productions)
    st.subheader(f"Ensemble & Leitung ({len(people)})")
    for entry in people:
        labels = (["Ensemble"] if entry["ensemble"] else []) + entry["functions"]
        st.text(f"{entry['name']} · {' · '.join(labels)}")
    _person_editor(organization_id, year, people)
    _create_season(organization_id, key)
