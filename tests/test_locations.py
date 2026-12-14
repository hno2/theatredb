import json
from io import BytesIO

import pytest

from backend.locations import GeocodeError, geocode_address, split_country


def test_geocode_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOCODE_API_KEY", "test-key")

    def fake_urlopen(request, timeout):
        assert timeout == 10
        assert "maptoolkit.p.rapidapi.com/geocode/search?" in request.full_url
        assert request.get_header("X-rapidapi-key") == "test-key"
        assert request.get_header("X-rapidapi-host") == "maptoolkit.p.rapidapi.com"
        return BytesIO(
            json.dumps(
                [
                    {"display_name": "Kirchengasse 9, Wien", "lat": "48.2006928", "lon": "16.3522368"},
                    {"display_name": "Ungültig", "lat": "nan", "lon": "16"},
                ]
            ).encode()
        )

    monkeypatch.setattr("backend.locations.urlopen", fake_urlopen)
    assert geocode_address("Kirchengasse 9, Wien") == [
        {"display_name": "Kirchengasse 9, Wien", "lat": 48.2006928, "lon": 16.3522368}
    ]


def test_geocode_address_requires_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEOCODE_API_KEY", raising=False)
    with pytest.raises(GeocodeError, match="nicht konfiguriert"):
        geocode_address("Wien")


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        (" deu ", ("Deutschland", None)),
        ("Federal Republic of Germany", ("Deutschland", None)),
        ("Austria", ("Österreich", None)),
        ("Switzerland", ("Schweiz", None)),
        ("France", ("Frankreich", None)),
        ("FR", ("Frankreich", None)),
        ("Bayern", ("Deutschland", "Bayern")),
        ("Freie Hansestadt Bremen", ("Deutschland", "Bremen")),
        ("Freie und Hansestadt Hamburg", ("Deutschland", "Hamburg")),
        ("Wien", ("Österreich", "Wien")),
        ("Kanton Bern", ("Schweiz", "Bern")),
        ("CH-BE", ("Schweiz", "Bern")),
        ("Kanton Freiburg", ("Schweiz", "Freiburg")),
        ("Kanton St. Gallen", ("Schweiz", "St. Gallen")),
        ("Kanton Tessin", ("Schweiz", "Tessin")),
        ("Kanton Capellen", ("Luxemburg", "Capellen")),
        ("New York", ("Vereinigte Staaten", "New York")),
        ("San José", ("San José", None)),
        (" Unknown place ", ("Unknown place", None)),
        ("", (None, None)),
        (None, (None, None)),
    ],
)
def test_split_country(label, expected):
    assert split_country(label) == expected
