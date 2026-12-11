from unittest.mock import Mock, call

from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine
from streamlit.testing.v1 import AppTest

from backend.models import LineageRelation, Person, Production, ProductionText, Text, TextContribution, TextLineage
from backend.texts import credit_line
from frontend.management import texts
from frontend.views import text as text_view


def test_public_text_details_show_publisher_metadata() -> None:
    def app_script() -> None:
        from frontend.views.text import _render_text_details  # ruff: ignore[import-outside-top-level]

        _render_text_details(
            {
                "duration_minutes": 95,
                "duration_note": "90\u2013100 minutes",
                "scenery_note": "Two rooms",
                "instrumentation": "Violin",
                "work_note": "Based on a fragment",
                "publication_note": "Published in 1890",
                "rights_note": "Contact publisher",
                "publisher_catalogue_number": "K-42",
                "additional_note": "Sidebar detail",
            }
        )

    app = AppTest.from_function(app_script).run()
    assert not app.exception
    displayed = "\n".join(element.value for element in app.text)
    assert all(value in displayed for value in ("90\u2013100 minutes", "95 min", "K-42", "Sidebar detail"))


def test_public_text_tabs_render_only_active_panel(monkeypatch):
    monkeypatch.setattr(text_view, "get_text_family_cards", lambda _: [])
    monkeypatch.setattr(text_view, "source_author_links", lambda _: [])
    monkeypatch.setattr(text_view, "stagings", lambda _: [])
    monkeypatch.setattr(text_view, "render_actions", lambda *_: None)
    panels = {
        name: Mock()
        for name in ("_render_text_lineage", "_render_text_connections", "_render_text_details", "render_sources")
    }
    for name, panel in panels.items():
        monkeypatch.setattr(text_view, name, panel)
    app = AppTest.from_string(
        'from frontend.views.text import render_text_page\nrender_text_page({"id": "example", "title": "Example"})'
    ).run()
    assert not app.exception
    assert len(app.tabs) == 4
    panels["_render_text_details"].assert_called_once()
    panels["_render_text_lineage"].assert_not_called()
    panels["render_sources"].assert_not_called()
    app.session_state["text_tabs_example"] = app.tabs[1].label
    app.run()
    assert not app.exception
    panels["_render_text_lineage"].assert_called_once()
    panels["_render_text_connections"].assert_called_once()
    app.session_state["text_tabs_example"] = app.tabs[2].label
    app.run()
    assert not app.exception
    assert any("Produktionen" in item.value for item in app.caption)
    app.session_state["text_tabs_example"] = app.tabs[3].label
    app.run()
    assert not app.exception
    panels["render_sources"].assert_called_once()


def test_family_scopes_reads_and_keeps_visible_lineage(monkeypatch):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    root = Text(title="First root")
    second = Text(title="Second root")
    adaptation = Text(title="Adaptation")
    distant = Text(title="Distant source")
    original = Text(title="Source original")
    source = Text(title="Source translation", languages=["de"])
    child = Text(title="Based on adaptation")
    grandchild = Text(title="Based on child")
    unrelated = Text(title="Unrelated")
    author = Person(name="Source author")
    with Session(engine, expire_on_commit=False) as session:
        session.add_all([root, second, adaptation, distant, original, source, child, grandchild, unrelated, author])
        session.flush()
        links = [
            (root, adaptation, LineageRelation.ADAPTATION),
            (second, adaptation, LineageRelation.ADAPTATION),
            (original, source, LineageRelation.TRANSLATION),
            (distant, source, LineageRelation.BASED_ON),
            (source, second, LineageRelation.BASED_ON),
            (adaptation, child, LineageRelation.BASED_ON),
            (child, grandchild, LineageRelation.BASED_ON),
        ]
        session.add_all(
            TextLineage(source_text_id=start.id, derived_text_id=end.id, relation=kind) for start, end, kind in links
        )
        root_staging = Production(name="Root staging")
        adaptation_staging = Production(name="Adaptation staging")
        source_staging = Production(name="Source staging")
        unrelated_staging = Production(name="Unrelated staging")
        session.add_all(
            [
                TextContribution(text_id=original.id, person_id=author.id, role="author"),
                root_staging,
                adaptation_staging,
                source_staging,
                unrelated_staging,
                ProductionText(production_id=root_staging.id, text_id=root.id),
                ProductionText(production_id=adaptation_staging.id, text_id=adaptation.id),
                ProductionText(production_id=source_staging.id, text_id=source.id),
                ProductionText(production_id=unrelated_staging.id, text_id=unrelated.id),
            ]
        )
        session.commit()
        expected_credit = credit_line(session, adaptation.id)
        queries = []

        def capture(_conn, _cursor, statement, parameters, _context, _many):
            queries.append((statement, parameters))

        ui = Mock()
        monkeypatch.setattr(texts, "st", ui)
        event.listen(engine, "before_cursor_execute", capture)
        try:
            assert texts._family(session, adaptation) == ({root.id, second.id, adaptation.id}, False)
        finally:
            event.remove(engine, "before_cursor_execute", capture)
    engine.dispose()

    assert expected_credit == "nach Source author"
    assert ui.write.call_args_list == [
        call(expected_credit),
        call("Vorlage: Distant source → Source translation — Werk: Source original; de"),
        call("Darauf basierende Werke: Based on adaptation, Based on child"),
    ]
    assert [entry.args[0] for entry in ui.text.call_args_list] == [
        "First root — Werk: Second root",
        f"  ↳ {texts.LINEAGE_LABELS[LineageRelation.ADAPTATION]}: Adaptation — Werk: First root, Second root",
        "Second root — Werk: First root",
    ]
    assert ui.caption.call_args_list == [call("Produktionen: Root staging"), call("Produktionen: Adaptation staging")]
    assert all("WHERE" in statement and unrelated.id.hex not in parameters for statement, parameters in queries)
    production_queries = [statement for statement, _ in queries if "FROM productiontext" in statement]
    assert len(production_queries) == 1
    assert "SELECT productiontext.text_id, production.name" in production_queries[0]
