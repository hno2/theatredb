from typing import NoReturn
from urllib.error import URLError

import pytest

from backend import gnd, wikidata
from backend.mentions import Catalog
from frontend.management import authority
from frontend.management.filters import field_value_options
from frontend.management.uifactory import _fk_entities, _production_choices
from frontend.views import mentions


def _offline(*_args: object, **_kwargs: object) -> NoReturn:
    raise URLError("network disabled in tests")


@pytest.fixture(autouse=True)
def _no_authority_network(monkeypatch):
    """Opened management panels can look up GND/Wikidata; tests must never reach them by accident."""
    monkeypatch.setattr(gnd, "urlopen", _offline)
    monkeypatch.setattr(wikidata, "urlopen", _offline)
    for cached in (
        authority._search,
        authority._fetch,
        authority._predecessors,
        field_value_options,
        _production_choices,
        _fk_entities,
    ):
        cached.clear()


@pytest.fixture(autouse=True)
def _no_implicit_mention_database(monkeypatch):
    """View unit tests opt into a mention catalog instead of querying the real DB."""
    monkeypatch.setattr(mentions, "_catalog", lambda: Catalog([]))
