"""Private reading/watch diary, wishes, stars, reviews and playlists.

Every function takes the authenticated user's ID and scopes all reads/writes to it. Callers commit.
"""

from __future__ import annotations

import base64
import datetime as dt
import uuid
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, delete, func, select

from backend import profile_images, social
from backend.date_precision import DatePrecision, date_interval, format_date, parse_date
from backend.models import (
    Friendship,
    LibraryEntry,
    LibraryVisit,
    Organization,
    OrganizationFollow,
    Outing,
    OutingGuest,
    Playlist,
    PlaylistItem,
    Production,
    ProductionText,
    Text,
    User,
)
from backend.taxonomy import production_card_tags
from backend.texts import work_family

TARGETS: dict[str, type[Text | Production]] = {"text": Text, "production": Production}
RECENT_DAYS = 180
REVIEW_LIMIT = 10_000
AUTOMATIC_PLAYLISTS = {"watched": "Angeschaut", "rated": "Bewertet"}


def find_or_create_user(session: Session, key: str, display_name: str | None, *, is_admin: bool = False) -> User:
    """Map a stable identity key (OIDC issuer+subject or the dev key) to one user; never match by email."""
    statement = select(User).where(User.username == key)
    if user := session.exec(statement).first():
        return user
    user = User(username=key, display_name=display_name, is_admin=is_admin)
    session.add(user)
    try:
        session.commit()
    except IntegrityError:  # concurrent first login of the same identity
        session.rollback()
        return session.exec(statement).one()
    return user


def delete_account(session: Session, user_id: uuid.UUID) -> None:
    """Delete an authenticated user's account and private collection; caller commits."""
    user = session.exec(select(User).where(User.id == user_id).with_for_update()).first()
    if user is None:
        raise ValueError("Account not found.")
    entries = select(LibraryEntry.id).where(LibraryEntry.user_id == user_id)
    lists = select(Playlist.id).where(Playlist.user_id == user_id)
    session.exec(
        delete(PlaylistItem).where(col(PlaylistItem.entry_id).in_(entries) | col(PlaylistItem.playlist_id).in_(lists))
    )
    session.exec(delete(LibraryVisit).where(col(LibraryVisit.entry_id).in_(entries)))
    session.exec(delete(LibraryEntry).where(col(LibraryEntry.user_id) == user_id))
    session.exec(delete(Playlist).where(col(Playlist.user_id) == user_id))
    social.delete_user_data(session, user_id)
    session.delete(user)


def _column(kind: str):  # ruff: ignore[missing-return-annotation-for-private-function]
    if kind not in TARGETS:
        raise ValueError(f"Unknown target kind: {kind}")
    return col(LibraryEntry.text_id) if kind == "text" else col(LibraryEntry.production_id)


def _entry(
    session: Session, user_id: uuid.UUID, kind: str, target_id: uuid.UUID, *, create: bool
) -> LibraryEntry | None:
    entry = session.exec(
        select(LibraryEntry).where(LibraryEntry.user_id == user_id, _column(kind) == target_id).with_for_update()
    ).first()
    if entry is None and create:
        if session.get(TARGETS[kind], target_id) is None:
            raise ValueError("Eintrag nicht gefunden.")
        entry = (
            LibraryEntry(user_id=user_id, text_id=target_id)
            if kind == "text"
            else LibraryEntry(user_id=user_id, production_id=target_id)
        )
        session.add(entry)
        session.flush()
    return entry


def _ensure(session: Session, user_id: uuid.UUID, kind: str, target_id: uuid.UUID) -> LibraryEntry:
    entry = _entry(session, user_id, kind, target_id, create=True)
    if entry is None:
        raise ValueError("Eintrag nicht gefunden.")
    return entry


def _touch(session: Session, entry: LibraryEntry) -> None:
    entry.updated_at = dt.datetime.now(dt.UTC)
    session.add(entry)


def set_want(session: Session, user_id: uuid.UUID, kind: str, target_id: uuid.UUID, want: bool) -> None:
    """Set (not toggle) the wish, so retries are idempotent."""
    entry = _entry(session, user_id, kind, target_id, create=want)
    if entry is not None:
        entry.want_to_see = want
        _touch(session, entry)


def set_opinion(
    session: Session, user_id: uuid.UUID, kind: str, target_id: uuid.UUID, rating: int | None, review: str | None
) -> None:
    """Replace the current stars (1-5, None clears) and review (blank clears)."""
    if rating is not None and not 1 <= rating <= 5:
        raise ValueError("Bewertung muss zwischen 1 und 5 Sternen liegen.")
    review = (review or "").strip() or None
    if review and len(review) > REVIEW_LIMIT:
        raise ValueError(f"Rezension ist länger als {REVIEW_LIMIT} Zeichen.")
    entry = _entry(session, user_id, kind, target_id, create=rating is not None or review is not None)
    if entry is not None:
        if entry.rating != rating:
            entry.rated_at = dt.datetime.now(dt.UTC) if rating is not None else None
        entry.rating, entry.review = rating, review
        _touch(session, entry)
        if kind == "production" and (rating is not None or review):
            _ensure_automatic_playlists(session, user_id)
            watched = session.exec(
                select(LibraryVisit.id).where(LibraryVisit.entry_id == entry.id, LibraryVisit.kind == "watched")
            ).first()
            if watched is None:
                session.add(LibraryVisit(entry_id=entry.id, kind="watched"))


def rating_summary(session: Session, kind: str, target_id: str | uuid.UUID) -> tuple[float, int] | None:
    """Anonymous aggregate across active accounts, published only with at least four ratings."""
    average, count = session.exec(
        select(func.avg(col(LibraryEntry.rating)), func.count(col(LibraryEntry.rating)))
        .join(User, col(User.id) == LibraryEntry.user_id)
        .where(_column(kind) == uuid.UUID(str(target_id)), col(User.is_active))
    ).one()
    return (float(average), count) if count > 3 and average is not None else None


def _visit_values(
    visited_on: dt.date | str | None, venue: str | None, today: dt.date | None
) -> tuple[dt.date | None, str | None, str | None]:
    venue = (venue or "").strip() or None
    if venue and len(venue) > 200:
        raise ValueError("Spielort ist länger als 200 Zeichen.")
    if not visited_on:
        return None, None, venue
    parsed, precision = parse_date(visited_on)
    if precision == DatePrecision.MINUTE:
        raise ValueError("Bitte Jahr, Monat oder Tag angeben, keine Uhrzeit.")
    if parsed.date() > (today or dt.datetime.now(dt.UTC).date()):
        raise ValueError("Datum liegt in der Zukunft. Für Zukünftiges bitte „Merken“ nutzen.")
    return parsed.date(), precision.value, venue


def add_visit(
    session: Session,
    user_id: uuid.UUID,
    kind: str,
    target_id: uuid.UUID,
    visit_kind: str,
    visited_on: dt.date | str | None,
    *,
    today: dt.date | None = None,
    venue: str | None = None,
) -> LibraryVisit:
    """Record one more reading (texts only) or theatre visit; an unknown date stays unknown."""
    if visit_kind not in {"read", "watched"}:
        raise ValueError("Unbekannte Aktion.")
    if visit_kind == "read" and kind != "text":
        raise ValueError("Nur Texte können gelesen werden.")
    day, precision, venue = _visit_values(visited_on, venue, today)
    entry = _ensure(session, user_id, kind, target_id)
    visit = LibraryVisit(entry_id=entry.id, kind=visit_kind, visited_on=day, date_precision=precision, venue=venue)
    session.add(visit)
    _touch(session, entry)
    if kind == "production" and visit_kind == "watched":
        _ensure_automatic_playlists(session, user_id)
    session.flush()
    return visit


def _own_visit(session: Session, user_id: uuid.UUID, visit_id: uuid.UUID) -> LibraryVisit:
    visit = session.exec(
        select(LibraryVisit)
        .join(LibraryEntry, col(LibraryEntry.id) == LibraryVisit.entry_id)
        .where(LibraryVisit.id == visit_id, LibraryEntry.user_id == user_id)
    ).first()
    if visit is None:
        raise ValueError("Besuch nicht gefunden.")
    return visit


def update_visit(
    session: Session,
    user_id: uuid.UUID,
    visit_id: uuid.UUID,
    visited_on: dt.date | str | None,
    venue: str | None,
) -> None:
    """Correct a single visit without changing any other visit or the target's review."""
    visit = _own_visit(session, user_id, visit_id)
    visit.visited_on, visit.date_precision, visit.venue = _visit_values(visited_on, venue, None)
    session.add(visit)


def visit_date_label(visit: LibraryVisit) -> str:
    """Display only the precision the owner supplied, including migrated day-precision visits."""
    if visit.visited_on is None:
        return "(ohne Datum)"
    return format_date(dt.datetime.combine(visit.visited_on, dt.time()), DatePrecision(visit.date_precision or "day"))


def delete_visit(session: Session, user_id: uuid.UUID, visit_id: uuid.UUID) -> None:
    """Remove one of the user's own visits; others and the review stay."""
    session.delete(_own_visit(session, user_id, visit_id))


def status(session: Session, user_id: uuid.UUID, kind: str, target_id: uuid.UUID) -> dict[str, Any]:
    """Current personal state of one target; a text also counts visits to productions of its work family."""
    entry = _entry(session, user_id, kind, target_id, create=False)
    visits = (
        session.exec(
            select(LibraryVisit).where(LibraryVisit.entry_id == entry.id).order_by(col(LibraryVisit.created_at))
        ).all()
        if entry
        else []
    )
    production_visits = 0
    if kind == "text":
        production_visits = session.exec(
            select(func.count(col(LibraryVisit.id).distinct()))
            .join(LibraryEntry, col(LibraryEntry.id) == LibraryVisit.entry_id)
            .join(ProductionText, col(ProductionText.production_id) == LibraryEntry.production_id)
            .where(
                LibraryEntry.user_id == user_id,
                col(ProductionText.text_id).in_([text.id for text in work_family(session, target_id)]),
            )
        ).one()
    lists = (
        set(session.exec(select(PlaylistItem.playlist_id).where(PlaylistItem.entry_id == entry.id)).all())
        if entry
        else set()
    )
    if kind == "production" and entry:
        automatic = []
        if any(visit.kind == "watched" for visit in visits):
            automatic.append("watched")
        if entry.rating is not None:
            automatic.append("rated")
        lists.update(
            session.exec(
                select(Playlist.id).where(Playlist.user_id == user_id, col(Playlist.system_kind).in_(automatic))
            ).all()
        )
    return {
        "want": bool(entry and entry.want_to_see),
        "rating": entry.rating if entry else None,
        "review": entry.review if entry else None,
        "reads": [visit for visit in visits if visit.kind == "read"],
        "watches": [visit for visit in visits if visit.kind == "watched"],
        "production_watches": production_visits,
        "playlists": lists,
    }


def playlists(session: Session, user_id: uuid.UUID) -> list[Playlist]:
    """The user's lists by name."""
    return list(session.exec(select(Playlist).where(Playlist.user_id == user_id).order_by(col(Playlist.name))).all())


def _ensure_automatic_playlists(session: Session, user_id: uuid.UUID) -> None:
    session.exec(select(User.id).where(User.id == user_id).with_for_update()).one()
    existing = {playlist.system_kind for playlist in playlists(session, user_id)}
    for kind, name in AUTOMATIC_PLAYLISTS.items():
        if kind not in existing:
            session.add(Playlist(user_id=user_id, name=name, system_kind=kind, show_on_profile=True))
    session.flush()


def _playlist_memberships(session: Session, user_id: uuid.UUID) -> dict[uuid.UUID, dict[uuid.UUID, int]]:
    """Derive automatic membership from current data, including after visit deletion or catalogue merges."""
    result: dict[uuid.UUID, dict[uuid.UUID, int]] = {}
    for item in session.exec(select(PlaylistItem).join(Playlist).where(Playlist.user_id == user_id)).all():
        result.setdefault(item.entry_id, {})[item.playlist_id] = item.position
    automatic = {playlist.system_kind: playlist.id for playlist in playlists(session, user_id) if playlist.system_kind}
    watched = (
        select(LibraryVisit.id).where(LibraryVisit.entry_id == LibraryEntry.id, LibraryVisit.kind == "watched").exists()
    )
    rows = session.exec(
        select(LibraryEntry.id, LibraryEntry.rating, watched)
        .where(LibraryEntry.user_id == user_id, col(LibraryEntry.production_id).is_not(None))
        .order_by(col(LibraryEntry.updated_at).desc(), col(LibraryEntry.id))
    ).all()
    for position, (entry_id, rating, has_watched) in enumerate(rows):
        for kind, included in (("watched", has_watched), ("rated", rating is not None)):
            if included and kind in automatic:
                result.setdefault(entry_id, {})[automatic[kind]] = position
    return result


def public_playlists(session: Session, user_id: uuid.UUID) -> list[dict[str, Any]]:
    """Public titles and catalogue links only; never load review text or visit details."""
    memberships = _playlist_memberships(session, user_id)
    entries = session.exec(
        select(
            LibraryEntry.id,
            LibraryEntry.text_id,
            LibraryEntry.production_id,
            func.coalesce(Text.title, Production.name),
        )
        .outerjoin(Text, col(Text.id) == LibraryEntry.text_id)
        .outerjoin(Production, col(Production.id) == LibraryEntry.production_id)
        .where(LibraryEntry.user_id == user_id)
    ).all()
    return [
        {
            "name": playlist.name,
            "items": [
                {
                    "kind": "text" if text_id else "production",
                    "target_id": text_id or production_id,
                    "title": title,
                }
                for entry_id, text_id, production_id, title in sorted(
                    entries, key=lambda row: (memberships.get(row[0], {}).get(playlist.id, 0), str(row[0]))
                )
                if playlist.id in memberships.get(entry_id, {})
            ],
        }
        for playlist in playlists(session, user_id)
        if playlist.show_on_profile
    ]


def create_playlist(session: Session, user_id: uuid.UUID, name: str) -> Playlist:
    """Create a list, or return the existing one with that name."""
    name = " ".join(name.split())
    if not 1 <= len(name) <= 100:
        raise ValueError("Listenname braucht 1 bis 100 Zeichen.")
    if name.casefold() in {value.casefold() for value in AUTOMATIC_PLAYLISTS.values()}:
        raise ValueError("Dieser Name ist für eine automatische Liste reserviert.")
    existing = session.exec(select(Playlist).where(Playlist.user_id == user_id, Playlist.name == name)).first()
    if existing:
        return existing
    playlist = Playlist(user_id=user_id, name=name)
    session.add(playlist)
    session.flush()
    return playlist


def _own_playlist(session: Session, user_id: uuid.UUID, playlist_id: uuid.UUID) -> Playlist:
    playlist = session.get(Playlist, playlist_id)
    if playlist is None or playlist.user_id != user_id:
        raise ValueError("Liste nicht gefunden.")
    if playlist.system_kind:
        raise ValueError("Automatische Listen können nicht bearbeitet werden.")
    return playlist


def set_playlist_public(session: Session, user_id: uuid.UUID, playlist_id: uuid.UUID, visible: bool) -> None:
    """Only the owner can publish or unpublish a custom list."""
    playlist = _own_playlist(session, user_id, playlist_id)
    playlist.show_on_profile = visible
    session.add(playlist)


def add_to_playlist(
    session: Session, user_id: uuid.UUID, playlist_id: uuid.UUID, kind: str, target_id: uuid.UUID
) -> None:
    """Append a text or production; adding again is a no-op."""
    _own_playlist(session, user_id, playlist_id)
    entry = _ensure(session, user_id, kind, target_id)
    exists = session.exec(
        select(PlaylistItem).where(PlaylistItem.playlist_id == playlist_id, PlaylistItem.entry_id == entry.id)
    ).first()
    if exists is None:
        position = session.exec(
            select(func.coalesce(func.max(PlaylistItem.position) + 1, 0)).where(PlaylistItem.playlist_id == playlist_id)
        ).one()
        session.add(PlaylistItem(playlist_id=playlist_id, entry_id=entry.id, position=position))


def remove_from_playlist(session: Session, user_id: uuid.UUID, playlist_id: uuid.UUID, entry_id: uuid.UUID) -> None:
    """Remove one item; the entry's wish, visits and review stay."""
    _own_playlist(session, user_id, playlist_id)
    session.exec(
        delete(PlaylistItem).where(col(PlaylistItem.playlist_id) == playlist_id, col(PlaylistItem.entry_id) == entry_id)
    )


def delete_playlist(session: Session, user_id: uuid.UUID, playlist_id: uuid.UUID) -> None:
    """Delete a list and its items only."""
    playlist = _own_playlist(session, user_id, playlist_id)
    session.exec(delete(PlaylistItem).where(col(PlaylistItem.playlist_id) == playlist_id))
    session.delete(playlist)


def rename_playlist(session: Session, user_id: uuid.UUID, playlist_id: uuid.UUID, name: str) -> None:
    """Rename an owned list, rejecting duplicate names."""
    playlist = _own_playlist(session, user_id, playlist_id)
    name = " ".join(name.split())
    if not 1 <= len(name) <= 100:
        raise ValueError("Listenname braucht 1 bis 100 Zeichen.")
    if name.casefold() in {value.casefold() for value in AUTOMATIC_PLAYLISTS.values()}:
        raise ValueError("Dieser Name ist für eine automatische Liste reserviert.")
    if session.exec(
        select(Playlist.id).where(Playlist.user_id == user_id, Playlist.name == name, Playlist.id != playlist_id)
    ).first():
        raise ValueError("Dieser Listenname ist schon vergeben.")
    playlist.name = name
    session.add(playlist)


def move_playlist_item(
    session: Session, user_id: uuid.UUID, playlist_id: uuid.UUID, entry_id: uuid.UUID, direction: int
) -> None:
    """Move an owned list item one place using persistent positions."""
    _own_playlist(session, user_id, playlist_id)
    if direction not in {-1, 1}:
        raise ValueError("Ungültige Richtung.")
    items = list(
        session.exec(
            select(PlaylistItem)
            .where(PlaylistItem.playlist_id == playlist_id)
            .order_by(col(PlaylistItem.position), col(PlaylistItem.entry_id))
            .with_for_update()
        ).all()
    )
    index = next((index for index, item in enumerate(items) if item.entry_id == entry_id), None)
    if index is None:
        raise ValueError("Listeneintrag nicht gefunden.")
    other = index + direction
    if 0 <= other < len(items):
        items[index], items[other] = items[other], items[index]
    for position, item in enumerate(items):
        item.position = position
        session.add(item)


def export_personal_data(session: Session, user_id: uuid.UUID) -> dict[str, Any]:
    """Versioned owner-scoped JSON data, excluding login credentials and other users' private data."""
    user = session.get(User, user_id)
    if user is None:
        raise ValueError("Account not found.")
    entries = select(LibraryEntry.id).where(LibraryEntry.user_id == user_id)
    lists = select(Playlist.id).where(Playlist.user_id == user_id)
    queries = {
        "entries": select(LibraryEntry).where(LibraryEntry.user_id == user_id),
        "visits": select(LibraryVisit).where(col(LibraryVisit.entry_id).in_(entries)),
        "lists": select(Playlist).where(Playlist.user_id == user_id),
        "list_items": select(PlaylistItem).where(col(PlaylistItem.playlist_id).in_(lists)),
        "friends": select(Friendship).where(
            (col(Friendship.requester_id) == user_id) | (col(Friendship.addressee_id) == user_id)
        ),
        "follows": select(OrganizationFollow).where(OrganizationFollow.user_id == user_id),
        "outings": select(Outing).where(Outing.organizer_id == user_id),
        "invitations": select(OutingGuest).where(OutingGuest.user_id == user_id),
    }
    profile = user.model_dump(
        mode="json", include={"id", "handle", "display_name", "bio", "image_url", "share_with_friends"}
    )
    if path := profile_images.image_path(user.image_url):
        profile["image_url"] = None
        profile["image_data"] = "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    elif user.image_url:
        profile["image_url"] = user.image_url.removeprefix("google:")
    return {
        "format": "abendzettel.personal-data",
        "version": 1,
        "exported_at": dt.datetime.now(dt.UTC).isoformat(),
        "profile": profile,
        **{key: [row.model_dump(mode="json") for row in session.exec(query).all()] for key, query in queries.items()},
    }


def collection(session: Session, user_id: uuid.UUID) -> list[dict[str, Any]]:
    """All of the user's entries with titles, visits and list positions, most recently changed first."""
    rows = session.exec(
        select(LibraryEntry, Text.title, Production, Organization)
        .outerjoin(Text, col(Text.id) == LibraryEntry.text_id)
        .outerjoin(Production, col(Production.id) == LibraryEntry.production_id)
        .outerjoin(Organization, col(Organization.id) == Production.organization_id)
        .where(LibraryEntry.user_id == user_id)
        .order_by(col(LibraryEntry.updated_at).desc())
    ).all()
    ids = [entry.id for entry, *_ in rows]
    tags = production_card_tags(session, [production for _, _, production, _ in rows if production])
    visits: dict[uuid.UUID, list[LibraryVisit]] = {}
    for visit in session.exec(select(LibraryVisit).where(col(LibraryVisit.entry_id).in_(ids))).all():
        visits.setdefault(visit.entry_id, []).append(visit)
    lists = _playlist_memberships(session, user_id)
    return [
        {
            "entry_id": entry.id,
            "kind": "text" if entry.text_id else "production",
            "target_id": entry.text_id or entry.production_id,
            "title": text_title or (production.name if production else ""),
            "theatre": organization.name if organization else None,
            "organization_id": organization.id if organization else None,
            "city": organization.address_locality if organization else None,
            "country": organization.address_country if organization else None,
            "latitude": organization.latitude if organization else None,
            "longitude": organization.longitude if organization else None,
            "card_tags": tags[production.id] if production else [],
            "want": entry.want_to_see,
            "rating": entry.rating,
            "review": entry.review,
            "visits": sorted(
                visits.get(entry.id, []), key=lambda v: (v.visited_on is None, v.visited_on), reverse=True
            ),
            "playlists": lists.get(entry.id, {}),
        }
        for entry, text_title, production, organization in rows
    ]


def stagings(
    session: Session, text_id: uuid.UUID, *, today: dt.date | None = None, focused: bool = False
) -> list[dict[str, Any]]:
    """Productions of this work family, with confirmed performance dates distinct from premiere hints."""
    today = today or dt.datetime.now(dt.UTC).date()
    family = [text.id for text in work_family(session, text_id)]
    stmt = (
        select(Production, Organization)
        .outerjoin(Organization, col(Organization.id) == Production.organization_id)
        .where(
            col(Production.id).in_(select(ProductionText.production_id).where(col(ProductionText.text_id).in_(family)))
        )
    )
    if focused:
        from backend.focus import production_filter  # ruff: ignore[import-outside-top-level]

        stmt = stmt.where(production_filter())
    rows = session.exec(stmt).all()
    card_tags = production_card_tags(session, [production for production, _ in rows])
    result = []
    for production, organization in rows:
        status, label, start = "unknown", "Datum unbekannt", None
        if production.premiere and production.premiere_precision:
            start, end = date_interval(production.premiere, production.premiere_precision)
            label = format_date(production.premiere, production.premiere_precision)
            if start.date() > today:
                status = "upcoming"
            elif end is None or end.date() > today - dt.timedelta(days=RECENT_DAYS):
                status = "recent"
            else:
                status = "past"
        result.append(
            {
                "id": production.id,
                "name": production.name,
                "card_tags": card_tags[production.id],
                "theatre": organization.name if organization else None,
                "city": organization.address_locality if organization else None,
                "organization_id": organization.id if organization else None,
                "country": organization.address_country if organization else None,
                "latitude": organization.latitude if organization else None,
                "longitude": organization.longitude if organization else None,
                "premiere": label,
                "status": status,
                "start": start,
                "performance_dates": sorted(production.performance_dates),
            }
        )
    order = {"upcoming": 0, "recent": 1, "past": 2, "unknown": 3}
    return sorted(
        result,
        key=lambda row: (
            order[row["status"]],
            # upcoming soonest first, everything else newest first
            (row["start"] or dt.datetime.min).toordinal() * (1 if row["status"] == "upcoming" else -1),
            str(row["id"]),
        ),
    )


def merge_target(session: Session, kind: str, duplicate_id: uuid.UUID, target_id: uuid.UUID) -> None:
    """Move private entries during a catalogue merge without losing visits, wishes, lists or opinions."""
    if kind not in TARGETS:
        return
    column = _column(kind)
    for entry in session.exec(select(LibraryEntry).where(column == duplicate_id)).all():
        survivor = session.exec(
            select(LibraryEntry).where(LibraryEntry.user_id == entry.user_id, column == target_id)
        ).first()
        if survivor is None:
            setattr(entry, f"{kind}_id", target_id)
            session.add(entry)
            continue
        survivor.want_to_see = survivor.want_to_see or entry.want_to_see
        if survivor.rating is None:
            survivor.rating, survivor.rated_at = entry.rating, entry.rated_at
        if entry.review and entry.review != survivor.review:
            survivor.review = "\n\n".join(filter(None, (survivor.review, entry.review)))
        session.add(survivor)
        for visit in session.exec(select(LibraryVisit).where(LibraryVisit.entry_id == entry.id)).all():
            visit.entry_id = survivor.id
            session.add(visit)
        kept = set(session.exec(select(PlaylistItem.playlist_id).where(PlaylistItem.entry_id == survivor.id)).all())
        for item in session.exec(select(PlaylistItem).where(PlaylistItem.entry_id == entry.id)).all():
            if item.playlist_id in kept:
                session.delete(item)
            else:
                item.entry_id = survivor.id
                session.add(item)
        session.flush()
        session.delete(entry)
    session.flush()
