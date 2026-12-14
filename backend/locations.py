"""Resolve country and subdivision labels using ISO data and German display names."""

import gettext
import json
import math
import os
from functools import cache
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pycountry


class GeocodeError(RuntimeError):
    """Geocoding transport, configuration, or response failed."""


def _parse_geocode_results(payload: object) -> list[dict]:
    if not isinstance(payload, list):
        raise GeocodeError("Geocoding lieferte eine ungültige Antwort")
    results = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            lat = float(item["lat"])
            lon = float(item["lon"])
        except KeyError, TypeError, ValueError:
            continue
        if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        display_name = str(item.get("display_name") or "").strip()
        if display_name:
            results.append({"display_name": display_name, "lat": lat, "lon": lon})
    return results


def geocode_address(query: str, *, limit: int = 5) -> list[dict]:
    """Resolve an address to bounded, validated Maptoolkit search results."""
    query = query.strip()
    key = os.environ.get("GEOCODE_API_KEY", "").strip()
    if not query:
        raise ValueError("Adresse darf nicht leer sein")
    if not key:
        raise GeocodeError("Geocoding ist nicht konfiguriert")
    url = "https://maptoolkit.p.rapidapi.com/geocode/search?" + urlencode(
        {"q": query, "language": "de", "limit": max(1, min(limit, 10))}
    )
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "X-RapidAPI-Key": key,
            "X-RapidAPI-Host": "maptoolkit.p.rapidapi.com",
        },
    )
    try:
        with urlopen(request, timeout=10) as response:  # ruff: ignore[suspicious-url-open-usage]
            payload = json.loads(response.read(1_000_000))
    except HTTPError as exc:
        exc.close()
        raise GeocodeError(f"Geocoding HTTP error {exc.code}") from exc
    except (URLError, TimeoutError) as exc:
        raise GeocodeError("Geocoding-Anfrage ist fehlgeschlagen") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GeocodeError("Geocoding lieferte eine ungültige Antwort") from exc
    return _parse_geocode_results(payload)


@cache
def _countries() -> dict[str, str]:
    german = gettext.translation("iso3166-1", pycountry.LOCALES_DIR, languages=["de"]).gettext
    result = {}
    for country in pycountry.countries:
        for field in ("alpha_2", "alpha_3", "name", "official_name", "common_name"):
            if name := getattr(country, field, None):
                result[name.casefold()] = german(country.name)
                result[german(name).casefold()] = german(country.name)
    return result


@cache
def _subdivisions() -> dict[str, set[tuple[str, str]]]:
    german = gettext.translation("iso3166-2", pycountry.LOCALES_DIR, languages=["de"]).gettext
    # ISO data and its German catalog omit these common local spellings.
    names = {
        "DE-HB": ("Freie Hansestadt Bremen", "Bremen"),
        "DE-HH": ("Freie und Hansestadt Hamburg", "Hamburg"),
        "CH-BE": ("Bern", "Bern"),
        "CH-FR": ("Freiburg", "Freiburg"),
        "CH-SG": ("St. Gallen", "St. Gallen"),
    }
    result: dict[str, set[tuple[str, str]]] = {}
    countries = _countries()
    for item in pycountry.subdivisions:
        alias, region = names.get(item.code, (german(item.name), german(item.name)))
        location = (countries[item.country_code.casefold()], region)
        for name in (item.code, item.name, german(item.name), alias, region):
            result.setdefault(name.casefold(), set()).add(location)
            if item.type == "Canton" and name != item.code:
                result.setdefault(f"kanton {name.casefold()}", set()).add(location)
    return result


def split_country(value: str | None) -> tuple[str | None, str | None]:
    """Return German country and region names; preserve unknown or ambiguous labels."""
    label = (value or "").strip()
    key = label.casefold()
    if country := _countries().get(key):
        return country, None
    matches = _subdivisions().get(key, set())
    return next(iter(matches)) if len(matches) == 1 else (label or None, None)
