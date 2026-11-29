from backend.data_quality import QUALITY_FIELDS
from backend.models import EntityType, Organization, OrganizationMembership, Person
from frontend.management.authority import render_authority_panel
from frontend.management.quality import render_quality_editor
from frontend.management.seasons import current_season_count, render_season_editor
from frontend.management.uifactory import render_sqlmodel_crud


def _selected(row: dict) -> None:
    render_authority_panel(EntityType.ORGANIZATION, row)


def main() -> None:
    """Render organization management page."""
    render_sqlmodel_crud(
        model_cls=Organization,
        field_overrides={
            **{field: {"exclude": True} for field in QUALITY_FIELDS},
            "latitude": {"exclude": True},  # TODO: Should be added by geocoding, but currently is not
            "longitude": {"exclude": True},
            "tags": {"label": "Schlagworte"},
        },
        selected_callback=_selected,
        tabbed_relations=True,
        edit_tab_label="Allgemein",
        leading_tabs=[("Aktuelle Spielzeit", render_season_editor, current_season_count)],
        trailing_tabs=[("Datenqualität", render_quality_editor, None)],
        inline_relations=[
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
            }
        ],
    )


if __name__ == "__main__":
    main()
