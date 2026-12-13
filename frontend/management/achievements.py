from sqlmodel import col, select

from backend.models import Achievement, Tag
from backend.user_management import get_session
from frontend.management.uifactory import render_sqlmodel_crud

METRICS = {
    "forms": "Verschiedene Sparten (aus den gewählten Tags, sonst alle Sparten)",
    "visits": "Anzahl Besuche (optional nur mit diesen Tags)",
    "theatres": "Verschiedene Theater (optional nur mit diesen Tags)",
    "cities": "Verschiedene Städte (optional nur mit diesen Tags)",
}


def main() -> None:
    """Editor-defined achievements; progress is computed from users' diaries, never stored."""
    with get_session() as session:
        tags = list(session.exec(select(Tag.code).where(col(Tag.active)).order_by(col(Tag.code))).all())
    render_sqlmodel_crud(
        model_cls=Achievement,
        title="Erfolge",
        field_overrides={
            "metric": {"kind": "choice", "options": list(METRICS), "option_labels": METRICS, "label": "Regel"},
            "tags": {"kind": "multiselect", "options": tags, "label": "Tags (z. B. form.oper)"},
            "threshold": {"label": "Schwelle"},
            "icon": {"label": "Icon (Material Symbols Name, z. B. theater_comedy)"},
        },
    )


if __name__ == "__main__":
    main()
