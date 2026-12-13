import logging
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn
from urllib.error import URLError

import pytest
import streamlit as st
from sqlalchemy import Engine, event
from sqlmodel import SQLModel, create_engine

from backend import gnd, user_management, wikidata
from backend.mentions import Catalog


class _BareStreamlitNotices(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return message != "No runtime found, using MemoryCacheStorageManager" and not (
            message.startswith("Thread '")
            and message.endswith(": missing ScriptRunContext! This warning can be ignored when running in bare mode.")
        )


_BARE_STREAMLIT_NOTICES = _BareStreamlitNotices()
_BARE_STREAMLIT_LOGGERS = (
    "streamlit.runtime.caching.cache_data_api",
    "streamlit.runtime.scriptrunner_utils.script_run_context",
)


def pytest_configure() -> None:
    for name in _BARE_STREAMLIT_LOGGERS:
        logging.getLogger(name).addFilter(_BARE_STREAMLIT_NOTICES)


def pytest_unconfigure() -> None:
    for name in _BARE_STREAMLIT_LOGGERS:
        logging.getLogger(name).removeFilter(_BARE_STREAMLIT_NOTICES)


@pytest.fixture(scope="session")
def database_schema(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("database-schema") / "schema.db"
    engine = create_engine(f"sqlite:///{path}")
    try:
        SQLModel.metadata.create_all(engine)
    finally:
        engine.dispose()
    return path


@pytest.fixture(scope="session")
def database_template(database_schema) -> Path:
    """Override with an immutable seeded snapshot when a module shares initial data."""
    return database_schema


@pytest.fixture
def database(database_template, tmp_path, monkeypatch) -> Iterator[Engine]:
    path = tmp_path / "test.db"
    shutil.copyfile(database_template, path)
    engine = create_engine(f"sqlite:///{path}")
    monkeypatch.setattr(user_management, "_get_engine", lambda: engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db(database) -> Engine:
    @event.listens_for(database, "connect")
    def enable_foreign_keys(connection, _) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    return database


def _offline(*_args: object, **_kwargs: object) -> NoReturn:
    raise URLError("network disabled in tests")


@pytest.fixture(autouse=True)
def _streamlit_environment(monkeypatch):
    """Keep caches and implicit network/database reads isolated between AppTest cases."""
    from frontend.views import mentions  # ruff: ignore[import-outside-top-level]

    monkeypatch.setattr(gnd, "urlopen", _offline)
    monkeypatch.setattr(wikidata, "urlopen", _offline)
    monkeypatch.setattr(mentions, "_catalog", lambda: Catalog([]))
    st.cache_data.clear()
    yield
    st.cache_data.clear()
