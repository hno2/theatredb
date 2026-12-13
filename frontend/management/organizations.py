from backend.data_quality import QUALITY_FIELDS
from backend.entity_management import get_unique_field_values
from backend.models import EntityType, Organization, OrganizationMembership, OrganizationName, Person
from frontend.management.authority import render_authority_panel
from frontend.management.filters import field_value_options
from frontend.management.quality import render_quality_editor
from frontend.management.seasons import current_season_count, render_season_editor
from frontend.management.uifactory import render_sqlmodel_crud


def _selected(row: dict) -> None:
    render_authority_panel(EntityType.ORGANIZATION, row, expanded=False)


def main() -> None:
    """Render organization management page."""
    types = field_value_options(Organization, "type")
    tags = field_value_options(Organization, "tags")
    render_sqlmodel_crud(
        model_cls=Organization,
        merge_kind="organization",
        field_overrides={
            **{field: {"exclude": True} for field in QUALITY_FIELDS},
            "latitude": {"exclude": True},  # TODO: Should be added by geocoding, but currently is not
            "longitude": {"exclude": True},
            "type": {
                "kind": "free_choice",
                "label": "Typ",
                "options": types if types is not None else get_unique_field_values(Organization, "type"),
            },
            "tags": {
                "kind": "multiselect",
                "label": "Schlagworte",
                "options": tags if tags is not None else get_unique_field_values(Organization, "tags"),
            },
            "venues": {"kind": "venues", "label": "Spielstätten"},
        },
        selected_callback=_selected,
        tabbed_relations=True,
        edit_tab_label="Allgemein",
        leading_tabs=[("Aktuelle Spielzeit", render_season_editor, current_season_count)],
        trailing_tabs=[("Datenqualität", render_quality_editor, None)],
        inline_relations=[
            {
                "model": OrganizationName,
                "fk_field": "organization_id",
                "title": "Weitere Namen",
                "order_by": "name",
                "field_overrides": {
                    "name": {"label": "Name"},
                    "kind": {
                        "kind": "choice",
                        "label": "Namensart",
                        "options": ["alternative", "historical"],
                        "option_labels": {
                            "alternative": "Alternativname / Abkürzung",
                            "historical": "Historischer Name",
                        },
                    },
                    "start_date": {"label": "Gültig ab"},
                    "end_date": {"label": "Gültig bis"},
                    "evidence": {"label": "Quelle / Beleg"},
                },
            },
            {
                "model": OrganizationMembership,
                "fk_field": "organization_id",
                "title": "Leitung & Menschen",
                "order_by": "role",
                "editable_table": True,
                "fk_autocreate": {
                    "person_id": {
                        "payload_field": "name",
                        "infer_type_from": "role",
                    }
                },
                "field_overrides": {
                    "person_id": {
                        "kind": "fk_select",
                        "fk_model": Person,
                        "fk_display": "name",
                        "label": "Person",
                    },
                    "role": {"label": "Rolle"},
                },
            },
        ],
    )


if __name__ == "__main__":
    main()
