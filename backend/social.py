"""Profiles, friends, followed theatres, shared outings, achievements and the friends feed.

Diaries are private by default: friends only see visits, individual stars and wishes of users who
enabled `share_with_friends`. A chosen handle publishes the profile, earned achievements and public
list titles, never diary details or reviews. Feed and achievements are derived from the
diary on every read, so deleting a visit or turning sharing off takes effect immediately.
Every function takes the authenticated user's ID and scopes writes to it. Callers commit.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, delete, select

from backend.date_precision import performance_date
from backend.models import (
    Achievement,
    Friendship,
    LibraryEntry,
    LibraryVisit,
    Organization,
    OrganizationFollow,
    Outing,
    OutingGuest,
    Production,
    ProductionTag,
    TagStatus,
    Text,
    User,
)
from backend.profile_images import image_path

HANDLE = re.compile(r"[a-z0-9][a-z0-9_.]{2,29}")
NOTE_LIMIT = 500
FEED_DAYS = 90
FEED_LIMIT = 50
UPCOMING_DAYS = 60


def public_name(user: User) -> str:
    """What friends see: the chosen display name, else the handle."""
    return user.display_name or (f"@{user.handle}" if user.handle else "Unbenannt")


def _normalize_handle(value: str) -> str:
    return value.strip().removeprefix("@").casefold()


def update_profile(
    session: Session,
    user_id: uuid.UUID,
    handle: str,
    display_name: str,
    share_with_friends: bool,
    bio: str = "",
    image_url: str = "",
) -> None:
    """Set the public handle (unique, lowercase), display name and sharing preference."""
    user = session.get(User, user_id)
    if user is None:
        raise ValueError("Konto nicht gefunden.")
    handle = _normalize_handle(handle)
    if handle and not HANDLE.fullmatch(handle):
        raise ValueError("Nutzername: 3-30 Zeichen, Kleinbuchstaben, Ziffern, Punkt oder Unterstrich.")
    display_name = " ".join(display_name.split())
    if len(display_name) > 80:
        raise ValueError("Anzeigename ist länger als 80 Zeichen.")
    bio, image_url = bio.strip(), image_url.strip()
    if len(bio) > 500:
        raise ValueError("Beschreibung ist länger als 500 Zeichen.")
    if image_url.startswith("upload:"):
        image_path(image_url)
    elif image_url:
        url = urlsplit(image_url.removeprefix("google:"))
        if len(image_url) > 2000 or url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("Profilbild braucht eine öffentliche HTTPS-Bildadresse ohne Zugangsdaten.")
    if handle and session.exec(select(User.id).where(User.handle == handle, User.id != user_id)).first():
        raise ValueError("Dieser Nutzername ist schon vergeben.")
    user.handle, user.display_name, user.share_with_friends = handle or None, display_name or None, share_with_friends
    user.bio, user.image_url = bio or None, image_url or None
    session.add(user)
    try:
        session.flush()
    except IntegrityError as error:  # concurrent claim of the same handle
        session.rollback()
        raise ValueError("Dieser Nutzername ist schon vergeben.") from error


def public_profile(session: Session, handle: str) -> dict[str, Any] | None:
    """Only explicitly public profile fields; never return identity claims or diary rows."""
    from backend.library import public_playlists  # ruff: ignore[import-outside-top-level]

    user = session.exec(select(User).where(User.handle == _normalize_handle(handle), col(User.is_active))).first()
    if user is None or not user.handle:
        return None
    earned = achievements(session, {user.id})[user.id]
    return {
        "handle": user.handle,
        "name": public_name(user),
        "bio": user.bio,
        "image_url": user.image_url,
        "lists": public_playlists(session, user.id),
        "achievements": [
            {"title": row["achievement"].title, "description": row["achievement"].description}
            for row in earned
            if row["earned_on"] is not None
        ],
    }


# Friends


def _pair(user_id: uuid.UUID, other_id: uuid.UUID):  # ruff: ignore[missing-return-annotation-for-private-function]
    return or_(
        (col(Friendship.requester_id) == user_id) & (col(Friendship.addressee_id) == other_id),
        (col(Friendship.requester_id) == other_id) & (col(Friendship.addressee_id) == user_id),
    )


def friend_ids(session: Session, user_id: uuid.UUID) -> set[uuid.UUID]:
    """Accepted friends in either direction."""
    rows = session.exec(
        select(Friendship).where(
            col(Friendship.accepted_at).is_not(None),
            or_(col(Friendship.requester_id) == user_id, col(Friendship.addressee_id) == user_id),
        )
    ).all()
    return {row.addressee_id if row.requester_id == user_id else row.requester_id for row in rows}


def _sharing_friends(session: Session, user_id: uuid.UUID) -> dict[uuid.UUID, User]:
    ids = friend_ids(session, user_id)
    users = session.exec(
        select(User).where(col(User.id).in_(ids), col(User.share_with_friends), col(User.is_active))
    ).all()
    return {user.id: user for user in users}


def friend_ratings(
    session: Session, user_id: uuid.UUID, production_id: uuid.UUID
) -> list[tuple[str, int, str | None, str | None]]:
    """Current production ratings of accepted, active friends who enabled sharing."""
    sharing = _sharing_friends(session, user_id)
    if not sharing:
        return []
    rows = session.exec(
        select(LibraryEntry.user_id, LibraryEntry.rating).where(
            LibraryEntry.production_id == production_id,
            col(LibraryEntry.user_id).in_(sharing),
            col(LibraryEntry.rating).is_not(None),
        )
    ).all()
    return sorted(
        [
            (
                public_name(sharing[friend_id]),
                rating,
                sharing[friend_id].handle,
                sharing[friend_id].image_url if sharing[friend_id].handle else None,
            )
            for friend_id, rating in rows
            if rating is not None
        ],
        key=lambda row: row[0].casefold(),
    )


def friends(session: Session, user_id: uuid.UUID) -> list[dict[str, Any]]:
    """Accepted friends and open requests in both directions."""
    rows = session.exec(
        select(Friendship).where(or_(col(Friendship.requester_id) == user_id, col(Friendship.addressee_id) == user_id))
    ).all()
    others = {row.addressee_id if row.requester_id == user_id else row.requester_id for row in rows}
    users = {user.id: user for user in session.exec(select(User).where(col(User.id).in_(others))).all()}
    result = []
    for row in rows:
        other = users[row.addressee_id if row.requester_id == user_id else row.requester_id]
        state = "friend" if row.accepted_at else ("outgoing" if row.requester_id == user_id else "incoming")
        result.append(
            {
                "id": row.id,
                "user_id": other.id,
                "name": public_name(other),
                "handle": other.handle,
                "shares": other.share_with_friends,
                "state": state,
            }
        )
    return sorted(result, key=lambda row: (row["state"] != "incoming", row["name"].casefold()))


def request_friend(session: Session, user_id: uuid.UUID, handle: str) -> str:
    """Send a request by exact handle; a reverse pending request is accepted instead. Returns the outcome."""
    me = session.get(User, user_id)
    if me is None or not me.handle:
        raise ValueError("Lege zuerst im Profil einen Nutzernamen fest, damit andere dich erkennen.")
    other = session.exec(select(User).where(User.handle == _normalize_handle(handle), col(User.is_active))).first()
    # Same message for unknown and inactive handles, so requests cannot probe accounts.
    if other is None:
        raise ValueError("Kein Profil mit diesem Nutzernamen gefunden.")
    if other.id == user_id:
        raise ValueError("Das bist du selbst.")
    existing = session.exec(select(Friendship).where(_pair(user_id, other.id))).first()
    if existing is None:
        session.add(Friendship(requester_id=user_id, addressee_id=other.id))
        return "requested"
    if existing.accepted_at is None and existing.addressee_id == user_id:
        existing.accepted_at = dt.datetime.now(dt.UTC)
        session.add(existing)
        return "accepted"
    return "exists"


def respond_friend(session: Session, user_id: uuid.UUID, friendship_id: uuid.UUID, *, accept: bool) -> None:
    """Only the addressee answers; declining removes the request without notifying the requester."""
    row = session.get(Friendship, friendship_id)
    if row is None or row.addressee_id != user_id or row.accepted_at is not None:
        raise ValueError("Anfrage nicht gefunden.")
    if accept:
        row.accepted_at = dt.datetime.now(dt.UTC)
        session.add(row)
    else:
        session.delete(row)


def remove_friend(session: Session, user_id: uuid.UUID, friendship_id: uuid.UUID) -> None:
    """End a friendship or withdraw a request; open invitations between both are withdrawn too."""
    row = session.get(Friendship, friendship_id)
    if row is None or user_id not in {row.requester_id, row.addressee_id}:
        raise ValueError("Eintrag nicht gefunden.")
    other = row.addressee_id if row.requester_id == user_id else row.requester_id
    for organizer, guest in ((user_id, other), (other, user_id)):
        session.exec(
            delete(OutingGuest).where(
                col(OutingGuest.user_id) == guest,
                col(OutingGuest.outing_id).in_(select(Outing.id).where(Outing.organizer_id == organizer)),
            )
        )
    session.delete(row)


# Followed theatres


def set_follow(session: Session, user_id: uuid.UUID, organization_id: uuid.UUID, follow: bool) -> None:
    """Set (not toggle) following, so retries are idempotent."""
    existing = session.exec(
        select(OrganizationFollow).where(
            OrganizationFollow.user_id == user_id, OrganizationFollow.organization_id == organization_id
        )
    ).first()
    if follow and existing is None:
        if session.get(Organization, organization_id) is None:
            raise ValueError("Theater nicht gefunden.")
        session.add(OrganizationFollow(user_id=user_id, organization_id=organization_id))
    elif not follow and existing is not None:
        session.delete(existing)


def follows(session: Session, user_id: uuid.UUID, organization_id: uuid.UUID) -> bool:
    """Whether the user follows this organization."""
    return (
        session.exec(
            select(OrganizationFollow.id).where(
                OrganizationFollow.user_id == user_id, OrganizationFollow.organization_id == organization_id
            )
        ).first()
        is not None
    )


def followed(session: Session, user_id: uuid.UUID) -> list[Organization]:
    """Organizations the user follows, by name."""
    return list(
        session.exec(
            select(Organization)
            .join(OrganizationFollow, col(OrganizationFollow.organization_id) == Organization.id)
            .where(OrganizationFollow.user_id == user_id)
            .order_by(col(Organization.name))
        ).all()
    )


def future_dates(production: Production, start: dt.date, end: dt.date) -> list[str]:
    """Performance dates between start and end, inclusive."""
    return sorted(value for value in production.performance_dates if start.isoformat() <= value[:10] <= end.isoformat())


def friends_wanting(
    session: Session, user_id: uuid.UUID, production_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[uuid.UUID, str]]:
    """Friend id → name of sharing friends who saved each production on their watchlist.

    Non-sharing friends are never revealed, not even indirectly via invitation preselection.
    """
    sharing = _sharing_friends(session, user_id)
    result: dict[uuid.UUID, dict[uuid.UUID, str]] = defaultdict(dict)
    for production_id, friend_id in session.exec(
        select(LibraryEntry.production_id, LibraryEntry.user_id).where(
            col(LibraryEntry.user_id).in_(sharing),
            col(LibraryEntry.production_id).in_(production_ids),
            col(LibraryEntry.want_to_see),
        )
    ).all():
        if production_id:
            result[production_id][friend_id] = public_name(sharing[friend_id])
    return dict(result)


def upcoming(
    session: Session, user_id: uuid.UUID, *, today: dt.date | None = None, days: int = UPCOMING_DAYS
) -> list[dict[str, Any]]:
    """Next performances of watchlist productions and of followed theatres, soonest first.

    Productions the user already saw are only suggested again when still on the watchlist.
    """
    today = today or dt.datetime.now(dt.UTC).date()
    end = today + dt.timedelta(days=days)
    entries = session.exec(
        select(LibraryEntry).where(LibraryEntry.user_id == user_id, col(LibraryEntry.production_id).is_not(None))
    ).all()
    wished = {entry.production_id for entry in entries if entry.want_to_see}
    seen = set(
        session.exec(
            select(LibraryEntry.production_id)
            .join(LibraryVisit, col(LibraryVisit.entry_id) == LibraryEntry.id)
            .where(LibraryEntry.user_id == user_id, LibraryVisit.kind == "watched")
        ).all()
    )
    followed_ids = select(OrganizationFollow.organization_id).where(OrganizationFollow.user_id == user_id)
    rows = session.exec(
        select(Production, Organization)
        .outerjoin(Organization, col(Organization.id) == Production.organization_id)
        .where(or_(col(Production.id).in_(wished), col(Production.organization_id).in_(followed_ids)))
    ).all()
    result: list[dict[str, Any]] = []
    for production, organization in rows:
        if production.id in seen and production.id not in wished:
            continue
        if dates := future_dates(production, today, end):
            result.append(
                {
                    "production_id": production.id,
                    "name": production.name,
                    "theatre": organization.name if organization else None,
                    "city": organization.address_locality if organization else None,
                    "organization_id": organization.id if organization else None,
                    "dates": dates,
                    "wished": production.id in wished,
                }
            )
    wanting = friends_wanting(session, user_id, [row["production_id"] for row in result])
    for row in result:
        row["friends"] = sorted(wanting.get(row["production_id"], {}).values())
    return sorted(result, key=lambda row: (not row["wished"], row["dates"][0], row["name"]))


# Outings


def create_outing(
    session: Session,
    user_id: uuid.UUID,
    production_id: uuid.UUID,
    date: str | None,
    note: str | None,
    guest_ids: list[uuid.UUID],
) -> Outing:
    """Invite friends to a production, optionally on a specific (performance) date."""
    if session.get(Production, production_id) is None:
        raise ValueError("Produktion nicht gefunden.")
    if not guest_ids:
        raise ValueError("Mindestens eine Person einladen.")
    if not set(guest_ids) <= friend_ids(session, user_id):
        raise ValueError("Nur Freundinnen und Freunde können eingeladen werden.")
    if date:
        performance_date(date)
    note = (note or "").strip() or None
    if note and len(note) > NOTE_LIMIT:
        raise ValueError(f"Notiz ist länger als {NOTE_LIMIT} Zeichen.")
    outing = Outing(organizer_id=user_id, production_id=production_id, date=date or None, note=note)
    session.add(outing)
    session.flush()
    for guest in dict.fromkeys(guest_ids):
        session.add(OutingGuest(outing_id=outing.id, user_id=guest))
    return outing


def answer_outing(session: Session, user_id: uuid.UUID, outing_id: uuid.UUID, status: str) -> None:
    """Accept or decline an outing invitation."""
    if status not in {"accepted", "declined"}:
        raise ValueError("Unbekannte Antwort.")
    guest = session.exec(
        select(OutingGuest).where(OutingGuest.outing_id == outing_id, OutingGuest.user_id == user_id)
    ).first()
    if guest is None:
        raise ValueError("Einladung nicht gefunden.")
    guest.status = status
    session.add(guest)


def cancel_outing(session: Session, user_id: uuid.UUID, outing_id: uuid.UUID) -> None:
    """Only the organizer cancels; guests decline instead."""
    outing = session.get(Outing, outing_id)
    if outing is None or outing.organizer_id != user_id:
        raise ValueError("Verabredung nicht gefunden.")
    session.exec(delete(OutingGuest).where(col(OutingGuest.outing_id) == outing_id))
    session.delete(outing)


def outings(session: Session, user_id: uuid.UUID) -> list[dict[str, Any]]:
    """Outings the user organizes or is invited to, undated last."""
    mine = select(OutingGuest.outing_id).where(OutingGuest.user_id == user_id)
    rows = session.exec(
        select(Outing, Production, Organization)
        .join(Production, col(Production.id) == Outing.production_id)
        .outerjoin(Organization, col(Organization.id) == Production.organization_id)
        .where(or_(col(Outing.organizer_id) == user_id, col(Outing.id).in_(mine)))
    ).all()
    ids = [outing.id for outing, *_ in rows]
    guests = session.exec(
        select(OutingGuest, User)
        .join(User, col(User.id) == OutingGuest.user_id)
        .where(col(OutingGuest.outing_id).in_(ids))
    ).all()
    organizers = {
        user.id: user
        for user in session.exec(
            select(User).where(col(User.id).in_({outing.organizer_id for outing, *_ in rows}))
        ).all()
    }
    by_outing: dict[uuid.UUID, list[tuple[OutingGuest, User]]] = defaultdict(list)
    for guest, user in guests:
        by_outing[guest.outing_id].append((guest, user))
    result = []
    for outing, production, organization in rows:
        own = next((guest for guest, user in by_outing[outing.id] if user.id == user_id), None)
        result.append(
            {
                "id": outing.id,
                "production_id": production.id,
                "name": production.name,
                "theatre": organization.name if organization else None,
                "city": organization.address_locality if organization else None,
                "date": outing.date,
                "note": outing.note,
                "organizer": public_name(organizers[outing.organizer_id]),
                "is_organizer": outing.organizer_id == user_id,
                "my_status": own.status if own else None,
                "guests": sorted((public_name(user), guest.status) for guest, user in by_outing[outing.id]),
            }
        )
    return sorted(result, key=lambda row: (row["date"] is None, row["date"] or "", row["name"]))


# Achievements


def _watched(session: Session, user_ids: set[uuid.UUID]) -> dict[uuid.UUID, list[dict[str, Any]]]:
    rows = session.exec(
        select(LibraryVisit, LibraryEntry, Organization)
        .join(LibraryEntry, col(LibraryEntry.id) == LibraryVisit.entry_id)
        .outerjoin(Production, col(Production.id) == LibraryEntry.production_id)
        .outerjoin(Organization, col(Organization.id) == Production.organization_id)
        .where(col(LibraryEntry.user_id).in_(user_ids), LibraryVisit.kind == "watched")
    ).all()
    tags: dict[uuid.UUID, set[str]] = defaultdict(set)
    for production_id, code in session.exec(
        select(ProductionTag.production_id, ProductionTag.tag_code).where(
            col(ProductionTag.production_id).in_({entry.production_id for _, entry, _ in rows if entry.production_id}),
            ProductionTag.status == TagStatus.PUBLISHED,
        )
    ).all():
        tags[production_id].add(code)
    result: dict[uuid.UUID, list[dict[str, Any]]] = defaultdict(list)
    for visit, entry, organization in rows:
        result[entry.user_id].append(
            {
                "id": visit.id,
                "on": visit.visited_on or visit.created_at.date(),
                "tags": tags.get(entry.production_id, set()) if entry.production_id else set(),
                "theatre": organization.id if organization else None,
                "city": organization.address_locality if organization else None,
            }
        )
    for visits in result.values():
        visits.sort(key=lambda visit: (visit["on"], str(visit["id"])))
    return result


def evaluate(achievement: Achievement, visits: list[dict[str, Any]]) -> tuple[int, dt.date | None]:
    """Progress towards the threshold and the visit date on which it was reached (visits sorted by date)."""
    wanted = set(achievement.tags)
    reached: set[object] = set()
    for visit in visits:
        if achievement.metric == "forms":
            reached |= visit["tags"] & wanted if wanted else {tag for tag in visit["tags"] if tag.startswith("form.")}
        elif not wanted or visit["tags"] & wanted:
            key = {"visits": visit["id"], "theatres": visit["theatre"], "cities": visit["city"]}[achievement.metric]
            if key is not None:
                reached.add(key)
        if len(reached) >= achievement.threshold:
            return achievement.threshold, visit["on"]
    return len(reached), None


def achievements(session: Session, user_ids: set[uuid.UUID]) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """Every active achievement with progress per user."""
    catalogue = session.exec(
        select(Achievement).where(col(Achievement.active)).order_by(col(Achievement.position), col(Achievement.title))
    ).all()
    watched = _watched(session, user_ids)
    result = {}
    for user_id in user_ids:
        rows = []
        for achievement in catalogue:
            progress, earned_on = evaluate(achievement, watched.get(user_id, []))
            rows.append({"achievement": achievement, "progress": progress, "earned_on": earned_on})
        result[user_id] = rows
    return result


# Feed


def _diary_feed(
    session: Session, sharing: dict[uuid.UUID, User], since: dt.date, today: dt.date
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    latest_visits: dict[uuid.UUID, tuple[dict[str, Any], int | None]] = {}
    for visit, entry, title, theatre in session.exec(
        select(LibraryVisit, LibraryEntry, func.coalesce(Text.title, Production.name), col(Organization.name))
        .join(LibraryEntry, col(LibraryEntry.id) == LibraryVisit.entry_id)
        .outerjoin(Text, col(Text.id) == LibraryEntry.text_id)
        .outerjoin(Production, col(Production.id) == LibraryEntry.production_id)
        .outerjoin(Organization, col(Organization.id) == Production.organization_id)
        .where(
            col(LibraryEntry.user_id).in_(sharing),
            or_(
                col(LibraryVisit.visited_on) >= since,
                col(LibraryVisit.visited_on).is_(None)
                & (col(LibraryVisit.created_at) >= dt.datetime.combine(since, dt.time(), dt.UTC)),
            ),
        )
    ).all():
        on = visit.visited_on or visit.created_at.date()
        if since <= on <= today:
            event: dict[str, Any] = {
                "on": on,
                "who": public_name(sharing[entry.user_id]),
                "handle": sharing[entry.user_id].handle,
                "kind": visit.kind,
                "target_kind": "text" if entry.text_id else "production",
                "target_id": entry.text_id or entry.production_id,
                "title": title or "",
                "theatre": theatre,
                "rating": None,
                "date_precision": visit.date_precision,
            }
            events.append(event)
            if entry.id not in latest_visits or on > latest_visits[entry.id][0]["on"]:
                latest_visits[entry.id] = (event, entry.rating)
    for event, rating in latest_visits.values():
        event["rating"] = rating
    for entry, title, theatre in session.exec(
        select(LibraryEntry, func.coalesce(Text.title, Production.name), col(Organization.name))
        .outerjoin(Text, col(Text.id) == LibraryEntry.text_id)
        .outerjoin(Production, col(Production.id) == LibraryEntry.production_id)
        .outerjoin(Organization, col(Organization.id) == Production.organization_id)
        .where(
            col(LibraryEntry.user_id).in_(sharing),
            col(LibraryEntry.rating).is_not(None),
            col(LibraryEntry.rated_at) >= dt.datetime.combine(since, dt.time(), dt.UTC),
        )
    ).all():
        if entry.id not in latest_visits and entry.rated_at and since <= entry.rated_at.date() <= today:
            events.append(
                {
                    "on": entry.rated_at.date(),
                    "who": public_name(sharing[entry.user_id]),
                    "handle": sharing[entry.user_id].handle,
                    "kind": "rating",
                    "target_kind": "text" if entry.text_id else "production",
                    "target_id": entry.text_id or entry.production_id,
                    "title": title or "",
                    "theatre": theatre,
                    "rating": entry.rating,
                }
            )
    return events


def feed(
    session: Session, user_id: uuid.UUID, *, today: dt.date | None = None, days: int = FEED_DAYS
) -> list[dict[str, Any]]:
    """Recent visits, ratings and achievements of sharing friends; bounded and never ranked."""
    today = today or dt.datetime.now(dt.UTC).date()
    since = today - dt.timedelta(days=days)
    sharing = _sharing_friends(session, user_id)
    if not sharing:
        return []
    events = _diary_feed(session, sharing, since, today)
    for friend_id, rows in achievements(session, set(sharing)).items():
        for row in rows:
            if row["earned_on"] and since <= row["earned_on"] <= today:
                achievement = row["achievement"]
                events.append(
                    {
                        "on": row["earned_on"],
                        "who": public_name(sharing[friend_id]),
                        "handle": sharing[friend_id].handle,
                        "kind": "achievement",
                        "title": achievement.title,
                        "icon": achievement.icon,
                    }
                )
    events.sort(key=lambda event: (event["on"], event["kind"] == "achievement"), reverse=True)
    return events[:FEED_LIMIT]


# Lifecycle


def delete_user_data(session: Session, user_id: uuid.UUID) -> None:
    """Remove friendships, follows and outings of a deleted account; caller commits."""
    organized = select(Outing.id).where(Outing.organizer_id == user_id)
    session.exec(
        delete(OutingGuest).where(or_(col(OutingGuest.user_id) == user_id, col(OutingGuest.outing_id).in_(organized)))
    )
    session.exec(delete(Outing).where(col(Outing.organizer_id) == user_id))
    session.exec(
        delete(Friendship).where(or_(col(Friendship.requester_id) == user_id, col(Friendship.addressee_id) == user_id))
    )
    session.exec(delete(OrganizationFollow).where(col(OrganizationFollow.user_id) == user_id))


def merge_target(session: Session, kind: str, duplicate_id: uuid.UUID, target_id: uuid.UUID) -> None:
    """Move private follows and outings during a catalogue merge; they are never snapshotted for undo."""
    if kind == "organization":
        followers = set(
            session.exec(select(OrganizationFollow.user_id).where(OrganizationFollow.organization_id == target_id))
        )
        for follow in session.exec(
            select(OrganizationFollow).where(OrganizationFollow.organization_id == duplicate_id)
        ).all():
            if follow.user_id in followers:
                session.delete(follow)
            else:
                follow.organization_id = target_id
                session.add(follow)
    elif kind == "production":
        for outing in session.exec(select(Outing).where(Outing.production_id == duplicate_id)).all():
            outing.production_id = target_id
            session.add(outing)
    session.flush()
