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
    }
    assert "SECRET" not in str(profile) and "oidc:" not in str(profile)
    assert social.public_profile(session, "unknown") is None
    social.update_profile(session, user, "", "Anna", False)
    assert social.public_profile(session, "anna") is None
    social.update_profile(session, user, "anna", "Anna", False)
    session.get(User, user).is_active = False
    session.flush()
    assert social.public_profile(session, "anna") is None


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


def test_spartenhopping_is_earned_on_the_visit_completing_all_forms(session):
    user = _user(session, "oidc:a", "anna")
    session.add(Achievement(title="Spartenhopping", metric="forms", tags=["form.oper", "form.tanz"], threshold=2))
    for day, code in ((1, "form.oper"), (2, "form.oper"), (5, "form.tanz")):
        production = _production(session, f"P{day}", tags=[code])
        library.add_visit(session, user, "production", production, "watched", dt.date(2026, 3, day), today=TODAY)
    session.commit()
    [row] = social.achievements(session, {user})[user]
    assert (row["progress"], row["earned_on"]) == (2, dt.date(2026, 3, 5))


def test_rating_only_activity_and_repeat_visits_do_not_duplicate_the_rating(session):
    a = _user(session, "oidc:a", "anna")
    b = _user(session, "oidc:b", "ben", share=True)
    social.request_friend(session, a, "ben")
    social.request_friend(session, b, "anna")
    production = _production(session)
    library.set_opinion(session, b, "production", production, 4, "Never in the feed")
    session.commit()
    today = dt.date.today()
    [event] = social.feed(session, a, today=today)
    assert (event["kind"], event["rating"]) == ("rating", 4)
    assert "Never in the feed" not in str(event)
    for days in (1, 2):
        library.add_visit(session, b, "production", production, "watched", today - dt.timedelta(days=days))
    session.commit()
    events = social.feed(session, a, today=today)
    assert len(events) == 2
    assert [event["rating"] for event in events] == [4, None]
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
