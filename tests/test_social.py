import datetime as dt

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from backend import library, social
from backend.models import (
    Achievement,
    Friendship,
    Organization,
    OrganizationFollow,
    Outing,
    OutingGuest,
    Production,
    ProductionTag,
    Tag,
    TagLayer,
    TagOrigin,
    TagStatus,
    User,
)

TODAY = dt.date(2026, 12, 13)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _user(session, key, handle, *, share=False):
    user = library.find_or_create_user(session, key, None)
    social.update_profile(session, user.id, handle, "", share)
    session.commit()
    return user.id


def _production(session, name="Hamlet", *, tags=(), dates=(), organization=None):
    production = Production(name=name, performance_dates=list(dates), organization_id=organization)
    session.add(production)
    session.flush()
    for code in tags:
        if session.get(Tag, code) is None:
            session.add(Tag(code=code, label=code, layer=TagLayer.PROFILE, facet="form"))
        session.add(
            ProductionTag(
                production_id=production.id, tag_code=code, status=TagStatus.PUBLISHED, origin=TagOrigin.MANUAL
            )
        )
    session.commit()
    return production.id


def test_handle_is_validated_unique_and_case_insensitive(session):
    _user(session, "oidc:a", "Anna_1")
    b = library.find_or_create_user(session, "oidc:b", None).id
    with pytest.raises(ValueError, match="vergeben"):
        social.update_profile(session, b, "@ANNA_1", "", False)
    with pytest.raises(ValueError, match="Nutzername"):
        social.update_profile(session, b, "a b", "", False)


def test_public_profile_exposes_only_chosen_fields_and_earned_achievements(session):
    user = _user(session, "oidc:secret", "anna")
    social.update_profile(session, user, "anna", "Anna", False, "Theaterfan", "https://example.org/avatar.png")
    session.add(Achievement(title="First visit", metric="visits", threshold=1))
    production = _production(session)
    library.add_visit(session, user, "production", production, "watched", TODAY)
    library.set_opinion(session, user, "production", production, 5, "SECRET REVIEW")
    session.commit()
    profile = social.public_profile(session, "@ANNA")
    assert profile == {
        "handle": "anna",
        "name": "Anna",
        "bio": "Theaterfan",
        "image_url": "https://example.org/avatar.png",
        "achievements": [{"title": "First visit", "description": None}],
        "lists": [
            {"name": name, "items": [{"kind": "production", "target_id": production, "title": "Hamlet"}]}
            for name in ("Angeschaut", "Bewertet")
        ],
    }
    assert "SECRET" not in str(profile) and "oidc:" not in str(profile)
    assert social.public_profile(session, "unknown") is None
    social.update_profile(session, user, "", "Anna", False)
    assert social.public_profile(session, "anna") is None
    social.update_profile(session, user, "anna", "Anna", False)
    session.get(User, user).is_active = False
    session.flush()
    assert social.public_profile(session, "anna") is None


def test_profile_lists_publish_only_selected_titles_and_follow_rating_changes(session):
    owner = _user(session, "oidc:owner", "anna")
    other = _user(session, "oidc:other", "other")
    watched = _production(session, "Seen production")
    private = _production(session, "PRIVATE TITLE")
    foreign = _production(session, "OTHER USER TITLE")
    library.set_opinion(session, owner, "production", watched, 2, "SECRET REVIEW")
    custom = library.create_playlist(session, owner, "Favourites")
    library.add_to_playlist(session, owner, custom.id, "production", private)
    foreign_list = library.create_playlist(session, other, "Other list")
    library.add_to_playlist(session, other, foreign_list.id, "production", foreign)
    library.set_playlist_public(session, other, foreign_list.id, True)
    session.commit()
    initial = social.public_profile(session, "anna")
    assert initial is not None
    assert {row["name"] for row in initial["lists"]} == {"Angeschaut", "Bewertet"}
    assert not any(value in str(initial) for value in ("SECRET REVIEW", "PRIVATE TITLE", "OTHER USER TITLE"))
    library.set_playlist_public(session, owner, custom.id, True)
    session.commit()
    published = social.public_profile(session, "anna")
    assert published is not None
    [visible] = [row for row in published["lists"] if row["name"] == "Favourites"]
    assert visible["items"] == [{"kind": "production", "target_id": private, "title": "PRIVATE TITLE"}]
    assert all(set(item) == {"kind", "target_id", "title"} for row in published["lists"] for item in row["items"])
    library.set_playlist_public(session, owner, custom.id, False)
    library.set_opinion(session, owner, "production", watched, None, None)
    session.commit()
    cleared = social.public_profile(session, "anna")
    assert cleared is not None
    lists = {row["name"]: row["items"] for row in cleared["lists"]}
    assert set(lists) == {"Angeschaut", "Bewertet"}
    assert lists["Angeschaut"] and not lists["Bewertet"]
    assert "OTHER USER TITLE" not in str(lists)


@pytest.mark.parametrize("image", ["http://example.org/p.png", "javascript:alert(1)", "https://a:b@example.org/p.png"])
def test_profile_rejects_unsafe_image_urls(session, image):
    user = _user(session, "oidc:a", "anna")
    with pytest.raises(ValueError, match="HTTPS"):
        social.update_profile(session, user, "anna", "", False, "", image)


def test_reverse_request_accepts_and_feed_respects_sharing(session):
    a = _user(session, "oidc:a", "anna")
    b = _user(session, "oidc:b", "ben")
    assert social.request_friend(session, a, "ben") == "requested"
    assert social.request_friend(session, b, "anna") == "accepted"
    session.commit()
    assert social.friend_ids(session, a) == {b}
    production = _production(session)
    library.add_visit(session, b, "production", production, "watched", TODAY, today=TODAY)
    library.set_opinion(session, b, "production", production, 4, "secret review")
    session.commit()

    assert social.feed(session, a, today=TODAY) == []  # Ben has not opted in
    social.update_profile(session, b, "ben", "Ben", True)
    session.commit()
    [event] = social.feed(session, a, today=TODAY)
    assert (event["who"], event["kind"], event["rating"]) == ("Ben", "watched", 4)
    assert "secret review" not in str(event)


def test_production_friend_ratings_exclude_private_pending_inactive_and_nonfriends(session):
    owner = _user(session, "oidc:owner", "anna")
    friend = _user(session, "oidc:friend", "ben", share=True)
    private = _user(session, "oidc:private", "private")
    stranger = _user(session, "oidc:stranger", "stranger", share=True)
    pending = _user(session, "oidc:pending", "pending", share=True)
    inactive = _user(session, "oidc:inactive", "inactive", share=True)
    for user, handle in ((friend, "ben"), (private, "private"), (inactive, "inactive")):
        social.request_friend(session, user, "anna")
        social.request_friend(session, owner, handle)
    social.request_friend(session, owner, "pending")
    production = _production(session)
    other = _production(session, "Other production")
    for user, rating in ((owner, 3), (friend, 4), (private, 5), (stranger, 2), (pending, 1), (inactive, 1)):
        library.set_opinion(session, user, "production", production, rating, "SECRET REVIEW")
    library.set_opinion(session, friend, "production", other, 5, None)
    session.get(User, inactive).is_active = False
    session.commit()

    assert social.friend_ratings(session, owner, production) == [("@ben", 4, "ben", None)]
    assert social.friend_ratings(session, owner, other) == [("@ben", 5, "ben", None)]
    assert social.friend_ratings(session, stranger, production) == []
    session.get(User, friend).image_url = "google:https://example.org/avatar.png"
    session.flush()
    assert social.friend_ratings(session, owner, production) == [
        ("@ben", 4, "ben", "google:https://example.org/avatar.png")
    ]
    session.get(User, friend).handle = None
    session.flush()
    assert social.friend_ratings(session, owner, production) == [("Unbenannt", 4, None, None)]
    assert library.rating_summary(session, "production", production) == (3.0, 5)
    session.get(User, friend).share_with_friends = False
    session.flush()
    assert social.friend_ratings(session, owner, production) == []
    session.get(User, friend).share_with_friends = True
    library.set_opinion(session, friend, "production", production, None, "Still private")
    assert social.friend_ratings(session, owner, production) == []


def test_spartenhopping_is_earned_on_the_visit_completing_all_forms(session):
    user = _user(session, "oidc:a", "anna")
    session.add(Achievement(title="Spartenhopping", metric="forms", tags=["form.oper", "form.tanz"], threshold=2))
    for day, code in ((1, "form.oper"), (2, "form.oper"), (5, "form.tanz")):
        production = _production(session, f"P{day}", tags=[code])
        library.add_visit(session, user, "production", production, "watched", dt.date(2026, 3, day), today=TODAY)
    session.commit()
    [row] = social.achievements(session, {user})[user]
    assert (row["progress"], row["earned_on"]) == (2, dt.date(2026, 3, 5))


def test_rating_marks_seen_and_repeat_visits_do_not_duplicate_the_rating(session):
    a = _user(session, "oidc:a", "anna")
    b = _user(session, "oidc:b", "ben", share=True)
    social.request_friend(session, a, "ben")
    social.request_friend(session, b, "anna")
    production = _production(session)
    library.set_opinion(session, b, "production", production, 4, "Never in the feed")
    session.commit()
    today = dt.date.today()
    [event] = social.feed(session, a, today=today)
    assert (event["kind"], event["rating"]) == ("watched", 4)
    assert "Never in the feed" not in str(event)
    for days in (1, 2):
        library.add_visit(session, b, "production", production, "watched", today - dt.timedelta(days=days))
    session.commit()
    events = social.feed(session, a, today=today)
    assert len(events) == 3
    assert [event["rating"] for event in events] == [4, None, None]
    library.set_opinion(session, b, "production", production, None, "Keep private")
    session.commit()
    assert all(event["rating"] is None for event in social.feed(session, a, today=today))


def test_upcoming_combines_watchlist_and_follows_without_seen_productions(session):
    a = _user(session, "oidc:a", "anna")
    b = _user(session, "oidc:b", "ben", share=True)
    social.request_friend(session, a, "ben")
    social.request_friend(session, b, "anna")
    theatre = Organization(name="Schauspielhaus")
    session.add(theatre)
    session.commit()
    wished = _production(session, "Wished", dates=["2026-12-20T19:30", "2026-10-01"])
    new = _production(session, "New", dates=["2026-12-30"], organization=theatre.id)
    seen = _production(session, "Seen", dates=["2026-12-24"], organization=theatre.id)
    _production(session, "Far", dates=["2027-06-01"], organization=theatre.id)
    social.set_follow(session, a, theatre.id, True)
    library.set_want(session, a, "production", wished, True)
    library.set_want(session, b, "production", wished, True)
    library.add_visit(session, a, "production", seen, "watched", TODAY, today=TODAY)
    session.commit()

    rows = social.upcoming(session, a, today=TODAY)
    assert [(row["production_id"], row["dates"], row["friends"]) for row in rows] == [
        (wished, ["2026-12-20T19:30"], ["@ben"]),
        (new, ["2026-12-30"], []),
    ]


def test_watchlist_of_non_sharing_friends_stays_hidden_even_with_same_name(session):
    a = _user(session, "oidc:a", "anna")
    sharing = _user(session, "oidc:b", "ben", share=True)
    private = _user(session, "oidc:c", "ben2")
    for friend, handle in ((sharing, "ben"), (private, "ben2")):
        social.request_friend(session, a, handle)
        social.request_friend(session, friend, "anna")
        social.update_profile(session, friend, handle, "Ben", friend == sharing)
    production = _production(session)
    library.set_want(session, sharing, "production", production, True)
    library.set_want(session, private, "production", production, True)
    session.commit()

    assert social.friends_wanting(session, a, [production]) == {production: {sharing: "Ben"}}


def test_outings_need_friends_and_are_cleaned_up(session):
    a = _user(session, "oidc:a", "anna")
    b = _user(session, "oidc:b", "ben")
    stranger = _user(session, "oidc:c", "carla")
    production = _production(session)
    with pytest.raises(ValueError, match="Freunde"):
        social.create_outing(session, a, production, None, None, [stranger])
    social.request_friend(session, a, "ben")
    social.request_friend(session, b, "anna")
    outing = social.create_outing(session, a, production, "2026-12-20T19:30", "Foyer", [b])
    social.answer_outing(session, b, outing.id, "accepted")
    session.commit()
    assert social.outings(session, b)[0]["guests"] == [("@ben", "accepted")]

    friendship = session.exec(select(Friendship)).one()
    social.remove_friend(session, b, friendship.id)
    session.commit()
    assert social.outings(session, b) == []

    social.set_follow(session, a, _org(session), True)
    library.delete_account(session, a)
    session.commit()
    assert not session.exec(select(Outing)).all()
    assert not session.exec(select(OutingGuest)).all()
    assert not session.exec(select(OrganizationFollow)).all()


def _org(session):
    organization = Organization(name="Haus")
    session.add(organization)
    session.commit()
    return organization.id


def test_merge_moves_follows_without_duplicates(session):
    a = _user(session, "oidc:a", "anna")
    b = _user(session, "oidc:b", "ben")
    target, duplicate = _org(session), _org(session)
    social.set_follow(session, a, target, True)
    social.set_follow(session, a, duplicate, True)
    social.set_follow(session, b, duplicate, True)
    session.commit()
    social.merge_target(session, "organization", duplicate, target)
    rows = session.exec(select(OrganizationFollow)).all()
    assert sorted((row.user_id, row.organization_id) for row in rows) == sorted([(a, target), (b, target)])
