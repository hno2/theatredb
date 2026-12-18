import datetime as dt
import importlib
import json
from functools import partial
from unittest.mock import Mock
from urllib.parse import unquote

import pytest
from sqlmodel import Session, col, select
from streamlit.testing.v1 import AppTest

from backend import library, profile_images, social, user_management
from backend.ingestion.staging import StagedProduction
from backend.models import (
    LibraryEntry,
    LibraryVisit,
    LineageRelation,
    Organization,
    Playlist,
    PlaylistItem,
    Production,
    ProductionText,
    Text,
    TextLineage,
    User,
)
from frontend import auth, public_data
from frontend.views import personal
from frontend.views import text as text_view

TODAY = dt.date(2026, 11, 21)


def test_oidc_server_dependencies_are_available():
    assert callable(importlib.import_module("authlib.integrations.starlette_client").OAuth)


@pytest.fixture
def session(database):
    with Session(database) as session:
        yield session


def _user(session, key="oidc:issuer|a"):
    return library.find_or_create_user(session, key, "Reader").id


def test_identity_is_stable_and_not_admin(session):
    first = library.find_or_create_user(session, "oidc:issuer|a", "A")
    assert library.find_or_create_user(session, "oidc:issuer|a", "renamed").id == first.id
    assert library.find_or_create_user(session, "oidc:other|a", "A").id != first.id
    assert not first.is_admin
    assert first.password_hash is None


def test_read_watched_want_and_opinion_are_independent(session):
    user = _user(session)
    text = Text(title="Woyzeck")
    session.add(text)
    session.commit()
    library.add_visit(session, user, "text", text.id, "read", None, today=TODAY)
    library.add_visit(session, user, "text", text.id, "read", dt.date(2020, 5, 1), today=TODAY)
    library.set_opinion(session, user, "text", text.id, 5, "  ")
    state = library.status(session, user, "text", text.id)
    assert len(state["reads"]) == 2
    assert not state["watches"]
    assert not state["want"]
    assert (state["rating"], state["review"]) == (5, None)
    library.set_want(session, user, "text", text.id, True)
    library.set_want(session, user, "text", text.id, True)
    library.set_opinion(session, user, "text", text.id, None, "Stark")
    state = library.status(session, user, "text", text.id)
    assert state["want"]
    assert (state["rating"], state["review"]) == (None, "Stark")
    assert len(state["reads"]) == 2


@pytest.mark.parametrize(
    ("kind", "visit_kind", "day", "message"),
    [
        ("production", "read", None, "Nur Texte"),
        ("text", "watched", TODAY + dt.timedelta(days=1), "Zukunft"),
    ],
)
def test_invalid_visits_are_rejected(session, kind, visit_kind, day, message):
    text = Text(title="Text")
    production = Production(name="Staging", text=text)
    session.add_all([text, production])
    session.commit()
    target = text.id if kind == "text" else production.id
    with pytest.raises(ValueError, match=message):
        library.add_visit(session, _user(session), kind, target, visit_kind, day, today=TODAY)


def test_rating_out_of_range_is_rejected(session):
    text = Text(title="Text")
    session.add(text)
    session.commit()
    with pytest.raises(ValueError, match="Sternen"):
        library.set_opinion(session, _user(session), "text", text.id, 6, None)


@pytest.mark.parametrize(("rating", "review"), [(4, None), (None, "Private review")])
def test_production_opinion_marks_seen_once_and_updates_automatic_lists(session, rating, review):
    owner = _user(session)
    production = Production(name="Automatically seen")
    session.add(production)
    session.commit()
    library.set_opinion(session, owner, "production", production.id, rating, review)
    session.commit()
    automatic = {row.system_kind: row for row in library.playlists(session, owner)}
    assert set(automatic) == {"watched", "rated"}
    assert all(row.show_on_profile for row in automatic.values())
    state = library.status(session, owner, "production", production.id)
    [visit] = state["watches"]
    assert visit.visited_on is None and visit.date_precision is None and visit.venue is None
    expected = {automatic["watched"].id} | ({automatic["rated"].id} if rating else set())
    assert state["playlists"] == expected
    assert library.collection(session, owner)[0]["playlists"].keys() == expected
    library.set_opinion(session, owner, "production", production.id, 5, "Edited")
    session.commit()
    assert [row.id for row in library.status(session, owner, "production", production.id)["watches"]] == [visit.id]
    library.set_opinion(session, owner, "production", production.id, None, None)
    session.commit()
    state = library.status(session, owner, "production", production.id)
    assert len(state["watches"]) == 1
    assert state["playlists"] == {automatic["watched"].id}
    assert library.collection(session, owner)[0]["playlists"].keys() == {automatic["watched"].id}
    library.delete_visit(session, owner, visit.id)
    session.commit()
    assert not library.status(session, owner, "production", production.id)["playlists"]
    assert not library.collection(session, owner)[0]["playlists"]
    assert {row.system_kind for row in library.playlists(session, owner)} == {"watched", "rated"}


def test_production_opinion_keeps_existing_dated_visit_and_ignores_empty_opinions(session):
    owner = _user(session)
    production = Production(name="Already seen")
    session.add(production)
    session.commit()
    library.set_opinion(session, owner, "production", production.id, None, "  ")
    assert not library.collection(session, owner)
    assert not library.playlists(session, owner)
    visit = library.add_visit(session, owner, "production", production.id, "watched", "2020-05", venue="Stage")
    library.set_opinion(session, owner, "production", production.id, 3, None)
    session.commit()
    [kept] = library.status(session, owner, "production", production.id)["watches"]
    assert (kept.id, kept.visited_on, kept.date_precision, kept.venue) == (
        visit.id,
        dt.date(2020, 5, 1),
        "month",
        "Stage",
    )


def test_automatic_lists_reject_all_manual_mutations_and_cross_owner_access(session):
    owner, other = _user(session), _user(session, "oidc:other")
    production = Production(name="Protected")
    session.add(production)
    session.commit()
    library.set_opinion(session, owner, "production", production.id, 4, None)
    session.commit()
    entry_id = session.exec(select(LibraryEntry.id).where(LibraryEntry.user_id == owner)).one()
    for playlist in library.playlists(session, owner):
        for actor, message in ((owner, "nicht bearbeitet"), (other, "nicht gefunden")):
            for operation in (
                partial(library.rename_playlist, session, actor, playlist.id, "Changed"),
                partial(library.delete_playlist, session, actor, playlist.id),
                partial(library.add_to_playlist, session, actor, playlist.id, "production", production.id),
                partial(library.remove_from_playlist, session, actor, playlist.id, entry_id),
                partial(library.move_playlist_item, session, actor, playlist.id, entry_id, 1),
                partial(library.set_playlist_public, session, actor, playlist.id, False),
            ):
                with pytest.raises(ValueError, match=message):
                    operation()
    custom = library.create_playlist(session, owner, "Custom")
    for name in ("Angeschaut", "BEWERTET"):
        with pytest.raises(ValueError, match="reserviert"):
            library.create_playlist(session, owner, name)
        with pytest.raises(ValueError, match="reserviert"):
            library.rename_playlist(session, owner, custom.id, name)
    with pytest.raises(ValueError, match="nicht gefunden"):
        library.set_playlist_public(session, other, custom.id, True)
    assert all(
        row.name == library.AUTOMATIC_PLAYLISTS[row.system_kind]
        for row in library.playlists(session, owner)
        if row.system_kind
    )


def test_rating_average_requires_four_accounts_and_excludes_inactive_accounts(session):
    production = Production(name="Average")
    session.add(production)
    session.commit()
    users = [_user(session, f"oidc:rating:{index}") for index in range(4)]
    for user, rating in zip(users, [3, 4, 4, 5], strict=True):
        library.set_opinion(session, user, "production", production.id, rating, "Never public")
        if user != users[-1]:
            assert library.rating_summary(session, "production", production.id) is None
    assert library.rating_summary(session, "production", production.id) == (4.0, 4)
    library.set_opinion(session, users[0], "production", production.id, 2, None)
    assert library.rating_summary(session, "production", production.id) == (3.75, 4)
    session.get(User, users[0]).is_active = False
    session.flush()
    assert library.rating_summary(session, "production", production.id) is None


@pytest.mark.parametrize(("rating", "partial"), [(3.01, "1"), (3.5, "50"), (3.99, "99"), (4, "100")])
def test_stars_preserve_continuous_fill_and_distinguish_average(rating, partial):
    app = AppTest.from_string(
        "from frontend.views.personal import render_rating\n"
        f"render_rating({rating}, label='Durchschnitt', count=4)\nrender_rating(2)"
    ).run()
    assert not app.exception
    average, own = [item.proto.body for item in app.get("html")]
    assert f'data-fill="{partial}"' in average
    assert f"offset='{partial}%'" in unquote(average)
    assert "gradientUnits='objectBoundingBox'" in unquote(average)
    assert f'Ø <span class="rating-value">{rating:g}</span>'.replace(".", ",") in average
    assert ">#4</span>" in average and "/5" not in average
    assert "Durchschnitt:" in average and "4 Bewertungen" in average
    assert f'title="Durchschnitt: {rating:g} von 5 Sternen · 4 Bewertungen"' in average
    assert "Deine Bewertung: 2 von 5 Sternen" in own and 'Du <span class="rating-value">2</span>' in own
    assert "color:var(--st-text-color)" in average


def test_production_detail_separates_common_and_friends_ratings_without_repeating_own(app_db, tmp_path, monkeypatch):
    with Session(app_db) as session:
        production = Production(name="Ratings")
        session.add(production)
        session.commit()
        target = production.id
        users = [_user(session, f"oidc:ratings:{index}") for index in range(4)]
        owner, friend, *_ = users
        social.update_profile(session, owner, "reader", "Reader", False)
        social.update_profile(session, friend, "ben", "Ben <3", True)
        social.request_friend(session, owner, "ben")
        social.request_friend(session, friend, "reader")
        for user, rating in zip(users, (2, 4, 5, 1), strict=True):
            library.set_opinion(session, user, "production", target, rating, "MY REVIEW" if user == owner else "SECRET")
        session.commit()
    app = AppTest.from_string("""
import streamlit as st
from frontend.views.personal import render_actions
st.session_state["_principal"] = st.session_state.get("who")
render_actions("production", st.session_state.target)
""")
    app.session_state.target = target
    app.session_state.who = auth.Principal(owner, "Reader", is_admin=False)
    app.run()
    assert not app.exception
    assert any(item.value == "MY REVIEW" for item in app.text)
    assert all("SECRET" not in item.value for item in app.text)
    ratings = [item.proto.body for item in app.get("html") if 'class="rating-summary"' in item.proto.body]
    assert len(ratings) == 2
    assert 'Ø <span class="rating-value">3</span>' in ratings[0] and ">#4</span>" in ratings[0]
    assert 'aria-label="Ben &lt;3: 4 von 5 Sternen"' in ratings[1]
    assert any(
        'href="nutzer?name=ben" target="_self" aria-label="Profil von Ben &lt;3">'
        '<span class="production-friend-initial"' in item.proto.body
        for item in app.get("html")
    )
    assert any('href="profil" target="_self" aria-label="Dein Profil"' in item.proto.body for item in app.get("html"))
    monkeypatch.setattr(profile_images, "IMAGE_DIR", tmp_path)
    with Session(app_db) as session:
        image_ref = f"upload:{owner}"
        image_path = profile_images.image_path(image_ref)
        owner_account, friend_account = session.get(User, owner), session.get(User, friend)
        assert image_path is not None and owner_account is not None and friend_account is not None
        image_path.write_bytes(b"test image")
        owner_account.image_url = image_ref
        friend_account.image_url = "google:https://example.org/avatar.png"
        session.commit()
    remote_avatar = Mock(return_value={})
    monkeypatch.setattr(personal, "_REMOTE_AVATAR", remote_avatar)
    app.run()
    html = [item.proto.body for item in app.get("html")]
    assert any('src="data:image/png;base64,dGVzdCBpbWFnZQ=="' in value for value in html)
    assert remote_avatar.call_args.kwargs["data"] == {
        "url": "https://example.org/avatar.png",
        "href": "nutzer?name=ben",
        "label": "Profil von Ben <3",
    }
    image_path.unlink()
    app.run()
    assert any("Profilbild konnte nicht geladen werden" in warning.value for warning in app.warning)
    assert all("Deine Bewertung" not in rating and "PRIVATE REVIEW" not in rating for rating in ratings)
    assert app.feedback[0].value == 1
    assert any(
        item.proto.popover.help == "1 mal gesehen" and item.proto.popover.label == "Gesehen"
        for item in app.get("popover")
    )
    assert any(
        item.proto.popover.help == "Zu einer Liste hinzufügen" and item.proto.popover.label == "Liste"
        for item in app.get("popover")
    )
    assert any("_list button span" in item.proto.body for item in app.get("html"))
    app.session_state.who = None
    app.run()
    assert not app.exception
    ratings = [item.proto.body for item in app.get("html") if 'class="rating-summary"' in item.proto.body]
    assert len(ratings) == 1 and ">#4</span>" in ratings[0]


def test_partial_date_corrections_venue_snapshots_and_undo_are_owner_scoped(session):
    owner, other = _user(session), _user(session, "oidc:other")
    production = Production(name="Touring production", performance_venues={"2026-03-01": "Old venue"})
    session.add(production)
    session.commit()
    first = library.add_visit(session, owner, "production", production.id, "watched", "2020", venue="Old venue")
    second = library.add_visit(session, owner, "production", production.id, "watched", "2020-05")
    library.set_opinion(session, owner, "production", production.id, 4, "Independent")
    session.commit()
    assert library.visit_date_label(first) == "2020"
    assert library.visit_date_label(second) == "05.2020"
    with pytest.raises(ValueError, match="nicht gefunden"):
        library.update_visit(session, other, first.id, None, "Stolen")
    library.update_visit(session, owner, second.id, "2020-05-03", "Small stage")
    library.delete_visit(session, owner, second.id)
    production.performance_venues = {"2026-03-01": "New venue"}
    session.commit()
    state = library.status(session, owner, "production", production.id)
    assert [(visit.id, visit.venue, visit.date_precision) for visit in state["watches"]] == [
        (first.id, "Old venue", "year")
    ]
    assert (state["rating"], state["review"]) == (4, "Independent")
    with pytest.raises(ValueError, match="month"):
        library.update_visit(session, owner, first.id, "2020-13", None)
    assert first.visited_on == dt.date(2020, 1, 1)


def test_rename_and_reorder_list_reject_foreign_owner_and_duplicate_names(session):
    owner, other = _user(session), _user(session, "oidc:other")
    texts = [Text(title=f"Text {index}") for index in range(3)]
    session.add_all(texts)
    session.commit()
    playlist = library.create_playlist(session, owner, "First")
    library.create_playlist(session, owner, "Taken")
    for text in texts:
        library.add_to_playlist(session, owner, playlist.id, "text", text.id)
    with pytest.raises(ValueError, match="nicht gefunden"):
        library.move_playlist_item(session, other, playlist.id, texts[0].id, 1)
    with pytest.raises(ValueError, match="nicht gefunden"):
        library.rename_playlist(session, other, playlist.id, "Stolen")
    with pytest.raises(ValueError, match="vergeben"):
        library.rename_playlist(session, owner, playlist.id, "Taken")
    library.rename_playlist(session, owner, playlist.id, " Renamed ")
    rows = session.exec(
        select(PlaylistItem).where(PlaylistItem.playlist_id == playlist.id).order_by(col(PlaylistItem.position))
    ).all()
    library.move_playlist_item(session, owner, playlist.id, rows[2].entry_id, -1)
    session.commit()
    ordered = session.exec(
        select(PlaylistItem).where(PlaylistItem.playlist_id == playlist.id).order_by(col(PlaylistItem.position))
    ).all()
    assert playlist.name == "Renamed"
    assert [row.entry_id for row in ordered] == [rows[0].entry_id, rows[2].entry_id, rows[1].entry_id]
    assert [row.position for row in ordered] == [0, 1, 2]


def test_personal_export_is_complete_unicode_and_does_not_read_another_account(session):
    owner, other = _user(session), _user(session, "oidc:other")
    text = Text(title="Übersetzung")
    session.add(text)
    session.commit()
    playlist = library.create_playlist(session, owner, "Für später")
    empty = library.create_playlist(session, owner, "Leer")
    library.add_to_playlist(session, owner, playlist.id, "text", text.id)
    library.add_visit(session, owner, "text", text.id, "read", "2020-02", venue="Bücherei")
    library.set_opinion(session, owner, "text", text.id, 5, "Großartig")
    library.set_opinion(session, other, "text", text.id, 1, "OTHER SECRET")
    session.commit()
    data = library.export_personal_data(session, owner)
    encoded = json.dumps(data, ensure_ascii=False)
    assert "Großartig" in encoded and "OTHER SECRET" not in encoded
    assert data["format"] == "abendzettel.personal-data" and data["version"] == 1
    assert data["visits"][0]["date_precision"] == "month"
    assert data["visits"][0]["venue"] == "Bücherei"
    assert data["entries"][0]["rating"] == 5
    assert {row["id"] for row in data["lists"]} == {str(empty.id), str(playlist.id)}
    assert len(data["list_items"]) == 1
    assert not {"username", "password_hash", "email"} & data["profile"].keys()


def test_production_visit_counts_for_text_but_is_not_a_reading(session):
    user = _user(session)
    text = Text(title="Faust")
    translation = Text(title="Faust II")
    production = Production(name="Faust I")
    session.add_all(
        [
            text,
            translation,
            production,
            TextLineage(source_text_id=text.id, derived_text_id=translation.id, relation=LineageRelation.ADAPTATION),
            ProductionText(production_id=production.id, text_id=text.id),
            ProductionText(production_id=production.id, text_id=translation.id),
        ]
    )
    session.commit()
    library.add_visit(session, user, "production", production.id, "watched", None, today=TODAY)
    state = library.status(session, user, "text", text.id)
    assert state["production_watches"] == 1
    assert len(library.stagings(session, text.id, today=TODAY)) == 1
    assert not state["reads"]
    assert state["rating"] is None


def test_other_users_cannot_touch_private_rows(session):
    owner, other = _user(session), _user(session, "oidc:issuer|b")
    text = Text(title="Text")
    session.add(text)
    session.commit()
    library.add_visit(session, owner, "text", text.id, "read", None, today=TODAY)
    playlist = library.create_playlist(session, owner, "Must see")
    visit = session.exec(select(LibraryVisit)).one()
    with pytest.raises(ValueError, match="nicht gefunden"):
        library.delete_visit(session, other, visit.id)
    with pytest.raises(ValueError, match="nicht gefunden"):
        library.add_to_playlist(session, other, playlist.id, "text", text.id)
    with pytest.raises(ValueError, match="nicht gefunden"):
        library.delete_playlist(session, other, playlist.id)
    assert library.status(session, other, "text", text.id)["reads"] == []
    assert library.collection(session, other) == []


def test_mixed_playlist_is_ordered_idempotent_and_deletion_keeps_entries(session):
    user = _user(session)
    text = Text(title="Text")
    production = Production(name="Staging")
    session.add_all([text, production])
    session.commit()
    playlist = library.create_playlist(session, user, "  Must   see ")
    assert playlist.name == "Must see"
    assert library.create_playlist(session, user, "Must see").id == playlist.id
    library.add_to_playlist(session, user, playlist.id, "production", production.id)
    library.add_to_playlist(session, user, playlist.id, "text", text.id)
    library.add_to_playlist(session, user, playlist.id, "production", production.id)
    library.set_opinion(session, user, "text", text.id, 3, None)
    entries = {row["kind"]: row for row in library.collection(session, user)}
    assert entries["production"]["playlists"] == {playlist.id: 0}
    assert entries["text"]["playlists"] == {playlist.id: 1}
    library.delete_playlist(session, user, playlist.id)
    session.flush()
    assert session.exec(select(PlaylistItem)).all() == []
    assert library.status(session, user, "text", text.id)["rating"] == 3


def test_collection_includes_theatre_coordinates_and_shared_card_tags(session):
    owner = _user(session)
    theatre = Organization(name="Theater", address_locality="Köln", latitude=0, longitude=0)
    production = Production(name="Oper", organization=theatre, tags=["Oper"])
    text = Text(title="Text")
    session.add_all([production, text])
    session.commit()
    for kind, target in [("production", production.id), ("text", text.id)]:
        library.set_want(session, owner, kind, target, True)
    rows = {row["kind"]: row for row in library.collection(session, owner)}
    assert rows["production"]["organization_id"] == theatre.id
    assert (rows["production"]["latitude"], rows["production"]["longitude"]) == (0, 0)
    assert rows["production"]["city"] == "Köln"
    assert rows["production"]["card_tags"] == ["Oper"]
    assert rows["text"]["organization_id"] is None
    assert rows["text"]["card_tags"] == []


def test_stagings_cover_family_and_label_premieres(session):
    original = Text(title="Original")
    translation = Text(title="Übersetzung")
    based_on = Text(title="Nach Motiven")
    theatre = Organization(name="Schauspiel", address_locality="Köln", latitude=0, longitude=0)
    session.add_all([original, translation, based_on, theatre])
    session.flush()
    soon = Production(name="Soon", organization_id=theatre.id, premiere="2027-01-10", tags=["Oper"])
    recent = Production(name="Recent", premiere="2026-10-01")
    year = Production(name="Year", premiere="2026")
    old = Production(name="Old", premiere="2019-03-01")
    undated = Production(name="Undated")
    other = Production(name="Other work", premiere="2027-01-01")
    session.add_all(
        [
            TextLineage(
                source_text_id=original.id, derived_text_id=translation.id, relation=LineageRelation.TRANSLATION
            ),
            TextLineage(source_text_id=original.id, derived_text_id=based_on.id, relation=LineageRelation.BASED_ON),
            soon,
            recent,
            year,
            old,
            undated,
            other,
            ProductionText(production_id=soon.id, text_id=translation.id),
            ProductionText(production_id=recent.id, text_id=original.id),
            ProductionText(production_id=year.id, text_id=original.id),
            ProductionText(production_id=old.id, text_id=original.id),
            ProductionText(production_id=undated.id, text_id=original.id),
            ProductionText(production_id=other.id, text_id=based_on.id),
        ]
    )
    session.commit()
    rows = library.stagings(session, original.id, today=TODAY)
    assert [(row["name"], row["status"]) for row in rows] == [
        ("Soon", "upcoming"),
        ("Recent", "recent"),
        ("Year", "recent"),
        ("Old", "past"),
        ("Undated", "unknown"),
    ]
    assert rows[0]["theatre"] == "Schauspiel"
    assert rows[0]["card_tags"] == ["Oper"]
    assert rows[0]["organization_id"] == theatre.id
    assert (rows[0]["latitude"], rows[0]["longitude"]) == (0, 0)
    assert rows[-1]["organization_id"] is None
    assert rows[-1]["latitude"] is None


def test_staging_plans_keep_active_performances_separate_from_premiere_hints(session):
    staged = StagedProduction.model_validate(
        {
            "title": "Scheduled",
            "url": "https://example.org/programme",
            "performance_dates": ["2026-12-20"],
            "schedule": {
                "covered_months": ["2026-12"],
                "events": [
                    {"identifier": "active", "start_date": "2026-12-20"},
                    {"identifier": "cancelled", "start_date": "2026-12-21", "event_status": "EventCancelled"},
                ],
            },
        }
    )
    text = Text(title="Text")
    confirmed = Production(name="Scheduled", performance_dates=staged.performance_dates)
    hint = Production(name="Premiere only", premiere="2026-12")
    unknown = Production(name="Unknown")
    session.add_all([text, confirmed, hint, unknown])
    for production in (confirmed, hint, unknown):
        session.add(ProductionText(production_id=production.id, text_id=text.id))
    session.commit()
    rows = {row["name"]: row for row in library.stagings(session, text.id, today=TODAY)}
    assert rows["Scheduled"]["performance_dates"] == ["2026-12-20"]
    assert rows["Premiere only"]["performance_dates"] == []
    assert rows["Unknown"]["performance_dates"] == []


def test_merge_target_coalesces_without_losing_private_data(session):
    user = _user(session)
    keep, duplicate = Text(title="Keep"), Text(title="Duplicate")
    session.add_all([keep, duplicate])
    session.commit()
    playlist = library.create_playlist(session, user, "Liste")
    library.set_opinion(session, user, "text", keep.id, 4, "Gut")
    library.set_want(session, user, "text", duplicate.id, True)
    library.set_opinion(session, user, "text", duplicate.id, 2, "Anders")
    library.add_visit(session, user, "text", duplicate.id, "read", None, today=TODAY)
    library.add_to_playlist(session, user, playlist.id, "text", duplicate.id)
    library.merge_target(session, "text", duplicate.id, keep.id)
    session.commit()
    (entry,) = session.exec(select(LibraryEntry)).all()
    assert (entry.text_id, entry.want_to_see, entry.rating, entry.review) == (keep.id, True, 4, "Gut\n\nAnders")
    assert len(library.status(session, user, "text", keep.id)["reads"]) == 1
    assert session.exec(select(PlaylistItem.entry_id)).all() == [entry.id]


@pytest.mark.parametrize(
    ("env", "enabled"),
    [("development", True), ("production", False), ("staging", False), (None, False)],
)
def test_dev_auth_requires_explicit_development(monkeypatch, env, enabled):
    monkeypatch.setenv("THEATERDB_DEV_AUTH", "1")
    if env is None:
        monkeypatch.delenv("THEATERDB_ENV", raising=False)
    else:
        monkeypatch.setenv("THEATERDB_ENV", env)
    assert auth.dev_auth_enabled() is enabled


ACTIONS = """
import streamlit as st
from frontend.views.personal import render_actions
st.session_state["_principal"] = st.session_state.get("who")
render_actions("text", st.session_state.target)
"""


@pytest.fixture
def app_db(database, monkeypatch):
    monkeypatch.setattr(personal, "get_session", lambda: Session(database))
    return database


def test_anonymous_actions_nudge_and_write_nothing(app_db):
    with Session(app_db) as session:
        text = Text(title="Text")
        session.add(text)
        session.commit()
        target = text.id
    app = AppTest.from_string(ACTIONS)
    app.session_state.target = target
    app.run()
    assert not app.exception
    assert any("Anmelden, damit" in caption.value for caption in app.caption)
    with Session(app_db) as session:
        assert session.exec(select(LibraryEntry)).all() == []


def test_text_page_shows_description_and_library_actions(monkeypatch):
    monkeypatch.setattr(text_view, "stagings", lambda _: [])
    monkeypatch.setattr(text_view, "source_author_links", lambda _: [])
    monkeypatch.setattr(text_view, "get_text_family_cards", lambda _: [])
    actions = []
    monkeypatch.setattr(text_view, "render_actions", lambda *args: actions.append(args))
    app = AppTest.from_string(
        "from frontend.views.text import render_text_page\n"
        'render_text_page({"id": "text-id", "title": "Text", "description": "Eine Geschichte"})'
    ).run()
    assert not app.exception
    assert any(item.value == "Beschreibung" for item in app.subheader)
    assert any(item.value == "Eine Geschichte" for item in app.markdown)
    assert actions == [("text", "text-id", {})]


def test_signed_in_actions_save_wish_and_stars(app_db):
    with Session(app_db) as session:
        text = Text(title="Text")
        session.add(text)
        session.commit()
        target = text.id
        user = _user(session)
    app = AppTest.from_string(ACTIONS)
    app.session_state.target = target
    app.session_state.who = auth.Principal(user, "Reader", is_admin=False)
    app.run()
    app.button(key=f"want_{user}_{target}").click().run()
    app.feedback[0].set_value(3).run()
    with Session(app_db) as session:
        assert library.status(session, user, "text", target)["rating"] == 4
    app.text_area[0].input("Großartig").run()
    assert not app.exception
    assert any(toast.value == "Gespeichert" for toast in app.toast)
    with Session(app_db) as session:
        entry = session.exec(select(LibraryEntry)).one()
    assert (entry.want_to_see, entry.rating, entry.review) == (True, 4, "Großartig")
    app.feedback[0].set_value(None).run()
    with Session(app_db) as session:
        state = library.status(session, user, "text", target)
        assert (state["rating"], state["review"]) == (None, "Großartig")


def _enter_new_selectbox_option(selectbox, value):
    # AppTest cannot serialize new selectbox options; its wire value is the entered string.
    selectbox.options.append(value)
    selectbox.set_value(value).run()


def test_list_selection_and_creation_save_automatically(app_db):
    with Session(app_db) as session:
        text = Text(title="Text")
        session.add(text)
        session.commit()
        target = text.id
        user = _user(session)
        playlist = library.create_playlist(session, user, "Bestehende Liste")
        playlist_id = playlist.id
        session.commit()
    app = AppTest.from_string(ACTIONS)
    app.session_state.target = target
    app.session_state.who = auth.Principal(user, "Reader", is_admin=False)
    app.run()
    app.selectbox(key=f"list_{user}_{target}_pick").set_value("Bestehende Liste").run()
    with Session(app_db) as session:
        assert library.status(session, user, "text", target)["playlists"] == {playlist_id}
    assert any(toast.value == "Zur Liste hinzugefügt" for toast in app.toast)
    _enter_new_selectbox_option(app.selectbox(key=f"list_{user}_{target}_pick"), "Neue Liste")
    assert not app.exception
    with Session(app_db) as session:
        assert len(library.status(session, user, "text", target)["playlists"]) == 2
    assert app.selectbox(key=f"list_{user}_{target}_pick").value is None
    _enter_new_selectbox_option(app.selectbox(key=f"list_{user}_{target}_pick"), "x" * 101)
    assert any("1 bis 100 Zeichen" in toast.value for toast in app.toast)
    assert app.selectbox(key=f"list_{user}_{target}_pick").value == "x" * 101


def test_rating_controls_stay_in_sync_and_keep_failed_review(app_db, monkeypatch):
    with Session(app_db) as session:
        production = Production(name="Staging")
        session.add(production)
        session.commit()
        target = production.id
        user = _user(session)
    app = AppTest.from_string("""
import streamlit as st
from frontend.views.personal import render_actions, render_card_actions
st.session_state["_principal"] = st.session_state.who
render_actions("production", st.session_state.target)
render_card_actions(st.session_state.target)
""")
    app.session_state.target = target
    app.session_state.who = auth.Principal(user, "Reader", is_admin=False)
    app.run()
    assert app.feedback[0].value is None
    app.text_area[0].input("Mein Eindruck").run()
    assert app.text_area[1].value == "Mein Eindruck"
    app.feedback[1].set_value(4).run()
    assert app.feedback[0].value == 4
    app.feedback[0].set_value(2).run()
    assert app.feedback[1].value == 2
    app.feedback[0].set_value(4).run()
    assert app.feedback[0].value == 4
    with Session(app_db) as session:
        state = library.status(session, user, "production", target)
        assert (state["rating"], state["review"]) == (5, "Mein Eindruck")

    def reject(*args: object) -> None:
        raise ValueError("Speichern fehlgeschlagen")

    monkeypatch.setattr(library, "set_opinion", reject)
    app.text_area[0].input("Noch nicht gespeichert").run()
    assert app.text_area[0].value == "Noch nicht gespeichert"
    assert any(toast.value == "Speichern fehlgeschlagen" for toast in app.toast)
    with Session(app_db) as session:
        assert library.status(session, user, "production", target)["review"] == "Mein Eindruck"


CARD = """
import streamlit as st
from frontend.views.personal import render_card_actions
st.session_state["_principal"] = st.session_state.get("who")
render_card_actions(st.session_state.target)
"""


def test_card_actions_hidden_when_anonymous_and_filled_when_set(app_db):
    with Session(app_db) as session:
        production = Production(name="Staging")
        session.add(production)
        session.commit()
        target = production.id
        user = _user(session)
    app = AppTest.from_string(CARD)
    app.session_state.target = target
    app.run()
    assert not app.button
    app.session_state.who = auth.Principal(user, "Reader", is_admin=False)
    app.run()
    want = app.button(key=f"card_{user}_{target}_want")
    assert want.proto.type == "tertiary"
    style = app.get("html")[0].proto.body
    assert "_seen " not in style and "_want " not in style and "_rating " not in style
    want.click().run()
    assert app.button(key=f"card_{user}_{target}_want").proto.type == "tertiary"
    style = app.get("html")[0].proto.body
    assert "_want " in style
    assert "_rating " not in style
    app.feedback[0].set_value(2).run()
    assert not app.exception
    rating = next(item for item in app.get("popover") if item.proto.popover.help == "3 von 5 Sternen")
    assert rating.proto.popover.type == "tertiary"
    style = app.get("html")[0].proto.body
    assert "_rating " in style
    app.button(key=f"card_{user}_{target}_want").click().run()
    style = app.get("html")[0].proto.body
    assert "_want " not in style
    with Session(app_db) as session:
        assert library.status(session, user, "production", target)["rating"] == 3


def test_seen_card_action_remains_tertiary_after_visit(app_db):
    with Session(app_db) as session:
        production = Production(name="Staging")
        session.add(production)
        session.commit()
        target = production.id
        user = _user(session)
    app = AppTest.from_string(CARD)
    app.session_state.target = target
    app.session_state.who = auth.Principal(user, "Reader", is_admin=False)
    app.run()
    assert any(item.proto.popover.help == "Gesehen" for item in app.get("popover"))
    with Session(app_db) as session:
        library.add_visit(session, user, "production", target, "watched", None, today=TODAY)
        session.commit()
    app.run()
    assert not app.exception
    seen = next(item for item in app.get("popover") if item.proto.popover.help == "1 mal gesehen")
    assert seen.proto.popover.type == "tertiary"
    style = app.get("html")[0].proto.body
    assert "_seen " in style
    assert '_seen button span[aria-hidden="true"][translate="no"]::after' not in style
    assert "_seen button { background:" in style
    delete = next(button for button in app.button if button.help == "Eintrag löschen")
    assert not delete.label and delete.proto.type == "tertiary"
    delete.click().run()
    assert any(toast.value == "Gelöscht" for toast in app.toast)
    with Session(app_db) as session:
        assert not library.status(session, user, "production", target)["watches"]


def test_review_without_rating_fills_star(app_db):
    with Session(app_db) as session:
        production = Production(name="Staging")
        session.add(production)
        session.commit()
        target = production.id
        user = _user(session)
        library.set_opinion(session, user, "production", target, None, "Schön")
        session.commit()
    app = AppTest.from_string(CARD)
    app.session_state.target = target
    app.session_state.who = auth.Principal(user, "Reader", is_admin=False)
    app.run()
    assert not app.exception
    rating = next(item for item in app.get("popover") if item.proto.popover.help == "Bewerten")
    assert rating.proto.popover.type == "tertiary"
    assert "_rating " in app.get("html")[0].proto.body


WHO = """
import streamlit as st
from frontend.auth import current_user
st.session_state.who = current_user()
"""


@pytest.mark.parametrize(("environment", "admin"), [("production", None), ("development", True), (None, None)])
def test_environment_controls_local_admin(app_db, monkeypatch, environment, admin):
    monkeypatch.setattr(auth, "get_session", lambda: Session(app_db))
    if environment is None:
        monkeypatch.delenv("THEATERDB_ENV", raising=False)
    else:
        monkeypatch.setenv("THEATERDB_ENV", environment)
    app = AppTest.from_string(WHO).run()
    assert not app.exception
    who = app.session_state["who"]
    assert (who and who.is_admin) == admin


def test_oidc_identity_wins_over_development_admin(app_db, monkeypatch):
    monkeypatch.setattr(auth, "get_session", lambda: Session(app_db))
    monkeypatch.setattr(auth.st, "user", {"is_logged_in": True, "iss": "issuer", "sub": "reader", "name": "Reader"})
    monkeypatch.setenv("THEATERDB_ENV", "development")
    app = AppTest.from_string(WHO).run()
    assert not app.exception
    who = app.session_state["who"]
    assert who.name == "Reader"
    assert not who.dev
    assert not who.is_admin


COLLECTION = """
import runpy
import streamlit as st
st.session_state["_principal"] = st.session_state.who
runpy.run_path("frontend/views/collection.py")
"""


def _collection_app(app_db, monkeypatch, owner):
    monkeypatch.setattr(user_management, "get_session", lambda: Session(app_db))
    app = AppTest.from_string(COLLECTION)
    app.session_state.who = auth.Principal(owner, "Reader", is_admin=False)
    return app


def test_diary_keeps_repeat_visits_and_opinions_and_filters_map(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
        theatre = Organization(name="Theater", latitude=48, longitude=8)
        production = Production(name="Staging", organization=theatre)
        text = Text(title="Opinion only")
        session.add_all([production, text])
        session.commit()
        library.add_visit(session, owner, "production", production.id, "watched", TODAY)
        library.add_visit(session, owner, "production", production.id, "watched", TODAY - dt.timedelta(days=1))
        library.add_visit(session, owner, "production", production.id, "watched", None)
        library.set_opinion(session, owner, "text", text.id, 1, "Private review")
        session.commit()
    maps = []
    monkeypatch.setattr(text_view, "_render_staging_map", lambda rows, *args, **kwargs: maps.append(rows))
    app = _collection_app(app_db, monkeypatch, owner)
    app.query_params["tab"] = "tagebuch"
    app.run()
    assert not app.exception
    assert [tab.label for tab in app.tabs] == [
        "Merkliste :gray-badge[0]",
        "Tagebuch :gray-badge[4]",
        "Listen :gray-badge[2]",
    ]
    assert len(maps[-1]) == 3
    assert len({row["id"] for row in maps[-1]}) == 3
    assert any(item.value == "Private review" for item in app.text)
    html = "\n".join(item.proto.body for item in app.get("html"))
    assert "diary-date-right" in html and "diary-date-left" in html
    assert html.count('<p class="diary-date ') == 2
    assert TODAY.strftime("%d.%m.%Y") in html
    assert any(heading.value == "Ohne Datum" for heading in app.subheader)
    app.multiselect(key="diary_year").set_value([TODAY.year]).run()
    assert not app.exception
    assert len(maps[-1]) == 2
    assert not any(heading.value == "Ohne Datum" for heading in app.subheader)
    assert not any(item.value == "Private review" for item in app.text)
    app.button(key="diary_filters__reset").click().run()
    app.text_input(key="diary_search").input("Opinion only").run()
    assert not app.exception
    assert maps[-1] == []
    assert any(item.value == "Private review" for item in app.text)


@pytest.mark.parametrize("kind", ["production", "text"])
def test_collection_add_search_logs_watch_or_read(app_db, monkeypatch, kind):
    with Session(app_db) as session:
        owner = _user(session)
        target = Production(name="Found") if kind == "production" else Text(title="Found")
        session.add(target)
        session.commit()
        target_id = target.id
    monkeypatch.setattr(
        public_data,
        "catalog_page",
        lambda *args, **kwargs: ([{"id": str(target_id), "name": "Found", "title": "Found"}], 1),
    )
    app = _collection_app(app_db, monkeypatch, owner).run()
    app.segmented_control(key="collection_add_kind").set_value(kind)
    app.text_input(key="collection_add_search").input("Found").run()
    app.selectbox(key=f"collection_add_target_{kind}").set_value(str(target_id)).run()
    app.date_input[0].set_value(TODAY)
    next(button for button in app.button if button.label == "Speichern").click().run()
    assert not app.exception
    with Session(app_db) as session:
        state = library.status(session, owner, kind, target_id)
        assert len(state["watches" if kind == "production" else "reads"]) == 1
        assert state["watches" if kind == "production" else "reads"][0].visited_on == TODAY
    assert app.tabs[1].label == "Tagebuch :gray-badge[1]"


def test_collection_visit_duplicate_warning_correction_and_undo(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
        production = Production(name="Found")
        session.add(production)
        session.commit()
        target = production.id
        original = library.add_visit(session, owner, "production", target, "watched", TODAY)
        original_id = original.id
        session.commit()
    monkeypatch.setattr(
        public_data,
        "catalog_page",
        lambda *args, **kwargs: (
            [{"id": str(target), "name": "Found"}],
            1,
        ),
    )
    app = _collection_app(app_db, monkeypatch, owner).run()
    app.text_input(key="collection_add_search").input("Found").run()
    app.selectbox(key="collection_add_target_production").set_value(str(target)).run()
    key = f"collection_add_watched_{owner}_{target}"
    app.date_input(key=f"{key}_date").set_value(TODAY).run()
    assert any("schon eingetragen" in warning.value for warning in app.warning)
    app.button(key=f"{key}_submit").click().run()
    assert not app.exception
    assert app.session_state["collection_tabs"] == "Tagebuch :gray-badge[2]"
    assert any("separat gespeichert" in warning.value for warning in app.warning)
    app.button(key="collection_undo_visit").click().run()
    assert not app.exception
    with Session(app_db) as session:
        [visit] = library.status(session, owner, "production", target)["watches"]
        assert visit.id == original_id
    edit_key = f"timeline_edit_{original_id}"
    app.selectbox(key=f"{edit_key}_precision").set_value("month").run()
    app.text_input(key=f"{edit_key}_venue").input("Nebenbühne").run()
    app.button(key=f"{edit_key}_save").click().run()
    assert not app.exception
    with Session(app_db) as session:
        visit = session.get(LibraryVisit, original_id)
        assert visit is not None and visit.visited_on is not None
        assert (visit.date_precision, visit.venue, visit.visited_on.day) == ("month", "Nebenbühne", 1)


def test_new_historical_visit_reveals_its_page_in_a_long_diary(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
        production = Production(name="Found")
        session.add(production)
        session.commit()
        target = production.id
        for index in range(21):
            library.add_visit(session, owner, "production", target, "watched", TODAY - dt.timedelta(days=index))
        session.commit()
    monkeypatch.setattr(
        public_data,
        "catalog_page",
        lambda *args, **kwargs: (
            [{"id": str(target), "name": "Found"}],
            1,
        ),
    )
    app = _collection_app(app_db, monkeypatch, owner).run()
    app.text_input(key="collection_add_search").input("Found").run()
    app.selectbox(key="collection_add_target_production").set_value(str(target)).run()
    key = f"collection_add_watched_{owner}_{target}"
    app.date_input(key=f"{key}_date").set_value(dt.date(2020, 5, 1)).run()
    app.button(key=f"{key}_submit").click().run()
    assert not app.exception
    assert app.number_input(key="diary_page").value == 2
    assert any("01.05.2020" in item.proto.body for item in app.get("html"))


def test_collection_search_labels_disambiguate_editions_and_link_missing_results(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
    results = [
        {
            "id": "00000000-0000-0000-0000-000000000001",
            "title": "Same",
            "languages": ["de"],
            "published": "2020-01-01",
            "published_precision": "year",
            "contributions": [{"role": "author", "person": {"name": "Anna"}}],
        },
        {
            "id": "00000000-0000-0000-0000-000000000002",
            "title": "Same",
            "languages": ["en"],
            "contributions": [{"role": "author", "person": {"name": "Ben"}}],
        },
    ]
    monkeypatch.setattr(public_data, "catalog_page", lambda *args, **kwargs: (results, 40))
    app = _collection_app(app_db, monkeypatch, owner).run()
    app.segmented_control(key="collection_add_kind").set_value("text")
    app.text_input(key="collection_add_search").input("Same").run()
    labels = app.selectbox(key="collection_add_target_text").options
    assert "Anna" in labels[0] and "de" in labels[0] and "2020" in labels[0]
    assert "Ben" in labels[1] and "en" in labels[1] and labels[0] != labels[1]
    assert any(link.proto.url == "texte?q=Same" for link in app.get("link_button"))
    monkeypatch.setattr(public_data, "catalog_page", lambda *args, **kwargs: ([], 0))
    app.run()
    assert any("Keine Treffer" in caption.value for caption in app.caption)
    assert any(link.proto.url == "texte?q=Same" for link in app.get("link_button"))


def test_login_intent_is_a_validated_destination_not_a_write(app_db, monkeypatch):
    monkeypatch.setattr(
        auth,
        "_LOGIN_RETURN",
        lambda **kwargs: {
            "intent": {
                "kind": "production",
                "target": "invalid",
                "action": "Merken",
            }
        },
    )
    app = AppTest.from_string("from frontend.auth import restore_login_intent\nrestore_login_intent()").run()
    assert not app.exception
    assert any("ungültig" in warning.value for warning in app.warning)
    with Session(app_db) as session:
        assert session.exec(select(LibraryEntry)).all() == []
    target = "00000000-0000-0000-0000-000000000001"
    monkeypatch.setattr(
        auth,
        "_LOGIN_RETURN",
        lambda **kwargs: {
            "intent": {
                "kind": "text",
                "target": target,
                "action": "Gelesen",
            }
        },
    )
    app = AppTest.from_string(
        "import streamlit as st\nfrom frontend.auth import restore_login_intent\n"
        "st.session_state.returned = restore_login_intent()"
    ).run()
    assert app.session_state["returned"] == {"kind": "text", "target": target, "action": "Gelesen"}
    app.run()
    assert app.session_state["returned"] is None


@pytest.mark.parametrize("intent", ["not an object", {"kind": []}, {"kind": "text", "action": []}])
def test_malformed_login_intents_fail_explicitly(monkeypatch, intent):
    monkeypatch.setattr(auth, "_LOGIN_RETURN", lambda **kwargs: {"intent": intent})
    app = AppTest.from_string("from frontend.auth import restore_login_intent\nrestore_login_intent()").run()
    assert not app.exception
    assert any("ungültig" in warning.value for warning in app.warning)


def test_diary_filters_and_failed_review_draft_survive_tab_changes(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
        production = Production(name="Found")
        session.add(production)
        session.commit()
        target = production.id
        visit = library.add_visit(session, owner, "production", target, "watched", TODAY)
        visit_id = visit.id
        session.commit()
    app = _collection_app(app_db, monkeypatch, owner)
    app.query_params["tab"] = "tagebuch"
    app.run()
    app.text_input(key="diary_search").input("Found").run()

    def reject(*args: object) -> None:
        raise ValueError("Speichern fehlgeschlagen")

    monkeypatch.setattr(library, "set_opinion", reject)
    review_key = f"visit-{visit_id}_opinion_{owner}_{target}_review"
    app.text_area(key=review_key).input("Ungespeicherter Entwurf").run()
    assert any("fehlgeschlagen" in error.value for error in app.error)
    app.query_params["tab"] = "merkliste"
    app.run()
    app.query_params["tab"] = "tagebuch"
    app.run()
    assert not app.exception
    assert app.text_input(key="diary_search").value == "Found"
    assert app.text_area(key=review_key).value == "Ungespeicherter Entwurf"
    with Session(app_db) as session:
        assert library.status(session, owner, "production", target)["review"] is None


def test_collection_card_adds_list_and_rating_without_leaving_diary(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
        production = Production(name="Staging")
        session.add(production)
        session.commit()
        target_id = production.id
        library.add_visit(session, owner, "production", target_id, "watched", TODAY)
        session.commit()
    monkeypatch.setattr(text_view, "_render_staging_map", lambda *args, **kwargs: None)
    app = _collection_app(app_db, monkeypatch, owner)
    app.query_params["tab"] = "tagebuch"
    app.run()
    app.feedback[0].set_value(0).run()
    _enter_new_selectbox_option(
        next(field for field in app.selectbox if field.label == "Liste suchen oder erstellen"), "Favorites"
    )
    assert not app.exception
    assert app.session_state["collection_tabs"] == "Tagebuch :gray-badge[1]"
    assert app.tabs[2].label == "Listen :gray-badge[3]"
    with Session(app_db) as session:
        state = library.status(session, owner, "production", target_id)
        assert state["rating"] == 1
        assert len(state["playlists"]) == 3


def test_collection_bookmark_is_only_action_that_removes_wish(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
        production = Production(name="Staging")
        session.add(production)
        session.commit()
        target_id = production.id
        library.set_want(session, owner, "production", target_id, True)
        session.commit()
    app = _collection_app(app_db, monkeypatch, owner).run()
    assert not any(button.label == "Nicht mehr merken" for button in app.button)
    controls = app.get("popover")
    assert {item.proto.popover.help for item in controls} >= {
        "Gesehen",
        "Bewerten",
        "Zu einer Liste hinzufügen",
    }
    assert all(item.proto.popover.type == "tertiary" for item in controls)
    next(button for button in app.button if "watched_" in (button.key or "")).click().run()
    app.feedback[0].set_value(2).run()
    with Session(app_db) as session:
        assert library.status(session, owner, "production", target_id)["want"]
    display = next(item.proto.body for item in app.get("html") if "Deine Bewertung: 3 von 5 Sternen" in item.proto.body)
    assert display.count("width:1em;height:1em") == 5
    assert display.count('data-filled="true"') == 3
    assert display.count('data-filled="false"') == 2
    next(button for button in app.button if (button.key or "").endswith("_want")).click().run()
    assert not app.exception
    assert app.tabs[0].label == "Merkliste :gray-badge[0]"
    with Session(app_db) as session:
        state = library.status(session, owner, "production", target_id)
        assert not state["want"]
        assert state["rating"] == 3
        assert len(state["watches"]) == 1


def test_collection_url_tab_survives_count_changes(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
    app = _collection_app(app_db, monkeypatch, owner)
    app.query_params["tab"] = "listen"
    app.run()
    assert app.session_state["collection_tabs"] == "Listen :gray-badge[0]"
    app.text_input[1].input("New list")
    next(button for button in app.button if button.label == "Anlegen").click().run()
    assert not app.exception
    assert app.session_state["collection_tabs"] == "Listen :gray-badge[1]"
    assert app.query_params["tab"] == "listen"


def test_list_detail_card_icons_reorder_and_remove_membership_only(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
        texts = [Text(title="First"), Text(title="Second")]
        session.add_all(texts)
        session.commit()
        targets = [text.id for text in texts]
        playlist = library.create_playlist(session, owner, "Favorites")
        playlist_id = playlist.id
        for target in targets:
            library.set_want(session, owner, "text", target, True)
            library.add_to_playlist(session, owner, playlist_id, "text", target)
        library.set_opinion(session, owner, "text", targets[0], 4, None)
        library.add_visit(session, owner, "text", targets[0], "read", TODAY)
        session.commit()
        entry_ids = [
            session.exec(select(LibraryEntry.id).where(LibraryEntry.text_id == target)).one() for target in targets
        ]
    app = _collection_app(app_db, monkeypatch, owner)
    app.query_params["tab"] = "listen"
    app.run()
    assert not app.exception
    for entry_id in entry_ids:
        card = next(
            row for row in app.get("flex_container") if row.key == f"production-card-list-{playlist_id}-{entry_id}"
        )
        controls = [
            button
            for button in card.get("button")
            if button.key
            in {f"move_{playlist_id}_{entry_id}_-1", f"move_{playlist_id}_{entry_id}_1", f"rm_{playlist_id}_{entry_id}"}
        ]
        assert len(controls) == 3
        assert {button.help for button in controls} == {"Nach oben", "Nach unten", "Aus dieser Liste entfernen"}
        assert all(not button.proto.label and button.proto.type == "tertiary" for button in controls)
    assert app.button(key=f"move_{playlist_id}_{entry_ids[0]}_-1").disabled
    assert app.button(key=f"move_{playlist_id}_{entry_ids[1]}_1").disabled
    app.button(key=f"move_{playlist_id}_{entry_ids[0]}_1").click().run()
    assert not app.exception
    assert app.button(key=f"move_{playlist_id}_{entry_ids[1]}_-1").disabled
    app.button(key=f"move_{playlist_id}_{entry_ids[0]}_-1").click().run()
    assert not app.exception
    assert app.button(key=f"move_{playlist_id}_{entry_ids[0]}_-1").disabled
    app.button(key=f"rm_{playlist_id}_{entry_ids[0]}").click().run()
    assert not app.exception
    assert app.button(key=f"move_{playlist_id}_{entry_ids[1]}_-1").disabled
    assert app.button(key=f"move_{playlist_id}_{entry_ids[1]}_1").disabled
    with Session(app_db) as session:
        state = library.status(session, owner, "text", targets[0])
        assert not state["playlists"]
        assert state["want"] and state["rating"] == 4 and len(state["reads"]) == 1
    for tab in ("merkliste", "tagebuch"):
        app.query_params["tab"] = tab
        app.run()
        assert not app.exception
        assert not any((button.key or "").startswith(("move_", "rm_")) for button in app.button)


def test_automatic_list_ui_is_read_only_and_custom_list_visibility_saves(app_db, monkeypatch):
    with Session(app_db) as session:
        owner = _user(session)
        production = Production(name="Protected production")
        session.add(production)
        session.commit()
        library.set_opinion(session, owner, "production", production.id, 4, "Private")
        custom = library.create_playlist(session, owner, "Custom")
        custom_id = custom.id
        automatic = [row.id for row in library.playlists(session, owner) if row.system_kind]
        session.commit()
    app = _collection_app(app_db, monkeypatch, owner)
    app.query_params["tab"] = "listen"
    app.run()
    assert not app.exception
    for playlist_id in automatic:
        assert not any(field.key == f"rename_{playlist_id}" for field in app.text_input)
        assert not any(toggle.key == f"public_list_{playlist_id}" for toggle in app.toggle)
        assert not any(
            (button.key or "").startswith((f"move_{playlist_id}_", f"rm_{playlist_id}_", f"del_list_{playlist_id}"))
            for button in app.button
        )
    pickers = [field for field in app.selectbox if field.label == "Liste suchen oder erstellen"]
    assert pickers and all("Angeschaut" not in field.options and "Bewertet" not in field.options for field in pickers)
    app.toggle(key=f"public_list_{custom_id}").set_value(True).run()
    assert not app.exception
    with Session(app_db) as session:
        assert session.exec(select(Playlist).where(Playlist.id == custom_id)).one().show_on_profile
    app.toggle(key=f"public_list_{custom_id}").set_value(False).run()
    assert not app.exception
    with Session(app_db) as session:
        assert not session.exec(select(Playlist).where(Playlist.id == custom_id)).one().show_on_profile
