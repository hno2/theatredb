from uuid import UUID

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from backend.models import (
    Organization,
    Performance,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    TagStatus,
    Text,
    Venue,
)
from backend.taxonomy import (
    FACETS,
    LAYER_LABELS,
    ORIGIN_LABELS,
    decide_suggestion,
    facet_options,
    production_tags,
    set_production_tags,
)
from backend.user_management import get_session
from frontend.management.texts import text_labels
from frontend.management.uifactory import _actor_id, render_sqlmodel_crud
from frontend.management.venues import venue_labels


def _tag_editor(row: dict) -> None:
    production_id = UUID(str(row["id"]))
    with get_session() as session:
        options = facet_options(session)
        assigned = production_tags(session, production_id)
    published = {item["code"] for item in assigned if item["status"] == TagStatus.PUBLISHED}
    with st.expander("Profil & Inhalt", expanded=True, icon=":material/sell:"):
        st.caption("Gespeicherte Auswahl ist redaktionell und hat Vorrang vor Quell- und Modellzuordnungen.")
        with st.form(f"production_tags_{production_id}"):
            selected: set[str] = set()
            columns = st.columns(3)
            for index, (facet, values) in enumerate(options.items()):
                labels = dict(values)
                with columns[index % 3]:
                    selected.update(
                        st.multiselect(
                            f"{LAYER_LABELS[FACETS[facet][0]]}: {FACETS[facet][1]}",
                            list(labels),
                            default=[code for code in labels if code in published],
                            format_func=lambda code, labels=labels: labels[code],
                            key=f"production_tags_{production_id}_{facet}",
                        )
                    )
            if st.form_submit_button("Merkmale speichern", icon=":material/save:"):
                with get_session() as session:
                    set_production_tags(session, production_id, selected, _actor_id())
                    session.commit()
                st.rerun()
        for item in (item for item in assigned if item["status"] == TagStatus.SUGGESTED):
            with st.container(horizontal=True, vertical_alignment="center"):
                score = f" · Ähnlichkeit {item['score']:.2f}" if item["score"] is not None else ""
                st.markdown(
                    f"Vorschlag **{item['label']}** ({ORIGIN_LABELS[item['origin']]}{score})",
                    help=item["evidence"],
                )
                for accept, label in ((True, "Übernehmen"), (False, "Ablehnen")):
                    if st.button(label, key=f"suggestion_{production_id}_{item['code']}_{accept}"):
                        with get_session() as session:
                            decide_suggestion(session, production_id, item["code"], accept=accept, actor_id=_actor_id())
                            session.commit()
                        st.rerun()


def _apply_bulk_tag_changes(
    ids: list[UUID],
    options: dict[str, list[tuple[str, str]]],
    modes: dict[str, str],
    changes: dict[str, set[str]],
    actor_id: str | None,
    removed: dict[str, set[str]] | None = None,
) -> None:
    with get_session() as session:
        for identifier in ids:
            if session.get(Production, identifier) is None:
                raise ValueError("Eine ausgewählte Produktion existiert nicht mehr.")
            codes = {
                item["code"] for item in production_tags(session, identifier) if item["status"] == TagStatus.PUBLISHED
            }
            for facet, selected in changes.items():
                codes.difference_update((removed or {}).get(facet, set()))
                if modes[facet] == "Ersetzen":
                    codes.difference_update(code for code, _ in options[facet])
                codes.update(selected)
            set_production_tags(session, identifier, codes, actor_id)
        session.commit()


def _bulk_tag_editor(rows: list[dict]) -> None:
    ids = [UUID(str(row["id"])) for row in rows]
    with get_session() as session:
        options = facet_options(session)
        published = [
            {item["code"] for item in production_tags(session, identifier) if item["status"] == TagStatus.PUBLISHED}
            for identifier in ids
        ]
    key = "production_bulk_tags_" + "_".join(sorted(map(str, ids)))
    with st.expander("Profil & Inhalt", expanded=True, icon=":material/sell:"):
        st.caption(
            "Gemeinsame Merkmale sind ausgewählt. „Mehrere“ kennzeichnet unterschiedliche Werte. "
            "Neue Merkmale werden allen hinzugefügt; individuelle Merkmale bleiben erhalten."
        )
        with st.form(key):
            changes = {}
            removed = {}
            columns = st.columns(3)
            for index, (facet, entries) in enumerate(options.items()):
                labels = dict(entries)
                values = [codes & labels.keys() for codes in published]
                common = set.intersection(*values)
                label = f"{LAYER_LABELS[FACETS[facet][0]]}: {FACETS[facet][1]}"
                mixed = not all(value == values[0] for value in values)
                with columns[index % 3]:
                    selected = set(
                        st.multiselect(
                            f"{label} (Mehrere)" if mixed else label,
                            list(labels),
                            default=[code for code in labels if code in common],
                            placeholder="Mehrere" if mixed else None,
                            format_func=labels.__getitem__,
                            key=f"{key}_{facet}",
                        )
                    )
                if selected != common:
                    changes[facet] = selected - common
                    removed[facet] = common - selected
            if st.form_submit_button("Merkmale auf alle anwenden", icon=":material/save:") and changes:
                try:
                    _apply_bulk_tag_changes(
                        ids, options, dict.fromkeys(changes, "Ergänzen"), changes, _actor_id(), removed
                    )
                except (ValueError, SQLAlchemyError) as exc:
                    st.error(f"Merkmale konnten nicht gespeichert werden: {exc}")
                else:
                    st.session_state["_flash"] = f"Merkmale für {len(ids)} Produktionen gespeichert."
                    st.rerun()


def main() -> None:
    """Render performance management page."""
    render_sqlmodel_crud(
        model_cls=Production,
        tabbed_relations=True,
        leading_tabs=[("Profil & Inhalt", _tag_editor, None)],
        bulk_callback=_bulk_tag_editor,
        field_overrides={
            "organization_id": {
                "kind": "fk_select",
                "fk_model": Organization,
                "fk_display": "name",
                "label": "Produzierende Organisation",
            },
            "texts": {"exclude": True},
            "memberships": {"exclude": True},
        },
        inline_relations=[
            {
                "model": Performance,
                "fk_field": "production_id",
                "title": "Vorstellungen & Spielstätten",
                "order_by": "date",
                "caption": (
                    "Der Termin wird zum Spielplan hinzugefügt. Das Entfernen der Zuordnung behält den Termin; "
                    "das Entfernen des Termins entfernt die Zuordnung."
                ),
                "field_overrides": {
                    "date": {"label": "Termin (JJJJ-MM-TT oder JJJJ-MM-TTTHH:MM)"},
                    "venue_id": {
                        "kind": "fk_select",
                        "fk_model": Venue,
                        "fk_display": "name",
                        "fk_labels": venue_labels,
                        "label": "Spielstätte",
                    },
                },
            },
            {
                "model": ProductionText,
                "fk_field": "production_id",
                "title": "Texte",
                "open": {"page": "management/texts.py", "field": "text_id", "label": "Text öffnen"},
                "field_overrides": {
                    "text_id": {
                        "kind": "fk_select",
                        "fk_model": Text,
                        "fk_display": "title",
                        "fk_labels": text_labels,
                        "label": "Text",
                        "new_payload_field": "title",
                        "related_people_role": "author",
                        "related_people_label": "Authors (new or existing)",
                    }
                },
            },
            {
                "model": ProductionMembership,
                "fk_field": "production_id",
                "title": "Cast & Crew",
                "order_by": "role_name",
                "editable_table": True,
                "fk_autocreate": {
                    "person_id": {
                        "payload_field": "name",
                        "infer_type_from": "role_name",
                        "rename_existing": True,
                    }
                },
                "field_overrides": {
                    "person_id": {
                        "kind": "fk_select",
                        "fk_model": Person,
                        "fk_display": "name",
                        "label": "Person",
                    },
                    "role_name": {"label": "Role (e.g. director, actor)"},
                },
            },
        ],
    )


if __name__ == "__main__":
    main()
