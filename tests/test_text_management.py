import json
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select
from streamlit.testing.v1 import AppTest

from backend import ai, user_management, wikidata
from backend.models import (
    EntityType,
    LineageRelation,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    ReconciliationCase,
    Text,
    TextContribution,
    TextLineage,
    TextTitle,
)
from backend.texts import resolve_text_case
from frontend.management import uifactory
from frontend.management.texts import text_labels

TEXT_APP = Path(__file__).resolve().parents[1] / "frontend" / "management" / "texts.py"
PRODUCTION_APP = TEXT_APP.with_name("productions.py")


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    yield engine
    engine.dispose()


def test_text_picker_distinguishes_translations(db):
    root = Text(title="Hamlet", languages=["en"])
    translation = Text(title="Hamlet", languages=["de"])
    translator = Person(name="Schlegel")
    with Session(db) as session:
        session.add_all([root, translation, translator])
        session.flush()
        session.add_all(
            [
                TextLineage(
                    source_text_id=root.id, derived_text_id=translation.id, relation=LineageRelation.TRANSLATION
                ),
                TextContribution(text_id=translation.id, person_id=translator.id, role="translator"),
            ]
        )
        session.commit()
        labels = text_labels([root, translation])
    assert labels[str(root.id)] != labels[str(translation.id)]
    assert "de" in labels[str(translation.id)]
    assert "Schlegel" in labels[str(translation.id)]


def test_fk_search_loads_bounded_matches_and_selected_row(db):
    with Session(db) as session:
        session.add_all([Text(title=f"Matching title {index:02d}") for index in range(55)])
        selected = Text(title="Outside search")
        session.add(selected)
        session.commit()
        selected_id = str(selected.id)

    uifactory._fk_entities.clear()
    try:
        results = uifactory._fk_entities(Text, "title", "Matching", (selected_id,))
        assert len(results) == 51
        assert selected_id in {str(text.model_dump(mode="python")["id"]) for text in results}
    finally:
        uifactory._fk_entities.clear()


def test_cleanup_review_selects_previews_and_saves(db):
    root = Text(title="Hamlet", languages=["en"])
    version = Text(title="Hamlet", languages=["de"])
    version_id = version.id
    author, translator = Person(name="Shakespeare"), Person(name="Translator")
    with Session(db) as session:
        session.add_all([root, version, author, translator])
        session.flush()
        stage = Production(name="Stage")
        session.add_all(
            [
                TextContribution(text_id=root.id, person_id=author.id, role="author"),
                TextContribution(text_id=version.id, person_id=author.id, role="author"),
                TextContribution(text_id=version.id, person_id=translator.id, role="translator"),
                stage,
                ProductionText(production_id=stage.id, text_id=version.id),
            ]
        )
        session.commit()

    def app_script():
        from sqlmodel import select  # ruff: ignore[import-outside-top-level]

        from backend.models import Text  # ruff: ignore[import-outside-top-level]
        from backend.text_cleanup import cleanup_snapshot  # ruff: ignore[import-outside-top-level]
        from backend.user_management import get_session  # ruff: ignore[import-outside-top-level]
        from frontend.management.text_cleanup import _review  # ruff: ignore[import-outside-top-level]

        with get_session() as session:
            root = session.exec(select(Text).where(Text.languages == ["en"])).one()
            version = session.exec(select(Text).where(Text.languages == ["de"])).one()
            _review(session, str(root.id), "Hamlet", cleanup_snapshot(session, root.id, [version.id]))

    app = AppTest.from_function(app_script).run()
    assert not app.exception
    next(checkbox for checkbox in app.checkbox if checkbox.label == "Vorgeschlagene Fassungen auswählen").check().run()
    assert not app.exception
    assert app.dataframe[1].value["Aktion"].tolist() == ["Entfernen"]
    next(button for button in app.button if button.label == "Vorschau erstellen").click().run()
    assert not app.exception
    assert any("Shakespeare" in item.value and "Entfernen" in item.value for item in app.markdown)
    next(button for button in app.button if button.label == "Geprüfte Änderungen speichern").click().run()
    assert not app.exception
    with Session(db) as session:
        assert session.exec(select(TextLineage)).one().relation == "translation"
        assert session.exec(select(ProductionText)).one().text_id == version_id
        credits = session.exec(select(TextContribution).where(TextContribution.text_id == version_id)).all()
        assert [credit.role for credit in credits] == ["translator"]


def test_text_picker_batches_roots_and_credits(db):
    with Session(db) as session:
        session.add_all(Text(title=f"Work {index}") for index in range(100))
        session.commit()
        texts = list(session.exec(select(Text)).all())
    queries = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        queries.append(statement)

    event.listen(db, "before_cursor_execute", capture)
    try:
        assert text_labels([]) == {}
        assert not queries
        assert len(text_labels(texts)) == 100
        assert len(queries) == 3
    finally:
        event.remove(db, "before_cursor_execute", capture)


def test_selected_text_shows_family_and_productions(db):
    root = Text(title="Original", languages=["en"])
    translation = Text(title="Übersetzung", languages=["de"])
    with Session(db) as session:
        session.add_all([root, translation])
        session.flush()
        stage_version = Production(name="Stage version")
        session.add_all(
            [
                TextLineage(
                    source_text_id=root.id, derived_text_id=translation.id, relation=LineageRelation.TRANSLATION
                ),
                stage_version,
                ProductionText(production_id=stage_version.id, text_id=translation.id),
            ]
        )
        session.commit()
    app = AppTest.from_file(str(TEXT_APP)).run()
    assert not app.exception
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Werkfamilie & Verknüpfungen"
    app.run()
    assert not app.exception
    assert any("Übersetzung" in item.value for item in app.text)
    assert any("Stage version" in item.value for item in app.caption)
    assert not any("Derived Texts" in item.value or "Source Texts" in item.value for item in app.subheader)


def test_text_table_starts_with_author_and_linked_texts(db):
    original = Text(title="Original", languages=["en"])
    translation = Text(title="Übersetzung", languages=["de"])
    author = Person(name="Autorin")
    with Session(db) as session:
        session.add_all([original, translation, author])
        session.flush()
        session.add_all(
            [
                TextLineage(
                    source_text_id=original.id,
                    derived_text_id=translation.id,
                    relation=LineageRelation.TRANSLATION,
                ),
                TextContribution(text_id=original.id, person_id=author.id, role="author"),
            ]
        )
        session.commit()

    app = AppTest.from_file(str(TEXT_APP)).run()

    assert not app.exception
    table = app.dataframe[0]
    assert list(table.proto.column_order[:4]) == ["Auswahl", "title", "Autoren", "linked_texts"]
    row = table.value.loc[table.value["title"] == "Original"].iloc[0]
    assert row["Autoren"] == ["Autorin"]
    assert row["linked_texts"] == ["Übersetzung"]
    config = json.loads(table.proto.columns)
    assert config["Autoren"]["type_config"]["type"] == "list"
    assert config["linked_texts"]["type_config"]["type"] == "list"


def test_title_variant_editor_preserves_main_title(db):
    text = Text(title="Original", languages=["en"])
    text_id = text.id
    with Session(db) as session:
        session.add(text)
        session.commit()
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Titelvarianten"
    app.run()
    editor_key = f"titles_{text_id}_0"
    app.session_state[editor_key] = {"edited_rows": {}, "added_rows": [], "deleted_rows": [0]}
    next(button for button in app.button if button.label == "Titelvarianten speichern").click()
    app.run()
    assert any("Haupttitel" in error.value for error in app.error)
    with Session(db) as session:
        assert session.exec(select(TextTitle).where(TextTitle.text_id == text_id)).one().title == "Original"


def test_languages_inline_autosave_validates_list(db):
    text = Text(title="Example", languages=["en"])
    text_id = text.id
    with Session(db) as session:
        session.add(text)
        session.commit()
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"languages": "en, de"}}, "added_rows": [], "deleted_rows": []}
    app.run()
    assert not app.exception
    with Session(db) as session:
        saved = session.get(Text, text_id)
        assert saved is not None and saved.languages == ["en", "de"]
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"languages": "english"}}, "added_rows": [], "deleted_rows": []}
    app.run()
    assert app.error
    with Session(db) as session:
        saved = session.get(Text, text_id)
        assert saved is not None and saved.languages == ["en", "de"]


def test_text_edit_groups_empty_fields_and_saves_multiline_metadata(db):
    text = Text(
        title="Example",
        languages=["en"],
        genre="play",
        description="Old description",
        keywords=["Existing"],
        genre_labels=["Comedy"],
        duration_minutes=0,
        foreign_rights=False,
        rights_note="Contact publisher",
    )
    text_id = text.id
    with Session(db) as session:
        session.add_all([text, Text(title="Other", women_min=2)])
        session.commit()
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.run()
    assert not app.exception
    assert [tab.label for tab in app.tabs] == [
        "Edit",
        "Werkfamilie & Verknüpfungen",
        "Titelvarianten",
        "Normdaten",
        "Authors & Contributions :grey-badge[0]",
    ]
    assert not any(widget.label == "Credit einfügen" for widget in app.text_area)
    secondary = next(expander for expander in app.expander if expander.label == "Weitere Angaben")
    hidden_keys = {widget.key for widget in secondary.text_input}
    prefix = f"edit_text_{text_id}_field_"
    assert f"{prefix}scenery_note" in hidden_keys
    assert f"{prefix}women_min" in hidden_keys
    assert f"{prefix}rights_note" not in hidden_keys
    assert f"{prefix}duration_minutes" not in hidden_keys
    assert not any(widget.key == f"{prefix}foreign_rights" for widget in secondary.checkbox)
    assert next(widget for widget in app.checkbox if widget.key == f"{prefix}foreign_rights").value is False
    assert [widget.label for widget in app.text_input if widget.key and widget.key.startswith(prefix)][:2] == [
        "Title",
        "Subtitle",
    ]
    description = app.text_area(key=f"{prefix}description")
    description.set_value("First paragraph\n\nSecond paragraph")
    app.text_input(key=f"{prefix}scenery_note").set_value("Two rooms")
    for name, new_value in (("keywords", "New keyword"), ("genre_labels", "New genre detail")):
        widget = app.multiselect(key=f"{prefix}{name}")
        assert widget.proto.accept_new_options
        widget.options.append(new_value)
        widget.select(new_value)
    next(button for button in app.button if button.label == "Save").click().run()
    assert not app.exception
    with Session(db) as session:
        saved = session.get(Text, text_id)
        assert saved is not None
        assert saved.description == "First paragraph\n\nSecond paragraph"
        assert saved.keywords == ["Existing", "New keyword"]
        assert saved.genre_labels == ["Comedy", "New genre detail"]
        assert saved.scenery_note == "Two rooms"
        assert (saved.genre, saved.duration_minutes, saved.foreign_rights, saved.rights_note) == (
            "play",
            0,
            False,
            "Contact publisher",
        )


def test_switching_productions_preserves_each_text_choice(db):
    with Session(db) as session:
        original = Text(title="Original", languages=["en"])
        translation = Text(title="Translation", languages=["de"])
        session.add_all(
            [
                Production(name="First", texts=[original]),
                Production(name="Second", texts=[translation]),
            ]
        )
        session.commit()
    app = AppTest.from_file(str(PRODUCTION_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    names = app.dataframe[0].value["name"].tolist()
    app.session_state[key] = {"selection": {"rows": [names.index("First")], "columns": []}}
    app.query_params["tab"] = "Texte"
    app.run()
    assert not app.exception
    assert any("Original — en" in item.value for item in app.markdown)
    app.session_state[key] = {"selection": {"rows": [names.index("Second")], "columns": []}}
    app.query_params["tab"] = "Texte"
    app.run()
    assert not app.exception
    assert any("Translation — de" in item.value for item in app.markdown)


def test_credit_preview_resolves_translation_and_production_fassung(db):
    text = Text(title="Example")
    text_id = text.id
    production = Production(name="Stage")
    production_id = production.id
    with Session(db) as session:
        session.add_all([text, production, ProductionText(production_id=production_id, text_id=text_id)])
        session.commit()
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Werkfamilie & Verknüpfungen"
    app.run()
    next(widget for widget in app.text_area if widget.label == "Credit einfügen").set_value(
        "von Alice / Deutsch von Bob / Fassung von Carol"
    )
    app.run()
    next(widget for widget in app.selectbox if widget.label == "Produktion für Fassung (optional)").select(
        str(production_id)
    )
    app.run()
    next(button for button in app.button if button.label == "Credit prüfen und speichern").click()
    app.run()
    assert not app.exception
    with Session(db) as session:
        credits = session.exec(select(TextContribution)).all()
        people = {person.id: person.name for person in session.exec(select(Person)).all()}
        assert {(people[c.person_id], c.role) for c in credits} == {("Alice", "author"), ("Bob", "translator")}
        assert next(c for c in credits if c.role == "translator").text_id != text_id
        assert session.exec(select(TextLineage)).one().relation == "translation"
        membership = session.exec(select(ProductionMembership)).one()
        assert (people[membership.person_id], membership.role_name) == ("Carol", "adapter")
        assert session.exec(
            select(ProductionText.text_id).where(ProductionText.production_id == production_id)
        ).all() == [text_id]


def test_ai_preview_is_opt_in_and_does_not_repeat_requests(db, monkeypatch):
    text = Text(title="Example")
    with Session(db) as session:
        session.add(text)
        session.commit()
    calls = []

    def fake_parse(value, *, use_ai=False):
        calls.append(use_ai)
        return {
            "title": None,
            "authors": ["Alice"],
            "translators": [],
            "adapters": [],
            "source_authors": [],
            "source_titles": [],
            "source_notes": [],
            "unparsed": [],
        }

    monkeypatch.setattr(ai, "parse_credits", fake_parse)
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Werkfamilie & Verknüpfungen"
    app.run()
    next(widget for widget in app.text_area if widget.label == "Credit einfügen").set_value("unrecognized")
    app.run()
    assert True not in calls
    next(button for button in app.button if button.label == "Unerkannte Teile mit KI vorschlagen").click()
    app.run()
    app.run()
    assert calls.count(True) == 1


@pytest.mark.parametrize(("credit", "adapters"), [("von Alice / Fassung von Carol", ["Carol"]), ("von Alice", [])])
def test_ambiguous_credit_preserves_production_and_original_input(db, credit, adapters):
    first, second = Text(title="Example"), Text(title="Example")
    production = Production(name="Stage")
    first_id, second_id, production_id = first.id, second.id, production.id
    with Session(db) as session:
        session.add_all([first, second, production, ProductionText(production_id=production_id, text_id=first_id)])
        session.commit()
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    index = list(map(str, app.dataframe[0].value.index)).index(str(first_id))
    app.session_state[key] = {"edited_rows": {index: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Werkfamilie & Verknüpfungen"
    app.run()
    next(widget for widget in app.text_area if widget.label == "Credit einfügen").set_value(credit)
    app.run()
    next(widget for widget in app.selectbox if widget.label == "Produktion für Fassung (optional)").select(
        str(production_id)
    )
    app.run()
    next(button for button in app.button if button.label == "Credit prüfen und speichern").click()
    app.run()
    assert not app.exception
    app.run()
    with Session(db) as session:
        case = session.exec(select(ReconciliationCase)).one()
        assert case.context["production_ids"] == [str(production_id)]
        assert case.context["production_adapter_names"] == {str(production_id): adapters}
        assert case.context["production_text_ids"] == {str(production_id): [str(first_id)]}
        entry = case.context["credit_inputs"][0]
        assert entry["credit"] == credit and entry["parsed"]["authors"] == ["Alice"]
        assert entry["production_id"] == str(production_id)
        assert not session.exec(select(ProductionMembership)).all()
        resolved = resolve_text_case(session, case.id, target_id=second_id, actor_id="test")
        session.commit()
        assert session.exec(
            select(ProductionText.text_id).where(ProductionText.production_id == production_id)
        ).all() == [first_id]
        memberships = session.exec(select(ProductionMembership)).all()
        people = {person.id: person.name for person in session.exec(select(Person)).all()}
        assert {people[item.person_id] for item in memberships} == set(adapters)
        assert resolved.id == second_id


def test_credit_source_is_linked_only_when_selected(db):
    source, target = Text(title="Source"), Text(title="Target")
    source_id, target_id = source.id, target.id
    with Session(db) as session:
        session.add_all([source, target])
        session.commit()
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    target_index = app.dataframe[0].value["title"].tolist().index("Target")
    app.session_state[key] = {"edited_rows": {target_index: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Werkfamilie & Verknüpfungen"
    app.run()
    next(widget for widget in app.text_area if widget.label == "Credit einfügen").set_value("von Alice / nach Jane")
    app.run()
    next(widget for widget in app.selectbox if widget.label == "Vorlage zum nach-Credit (optional)").select(
        str(source_id)
    )
    app.run()
    next(button for button in app.button if button.label == "Credit prüfen und speichern").click()
    app.run()
    assert not app.exception
    with Session(db) as session:
        edge = session.exec(select(TextLineage)).one()
        assert (edge.source_text_id, edge.derived_text_id, edge.relation) == (source_id, target_id, "based_on")


def test_ai_title_requires_explicit_verification(db, monkeypatch):
    text = Text(title="Example")
    text_id = text.id
    with Session(db) as session:
        session.add(text)
        session.commit()
    monkeypatch.setattr(
        ai,
        "suggest_titles",
        lambda *args, **kwargs: [
            {"title": "Alternative", "language": "de", "verified": False, "source": "unverified_ai"},
        ],
    )
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Titelvarianten"
    app.run()
    next(button for button in app.button if button.label == "KI-Titelvorschläge abrufen").click()
    app.run()
    assert next(button for button in app.button if button.label == "Geprüften Titel übernehmen").disabled
    next(widget for widget in app.checkbox if widget.label == "Titel und Sprache geprüft").check()
    app.run()
    next(button for button in app.button if button.label == "Geprüften Titel übernehmen").click()
    app.run()
    assert not app.exception
    with Session(db) as session:
        assert {title.title for title in session.exec(select(TextTitle).where(TextTitle.text_id == text_id)).all()} == {
            "Example",
            "Alternative",
        }


def test_wikidata_enrichment_requires_button(db, monkeypatch):
    text = Text(title="Example")
    with Session(db) as session:
        session.add(text)
        session.commit()
    calls = []
    hit = {"id": "Q1", "label": "Example", "description": "", "url": "", "record": {"id": "Q1"}}
    monkeypatch.setattr(wikidata, "search", lambda *args: [hit])
    monkeypatch.setattr(wikidata, "refs", lambda *args: [])
    monkeypatch.setattr(
        wikidata, "enrich", lambda *args, **kwargs: calls.append(True) or {"filled": [], "conflicts": []}
    )
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {"edited_rows": {0: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Normdaten"
    app.run()
    assert not calls
    buttons = [b for b in app.button if b.label == "Bestätigen & übernehmen"]
    assert len(buttons) == 1  # GND is offline in tests, only the Wikidata hit is offered
    buttons[0].click()
    app.run()
    assert calls == [True]


def test_ai_orphan_proposal_creates_review_case(db, monkeypatch):
    source, target = Text(title="Source"), Text(title="Target")
    source_id, target_id = source.id, target.id
    with Session(db) as session:
        session.add_all([source, target])
        session.commit()
    monkeypatch.setattr(
        ai,
        "complete_json",
        lambda *args: {
            "source_text_id": str(source_id),
            "relation": "adaptation",
            "reason": "Suggested",
        },
    )
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    target_index = app.dataframe[0].value["title"].tolist().index("Target")
    app.session_state[key] = {"edited_rows": {target_index: {"Auswahl": True}}, "added_rows": [], "deleted_rows": []}
    app.query_params["tab"] = "Werkfamilie & Verknüpfungen"
    app.run()
    next(widget for widget in app.multiselect if widget.label == "Mögliche Vorlagen für KI-Prüfung").select(
        str(source_id)
    )
    app.run()
    next(button for button in app.button if button.label == "KI-Verknüpfung zur Prüfung vorschlagen").click()
    app.run()
    assert not app.exception
    with Session(db) as session:
        case = session.exec(select(ReconciliationCase)).one()
        assert case.status == "pending" and case.target_id == target_id
        assert not session.exec(select(TextLineage)).all()


def test_lineage_inbox_accepts_proposed_target(db):
    source = Text(title="Source")
    target = Text(title="Adaptation")
    case = ReconciliationCase(
        key="lineage-test",
        entity_type=EntityType.TEXT,
        operation="text_lineage",
        target_id=target.id,
        incoming={"source_text_id": str(source.id), "relation": "adaptation"},
        reason="Review suggested lineage",
    )
    case_id = case.id
    with Session(db) as session:
        session.add_all([source, target, case])
        session.commit()
    app = AppTest.from_file(str(TEXT_APP)).run()
    assert not app.exception
    app.button(key=f"right_{case_id}").click().run()
    assert not app.exception
    with Session(db) as session:
        assert session.exec(select(ReconciliationCase)).one().status == "approved"
        assert session.exec(select(TextLineage)).one().relation == "adaptation"


def test_bulk_link_marks_selected_master_text_as_parent(db):
    master = Text(title="Hamlet", languages=["en"])
    derived_a = Text(title="Die Hamletmaschine", languages=["de"])
    derived_b = Text(title="Hamlet (Fassung)", languages=["de"])
    master_id, derived_a_id, derived_b_id = master.id, derived_a.id, derived_b.id
    with Session(db) as session:
        session.add_all([master, derived_a, derived_b])
        session.commit()

    app = AppTest.from_file(str(TEXT_APP)).run()
    assert not app.exception
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    app.session_state[key] = {
        "edited_rows": {0: {"Auswahl": True}, 1: {"Auswahl": True}, 2: {"Auswahl": True}},
        "added_rows": [],
        "deleted_rows": [],
    }
    app.run()
    assert not app.exception
    next(widget for widget in app.selectbox if widget.label == "Vorlage / Ausgangswerk").select(str(master_id))
    app.run()
    next(button for button in app.button if button.label == "Vorlage verknüpfen").click()
    app.run()
    assert not app.exception
    with Session(db) as session:
        edges = session.exec(select(TextLineage)).all()
        assert {(edge.source_text_id, edge.derived_text_id, edge.relation) for edge in edges} == {
            (master_id, derived_a_id, "based_on"),
            (master_id, derived_b_id, "based_on"),
        }


def test_bulk_link_searches_external_parent_and_rolls_back_cycles(db):
    master = Text(title="Hamlet", languages=["en"])
    derived_a = Text(title="Die Hamletmaschine", languages=["de"])
    derived_b = Text(title="Ophelias Schattentheater", languages=["de"])
    master_id, derived_a_id, derived_b_id = master.id, derived_a.id, derived_b.id
    with Session(db) as session:
        session.add_all([master, derived_a, derived_b])
        session.commit()

    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    titles = app.dataframe[0].value["title"].tolist()
    app.session_state[key] = {
        "edited_rows": {
            titles.index("Die Hamletmaschine"): {"Auswahl": True},
            titles.index("Ophelias Schattentheater"): {"Auswahl": True},
        },
        "added_rows": [],
        "deleted_rows": [],
    }
    app.run()
    next(
        widget for widget in app.text_input if widget.label == "Vorlage in Datenbank suchen (leer = aus Auswahl wählen)"
    ).set_value("Hamlet")
    app.run()
    next(widget for widget in app.selectbox if widget.label == "Vorlage / Ausgangswerk").select(str(master_id))
    app.run()
    next(button for button in app.button if button.label == "Vorlage verknüpfen").click()
    app.run()
    assert not app.exception
    with Session(db) as session:
        edges = session.exec(select(TextLineage)).all()
        assert {(edge.source_text_id, edge.derived_text_id, edge.relation) for edge in edges} == {
            (master_id, derived_a_id, "based_on"),
            (master_id, derived_b_id, "based_on"),
        }

    # Attempting to link Hamlet + Ophelia under Hamletmaschine would create a cycle and must roll back atomically.
    app = AppTest.from_file(str(TEXT_APP)).run()
    key = app.dataframe[0].proto.id.rsplit("-", 1)[1]
    titles = app.dataframe[0].value["title"].tolist()
    app.session_state[key] = {
        "edited_rows": {
            titles.index("Hamlet"): {"Auswahl": True},
            titles.index("Ophelias Schattentheater"): {"Auswahl": True},
        },
        "added_rows": [],
        "deleted_rows": [],
    }
    app.run()
    next(
        widget for widget in app.text_input if widget.label == "Vorlage in Datenbank suchen (leer = aus Auswahl wählen)"
    ).set_value("Hamletmaschine")
    app.run()
    next(widget for widget in app.selectbox if widget.label == "Vorlage / Ausgangswerk").select(str(derived_a_id))
    app.run()
    next(button for button in app.button if button.label == "Vorlage verknüpfen").click()
    app.run()
    assert not app.exception
    assert app.error
    with Session(db) as session:
        edges = session.exec(select(TextLineage)).all()
        assert {(edge.source_text_id, edge.derived_text_id, edge.relation) for edge in edges} == {
            (master_id, derived_a_id, "based_on"),
            (master_id, derived_b_id, "based_on"),
        }
