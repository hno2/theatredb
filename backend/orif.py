"""Open Repertoire Interchange Format (ORIF v2) export and import.

Format: https://buehnenverein.github.io/open-repertoire/ — the field mapping and
known gaps are documented in specs/open-repertoire.md. Export works on the JSON
dicts already produced by ``backend.entity_management`` loaders; import turns an
ORIF document into staged production records for ``backend.production_import``.
"""

import datetime as dt
from collections.abc import Iterable
from itertools import starmap
from typing import Any
from zoneinfo import ZoneInfo

from backend.config import PERFORMER_ROLES, canonical_role, role_label

ORIF_CONTEXT = "https://schema.org"
ORIF_VERSION = "v2"
ORIF_MEDIA_TYPE = "application/ld+json"
ORIF_GENRES = frozenset(
    {
        "audiowalk", "ballett", "comedy", "digitaltheater", "figurentheater", "game-theater", "improtheater",
        "inklusives-theater", "installation", "kabarett", "kammerkonzert", "konzert", "lecture-performance", "lesung",
        "live-hoerspiel", "musical", "musiktheater", "objekttheater", "oper", "operette", "performance",
        "physical-theatre", "postmigrantisches-theater", "puppentheater", "sinfoniekonzert", "sprechtheater",
        "szenische-lesung", "szenisches-konzert", "tanz", "theater-im-oeffentlichen-raum", "workshop",
        "zeitgenoessischer-tanz",
    }
)  # fmt: skip
# Source department tags whose ORIF genre has a different name.
TAG_TO_ORIF_GENRE = {"schauspiel": "sprechtheater"}
GUEST_TAG = "Gastspiel"
YOUTH_TAG = "Junges Staatstheater"
YOUTH_AUDIENCE_TYPE = "Kinder und Jugendliche"
INACTIVE_EVENT_STATUSES = frozenset({"EventCancelled", "EventPostponed"})
TEXT_GENRE_TO_ORIF = {"play": "sprechtheater", "musical": "musical", "opera": "oper"}
MUSIC_GENRES = frozenset({"musical", "opera"})
# Theapolis premiere pills become production tags; the first tag per type is used on import.
PRODUCTION_TYPE_TAGS = {
    "ua": "WorldPremiere",
    "dea": "LanguagePremiere",
    "dse": "LanguagePremiere",
    "öea": "CountryPremiere",
    "sea": "CountryPremiere",
    "ea": "FirstPerformance",
}
TAG_FOR_PRODUCTION_TYPE = {kind: tag.upper() for tag, kind in reversed(PRODUCTION_TYPE_TAGS.items())}
# shortcut: premieres are stored as source wall time and all current sources are DACH (same offsets as Berlin);
# store a timezone per organization once theatres outside CET/CEST are imported.
LOCAL_TIMEZONE = ZoneInfo("Europe/Berlin")


def _compact(data: dict[str, Any]) -> dict[str, Any]:
    """Drop empty optional values; ORIF forbids nulls in typed fields."""
    return {key: value for key, value in data.items() if value not in (None, "", [], {})}


def _date_modified(entity: dict) -> str | None:
    value = entity.get("date_modified")
    if isinstance(value, dt.datetime):
        return value.isoformat()
    return value if isinstance(value, str) else None


def _person(person: dict) -> dict:
    return _compact({"@type": "Person", "identifier": str(person.get("id") or ""), "name": person["name"]})


def _address(organization: dict) -> dict | None:
    if not (organization.get("postal_code") and organization.get("address_locality")):
        return None  # ORIF requires both postalCode and addressLocality.
    return _compact(
        {
            "@type": "PostalAddress",
            "streetAddress": organization.get("street_address"),
            "postalCode": organization["postal_code"],
            "addressLocality": organization["address_locality"],
            "addressCountry": organization.get("address_country"),
        }
    )


def organization_to_orif(organization: dict) -> dict:
    """Map an organization dict to an ORIF Organization."""
    return _compact(
        {
            "@type": "Organization",
            "identifier": str(organization["id"]),
            "name": organization["name"],
            "address": _address(organization),
            "dateModified": _date_modified(organization),
        }
    )


def _people_by_role(contributions: Iterable[dict]) -> dict[str | None, list[dict]]:
    people: dict[str | None, list[dict]] = {}
    for contribution in contributions:
        if (person := contribution.get("person") or {}).get("name"):
            people.setdefault(canonical_role(contribution.get("role")), []).append(_person(person))
    return people


def _work(text: dict | None) -> dict | None:
    if not text or not text.get("title"):
        return None
    people = _people_by_role(text.get("contributions") or [])
    if text.get("genre") in MUSIC_GENRES:
        return _compact(
            {
                "@type": "MusicComposition",
                "name": text["title"],
                "composer": people.get("composer"),
                "lyricist": people.get("lyricist", []) + people.get("author", []),
                "dateModified": _date_modified(text),
            }
        )
    return _compact(
        {
            "@type": "Play" if text.get("genre") == "play" else "CreativeWork",
            "name": text["title"],
            "author": people.get("author"),
            "translator": people.get("translator"),
            "dateModified": _date_modified(text),
        }
    )


def _credits(production: dict) -> tuple[list[dict], list[dict]]:
    """Split memberships into ORIF creator roles and on-stage performer roles."""
    creators, performers = [], []
    for membership in production.get("memberships") or []:
        if not (person := membership.get("person") or {}).get("name"):
            continue
        role_name, character = membership.get("role_name"), membership.get("character_name")
        role = canonical_role(role_name)
        if role in PERFORMER_ROLES or character:
            performer = {"characterName": character, "roleName": None if role == "actor" else role_label(role_name)}
            performers.append(_compact({"@type": "PerformanceRole", "performer": [_person(person)], **performer}))
        else:
            creators.append(
                _compact({"@type": "Role", "creator": [_person(person)], "roleName": role_label(role_name)})
            )
    return creators, performers


def _premiere_event(
    production: dict,
    performers: list[dict],
    *,
    venue_name: str | None = None,
    venue: dict | None = None,
    event_types: list[str] | None = None,
) -> dict | None:
    """ORIF requires a time, so premieres with less than minute precision cannot be exported."""
    if not production.get("premiere") or production.get("premiere_precision") != "minute":
        return None
    start = dt.datetime.fromisoformat(production["premiere"]).replace(tzinfo=LOCAL_TIMEZONE)
    venue = venue or {}
    address = _address(venue)
    place = _compact(
        {
            "@type": "Place",
            "name": venue.get("name") or venue_name,
            "address": address,
            "latitude": venue.get("latitude"),
            "longitude": venue.get("longitude"),
        }
    )
    return _compact(
        {
            "@type": "Event",
            "identifier": f"{production['id']}:premiere",
            "startDate": start.isoformat(),
            "duration": production.get("duration"),
            "url": production.get("url"),
            "location": [place] if venue.get("name") or venue_name else None,
            "performer": performers,
            "eventType": ["Premiere", *(event_types or [])],
        }
    )


def production_to_orif(production: dict, organization: dict | None = None) -> dict:
    """Map a production dict (memberships with person, optional texts with contributions) to ORIF."""
    texts = list(production.get("texts") or [])
    if not texts and (legacy_text := production.get("text")):
        texts = [legacy_text]
    creators, performers = _credits(production)
    tag_list = production.get("tags") or []
    tags = {tag.casefold() for tag in tag_list}
    event_types = ["GuestPerformance"] if GUEST_TAG.casefold() in tags else []
    performance_venues = production.get("performance_venues") or {}
    linked_venues = {row["date"]: row["venue"] for row in production.get("performances") or [] if row.get("venue")}
    premiere_key = (
        dt.datetime.fromisoformat(production["premiere"]).isoformat(timespec="minutes")
        if production.get("premiere")
        else None
    )
    premiere_venue = performance_venues.get(premiere_key) or (
        performance_venues.get(premiere_key[:10]) if premiere_key else None
    )
    premiere_place = linked_venues.get(premiere_key) or (linked_venues.get(premiere_key[:10]) if premiere_key else None)
    event = _premiere_event(
        production, performers, venue_name=premiere_venue, venue=premiere_place, event_types=event_types
    )
    events = [event] if event else []
    premiere_start = event["startDate"] if event else None
    for date in sorted(set(production.get("performance_dates") or []) | linked_venues.keys()):
        if len(date) == 10:
            continue
        performance = _premiere_event(
            {**production, "premiere": date, "premiere_precision": "minute"},
            performers,
            venue_name=performance_venues.get(date) or performance_venues.get(date[:10]),
            venue=linked_venues.get(date) or linked_venues.get(date[:10]),
            event_types=event_types,
        )
        if performance is None:
            raise ValueError(f"Invalid performance date: {date!r}")
        if performance["startDate"] == premiere_start:
            continue
        performance["identifier"] = f"{production['id']}:performance:{date}"
        if event_types:
            performance["eventType"] = event_types
        else:
            del performance["eventType"]
        events.append(performance)
    if not events:
        # Without an event, cast can only be listed as production creators (character names are lost).
        creators += [
            {"@type": "Role", "creator": row["performer"], "roleName": row.get("roleName") or role_label("actor")}
            for row in performers
        ]
    genres = sorted(
        tags & ORIF_GENRES
        | {TAG_TO_ORIF_GENRE[tag] for tag in tags & TAG_TO_ORIF_GENRE.keys()}
        | {TEXT_GENRE_TO_ORIF[t["genre"]] for t in texts if t.get("genre") in TEXT_GENRE_TO_ORIF}
    )
    age = production.get("suggested_min_age")
    youth_audience = YOUTH_AUDIENCE_TYPE if YOUTH_TAG.casefold() in tags else None
    audience = (
        _compact({"@type": "PeopleAudience", "audienceType": youth_audience, "suggestedMinAge": age})
        if age is not None or youth_audience
        else None
    )
    works = [work for t in texts if (work := _work(t))]
    in_language = list(
        dict.fromkeys(language for t in texts for language in (t.get("languages") or []) if language != "mul")
    )
    return _compact(
        {
            "@type": "Play" if texts and all(t.get("genre") == "play" for t in texts) else "CreativeWork",
            "identifier": str(production["id"]),
            "name": production["name"],
            "description": production.get("description"),
            "dateModified": _date_modified(production),
            "isBasedOn": works or None,
            "genre": genres,
            "productionType": next(
                (PRODUCTION_TYPE_TAGS[tag.casefold()] for tag in tag_list if tag.casefold() in PRODUCTION_TYPE_TAGS),
                None,
            ),
            "inLanguage": in_language,
            "audience": audience,
            "creator": creators,
        }
    ) | {"events": events}


def orif_document(organization: dict, productions: Iterable[dict]) -> dict:
    """Build one ORIF document for a theatre and its productions."""
    return {
        "@context": ORIF_CONTEXT,
        "version": ORIF_VERSION,
        "organization": organization_to_orif(organization),
        "productions": [production_to_orif(production, organization) for production in productions],
    }


def orif_documents(productions: Iterable[dict]) -> list[dict]:
    """Group productions by theatre into ORIF documents; productions without a theatre cannot be exported."""
    grouped: dict[str, tuple[dict, list[dict]]] = {}
    for production in productions:
        if organization := production.get("organization"):
            grouped.setdefault(str(organization["id"]), (organization, []))[1].append(production)
    return list(starmap(orif_document, grouped.values()))


def _plain(value: object) -> str | None:
    """Read ORIF StringType or InternationalizedString, preferring German."""
    if isinstance(value, dict):
        return next((value[language] for language in ("de", "en", "fr") if value.get(language)), None)
    return value if isinstance(value, str) else None


def _wall_time(value: str) -> str:
    """Store ORIF's offset date-times as local wall time, matching the export."""
    if len(value) == 10:
        return dt.date.fromisoformat(value).isoformat()
    start = dt.datetime.fromisoformat(value)
    if start.tzinfo is not None:
        start = start.astimezone(LOCAL_TIMEZONE).replace(tzinfo=None)
    return start.isoformat(timespec="minutes")


def _names(agents: object) -> list[str]:
    if not isinstance(agents, list):
        return []
    return [agent["name"] for agent in agents if isinstance(agent, dict) and agent.get("name")]


def _member(agent: dict, role: str | None, character: str | None = None) -> dict:
    return _compact(
        {"name": agent["name"], "external_id": agent.get("identifier"), "role_name": role, "character_name": character}
    )


def _staged_texts(works: list, languages: list[str]) -> list[dict]:
    codes = list(dict.fromkeys(language.split("-")[0].lower() for language in languages))
    work_languages = codes if len(works) == 1 or len(codes) == 1 else []
    result = []
    for work in works:
        if not isinstance(work, dict) or not _plain(work.get("name")):
            continue
        result.append(
            _compact(
                {
                    "title": _plain(work["name"]),
                    "authors": _names(work.get("author")),
                    "translators": _names(work.get("translator")),
                    "composers": _names(work.get("composer")),
                    "lyricists": _names(work.get("lyricist")),
                    "genre": "play" if work.get("@type") == "Play" else None,
                    "language": work_languages[0] if work_languages else None,
                    "languages": work_languages,
                }
            )
        )
    return result


def staged_production(production: dict, organization_name: str | None = None, *, require_url: bool = True) -> dict:
    """Convert one ORIF production; incomplete review drafts may omit an event URL."""
    events = [event for event in production.get("events") or [] if isinstance(event, dict)]
    active = [event for event in events if event.get("eventStatus") not in INACTIVE_EVENT_STATUSES]
    premiere = next((event for event in active if "Premiere" in (event.get("eventType") or [])), None)
    url = next((event["url"] for event in ([premiere] if premiere else []) + events if event.get("url")), None)
    if require_url and not url:
        raise ValueError(f"ORIF production {production.get('identifier')!r} needs an event url as its source link")
    # shortcut: Organization agents (ensembles, bands) are skipped; staged credits are people only.
    people = [
        _member(agent, role.get("roleName"))
        for role in production.get("creator") or []
        for agent in role.get("creator") or []
        if agent.get("@type") == "Person" and agent.get("name")
    ] + [
        _member(agent, role.get("roleName") or "actor", role.get("characterName"))
        for event in events
        for role in event.get("performer") or []
        for agent in role.get("performer") or []
        if agent.get("@type") == "Person" and agent.get("name")
    ]
    audience = production.get("audience") or {}
    audience_type = audience.get("audienceType")
    first = premiere or (events[0] if events else {})
    performance_venues = {}
    for event in active:
        locations = event.get("location") or []
        if isinstance(locations, dict):
            locations = [locations]
        location = next(
            (
                item.get("name")
                for item in locations
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip()
            ),
            None,
        )
        if location and location.casefold() != (organization_name or "").casefold():
            performance_venues[_wall_time(event["startDate"])] = location
    staged_texts = _staged_texts(
        production.get("isBasedOn") or production.get("workPerformed") or [], production.get("inLanguage") or []
    )
    return _compact(
        {
            "title": _plain(production.get("name")),
            "url": url,
            "description": _plain(production.get("description")),
            "premiere": _wall_time(premiere["startDate"]) if premiere else None,
            "performance_dates": list(dict.fromkeys(_wall_time(event["startDate"]) for event in active)),
            "performance_venues": performance_venues,
            "duration": first.get("duration"),
            "suggested_min_age": audience.get("suggestedMinAge"),
            "tags": [
                *(production.get("genre") or []),
                *filter(None, [TAG_FOR_PRODUCTION_TYPE.get(production.get("productionType") or "")]),
                *([GUEST_TAG] if any("GuestPerformance" in (event.get("eventType") or []) for event in events) else []),
                *(
                    [YOUTH_TAG]
                    if isinstance(audience_type, str) and audience_type.casefold() == YOUTH_AUDIENCE_TYPE.casefold()
                    else []
                ),
            ],
            "text": staged_texts[0] if len(staged_texts) == 1 else None,
            "texts": staged_texts if len(staged_texts) > 1 else None,
            # Performers repeat per event; keep each credit once, in source order.
            "memberships": list({repr(sorted(member.items())): member for member in people}.values()),
        }
    )


def as_staged(data: object) -> object:
    """Convert an ORIF document to staged production records; any other payload is returned unchanged."""
    if not isinstance(data, dict) or data.get("@context") != ORIF_CONTEXT or "productions" not in data:
        return data
    if data.get("version") != ORIF_VERSION:
        raise ValueError(f"Unsupported ORIF version {data.get('version')!r}; expected {ORIF_VERSION!r}")
    try:
        organization_name = _plain((data.get("organization") or {}).get("name"))
        return [staged_production(production, organization_name) for production in data["productions"]]
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError(f"Invalid ORIF document: {error!r}") from error
