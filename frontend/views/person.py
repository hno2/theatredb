import streamlit as st

from backend.config import canonical_role, role_label
from backend.orif import orif_documents
from frontend.public_data import get_people_productions, get_person_works
from frontend.views.helpers import (
    entity_link,
    production_people,
    render_entity_title,
    render_orif_download,
    theatre_label,
)
from frontend.views.mentions import render_description
from frontend.views.organization import (
    domain_date_label,
    filter_and_sort_productions,
    parse_date,
    render_production_card,
    render_sources,
    render_web_link,
)


def collaboration_groups(productions: list[dict], person_id: str) -> tuple[dict[str, dict], dict[str, dict]]:
    """Group distinct productions by theatre and collaborator, excluding the subject."""
    theatres: dict[str, dict] = {}
    people: dict[str, dict] = {}
    for production in {str(production["id"]): production for production in productions}.values():
        organization = production.get("organization")
        if organization:
            group = theatres.setdefault(
                str(organization["id"]),
                {"name": theatre_label(organization["name"], organization.get("address_locality")), "productions": []},
            )
            group["productions"].append(production)
        for collaborator_id, person in production_people(production).items():
            if collaborator_id != person_id:
                group = people.setdefault(collaborator_id, {"name": person["name"], "productions": []})
                group["productions"].append(production)
    return theatres, people


def render_person_header(data: dict) -> None:
    """Show biographical data without inventing missing dates or links."""
    render_entity_title(data["name"], "person", data.get("id"))
    context = [*(role_label(role) for role in data.get("type") or []), data.get("nationality")]
    if any(context):
        st.caption(" · ".join(filter(None, context)))
    for field, label in (("born", "Geboren"), ("died", "Gestorben")):
        if data.get(field):
            value = parse_date(data[field])
            if value:
                st.caption(f"{label}: {domain_date_label(data, field)}")
            else:
                st.warning(f"{label}: Ungültiges Datum: {data[field]}")
    for index, url in enumerate(data.get("urls") or [], start=1):
        render_web_link(f"Website {index}", url)
    if (description := data.get("description")) and description.strip():
        st.subheader("Biografie")
        render_description(description, "person", data.get("id"))


def render_person(data: dict) -> None:
    """Show a person profile with credits and documented collaborations."""
    render_person_header(data)
    person_id = str(data["id"])
    has_works = any(canonical_role(role) in {"author", "composer"} for role in data.get("type") or [])
    works = get_person_works(person_id) if has_works else []
    productions = get_people_productions([person_id])
    theatres, people = collaboration_groups(productions, str(data["id"]))
    labels = [
        f"Produktionen :grey-badge[{len(productions)}]",
        f"Zusammenarbeit :grey-badge[{len(theatres)}]",
        f"Quellen & Nachweise :grey-badge[{len(data.get('sources') or [])}]",
    ]
    tabs = (
        st.tabs(
            [f"Werke :grey-badge[{len(works)}]", *labels],
            key=f"person_tabs_{person_id}",
            bind="query-params",
            on_change="rerun",
        )
        if has_works
        else st.tabs(labels, key=f"person_tabs_{person_id}", on_change="rerun", bind="query-params")
    )
    if has_works:
        works_tab, production_tab, collaboration_tab, source_tab = tabs
        if works_tab.open:
            with works_tab:
                _render_works(works, person_id)
    else:
        production_tab, collaboration_tab, source_tab = tabs
    if production_tab.open:
        with production_tab:
            _render_productions(productions, person_id)
    if collaboration_tab.open:
        with collaboration_tab:
            _render_collaborations(theatres, people, person_id)
    if source_tab.open:
        with source_tab:
            render_sources(data.get("sources") or [])
    details = st.expander("Technische Angaben", key=f"person_technical_{data['id']}", on_change="rerun")
    if details.open:
        with details:
            st.caption("Interne Kennung dieses Eintrags")
            st.code(str(data["id"]), language=None)
            render_orif_download(orif_documents(productions), data["name"], str(data["id"]))


def _render_works(works: list[dict], person_id: str) -> None:
    st.subheader("Werke")
    if not works:
        st.info("Für diese Person sind noch keine Werke erfasst.")
        return
    page = (
        st.pagination((len(works) + 11) // 12, key=f"person_works_{person_id}", bind="query-params")
        if len(works) > 12
        else 1
    )
    for work in works[(page - 1) * 12 : page * 12]:
        entity_link(work["title"], "text", work["id"])


def _render_productions(productions: list[dict], person_id: str) -> None:
    st.subheader("Produktionen")
    if not productions:
        st.info("Für diese Person sind noch keine Produktionen erfasst.")
    else:
        ordered, page_key = filter_and_sort_productions(
            productions,
            f"person_{person_id}",
            empty_message="Keine passenden Produktionen. Setze die Filter zurück, um alle Produktionen zu sehen.",
        )
        page = st.pagination((len(ordered) + 11) // 12, key=page_key, bind="query-params") if len(ordered) > 12 else 1
        for production in ordered[(page - 1) * 12 : page * 12]:
            render_production_card(production, person_profile=True)


def _render_collaborations(theatres: dict[str, dict], people: dict[str, dict], person_id: str) -> None:
    st.caption("Gezählt werden unterschiedliche erfasste Produktionen, unabhängig von der Anzahl der Rollen.")
    for heading, kind, groups in (("Mit Theatern", "organization", theatres), ("Mit Personen", "person", people)):
        st.subheader(f"{heading} :grey-badge[{len(groups)}]")
        if not groups:
            st.info("Noch keine gemeinsamen Produktionen erfasst.")
        ordered = sorted(groups.items(), key=lambda item: (-len(item[1]["productions"]), item[1]["name"]))
        page = (
            st.pagination((len(ordered) + 11) // 12, key=f"collaborations_{person_id}_{kind}", bind="query-params")
            if len(ordered) > 12
            else 1
        )
        for entity_id, group in ordered[(page - 1) * 12 : page * 12]:
            with st.container(border=True):
                entity_link(group["name"], kind, entity_id)
                st.caption(f"Gemeinsame Produktionen: :grey-badge[{len(group['productions'])}]")
                details = st.expander(
                    "Produktionen anzeigen",
                    key=f"collaboration_{person_id}_{kind}_{entity_id}",
                    on_change="rerun",
                )
                if details.open:
                    with details:
                        for production in group["productions"]:
                            entity_link(production["name"], "production", production["id"])
