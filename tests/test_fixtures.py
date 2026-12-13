import logging
import uuid

import pytest
import streamlit as st
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from backend.models import Production, Text
from backend.user_management import get_session


@st.cache_data(show_spinner=False)
def _cached_text_titles():
    with get_session() as session:
        return list(session.exec(select(Text.title)))


@pytest.mark.parametrize("case", [1, 2])
def test_database_snapshot_isolates_committed_data(database, case):
    with Session(database) as session:
        assert not session.exec(select(Text)).all()
        session.add(Text(title=f"Committed in case {case}"))
        session.commit()
    assert _cached_text_titles() == [f"Committed in case {case}"]


def test_shared_database_keeps_foreign_keys(db):
    with Session(db) as session:
        session.add(Production(name="Orphan", organization_id=uuid.uuid4()))
        with pytest.raises(IntegrityError):
            session.commit()


def test_bare_streamlit_notices_keep_other_warnings(caplog):
    cache = logging.getLogger("streamlit.runtime.caching.cache_data_api")
    context = logging.getLogger("streamlit.runtime.scriptrunner_utils.script_run_context")
    cache.warning("No runtime found, using MemoryCacheStorageManager")
    context.warning(
        "Thread 'MainThread': missing ScriptRunContext! This warning can be ignored when running in bare mode."
    )
    cache.warning("Unexpected cache failure")
    context.warning("Unexpected script failure")
    assert caplog.messages == ["Unexpected cache failure", "Unexpected script failure"]
