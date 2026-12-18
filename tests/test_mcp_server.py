import asyncio
import sys
from uuid import UUID

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import HttpUrl
from sqlmodel import Session, select

from backend import mcp_server
from backend.models import (
    EntitySource,
    EntityType,
    LineageRelation,
    Organization,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    ReconciliationCase,
    Source,
    Text,
    TextLineage,
)
from tests.test_easy_edit import draft


@pytest.fixture
def catalogue(db, monkeypatch):
    monkeypatch.setenv("THEATERDB_MCP_ACTOR", "test-editor")
    with Session(db) as session:
        rows = [
            Text(title="Hamlet"),
            Text(title="Hamletmaschine"),
            Person(name="István Bödy"),
            Organization(name="Testtheater"),
            Source(name="Wikidata"),
        ]
        session.add_all(rows)
        session.flush()
        ids = tuple(row.id for row in rows)
        session.commit()
        return ids


def test_stdio_alias_search_lineage_and_undo(db, catalogue):
    hamlet, adaptation, *_ = catalogue

    async def edit():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "backend.mcp_server"],
            env={"THEATERDB_DATABASE_URL": str(db.url), "THEATERDB_MCP_ACTOR": "test-editor"},
        )
        async with asyncio.timeout(30), stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            alias = await client.call_tool(
                "add_alias", {"kind": "text", "entity_id": str(hamlet), "alias": "The Tragedy of Hamlet"}
            )
            assert not alias.isError, alias.content
            assert alias.structuredContent is not None
            result = await client.call_tool("search_similar", {"kind": "text", "query": "The Tragedy of Hamlet"})
            assert not result.isError, result.content
            assert result.structuredContent is not None
            assert result.structuredContent["result"][0]["id"] == str(hamlet)
            lineage = await client.call_tool(
                "link_text_lineage",
                {"source_text_id": str(hamlet), "derived_text_id": str(adaptation), "relation": "adaptation"},
            )
            assert not lineage.isError, lineage.content
            return UUID(alias.structuredContent["undo_id"])

    token = asyncio.run(edit())
    with Session(db) as session:
        edge = session.exec(select(TextLineage)).one()
        assert (edge.source_text_id, edge.derived_text_id, edge.relation) == (
            hamlet,
            adaptation,
            LineageRelation.ADAPTATION,
        )
    preview = mcp_server.preview_merge("text", [hamlet, adaptation], hamlet)
    with pytest.raises(ValueError, match="lineage relationship"):
        mcp_server.merge_duplicates("text", [hamlet, adaptation], hamlet, preview["revision"], "Same title")
    assert mcp_server.undo(token)["status"] == "undone"
    assert mcp_server.search_similar(EntityType.TEXT, "The Tragedy of Hamlet") == []


def test_merge_has_a_changelog_and_restores_both_ids(db, catalogue):
    hamlet, *_ = catalogue
    with Session(db) as session:
        duplicate = Text(title="Hamlet")
        session.add(duplicate)
        session.flush()
        duplicate_id = duplicate.id
        session.commit()
    ids = [hamlet, duplicate_id]
    preview = mcp_server.preview_merge("text", ids, hamlet)
    with pytest.raises(ValueError, match="since preview"):
        mcp_server.merge_duplicates("text", ids, hamlet, "stale", "Same work")
    applied = mcp_server.merge_duplicates("text", ids, hamlet, preview["revision"], "Same work")
    assert mcp_server.changelog()[0]["reason"] == "Same work"
    assert mcp_server.changelog()[0]["undo_id"] == applied["undo_id"]
    mcp_server.undo(UUID(applied["undo_id"]))
    assert mcp_server.changelog()[0]["status"] == "undone"
    preview = mcp_server.preview_merge("text", ids, hamlet)
    applied_again = mcp_server.merge_duplicates("text", ids, hamlet, preview["revision"], "Same work, again")
    assert [entry["status"] for entry in mcp_server.changelog()] == ["approved", "undone"]
    mcp_server.undo(UUID(applied_again["undo_id"]))
    with Session(db) as session:
        assert all(session.get(Text, row_id) is not None for row_id in ids)


def test_source_link_is_idempotent_and_reversible(db, catalogue):
    hamlet, adaptation, *_ = catalogue
    url = HttpUrl("https://www.wikidata.org/wiki/Q41567")
    linked = mcp_server.link_source(EntityType.TEXT, hamlet, "Wikidata", url)
    assert not mcp_server.link_source(EntityType.TEXT, hamlet, "Wikidata", url)["changed"]
    with pytest.raises(ValueError, match="already linked"):
        mcp_server.link_source(EntityType.TEXT, adaptation, "Wikidata", HttpUrl("https://wikidata.org/entity/Q41567"))
    with Session(db) as session:
        assert session.exec(select(EntitySource)).one().external_id == "Q41567"
    mcp_server.undo(UUID(linked["undo_id"]))
    with Session(db) as session:
        assert session.exec(select(EntitySource)).all() == []


def test_production_publication_and_undo_are_atomic(db, catalogue, monkeypatch):
    hamlet, _, director, theatre, _ = catalogue
    monkeypatch.setattr(mcp_server.easy_edit, "extract", lambda text: [draft("Hamlet", theatre="Testtheater")])
    proposal = asyncio.run(mcp_server.extract_productions(text="Hamlet in Testtheater"))[0]
    case_id = UUID(proposal["id"])
    assert proposal["suggested_organization_id"] == theatre
    with pytest.raises(ValueError, match="one existing ID"):
        mcp_server.create_production(case_id, theatre)
    made = mcp_server.create_production(case_id, theatre, [director], [hamlet])
    production_id, token = UUID(made["target_id"]), UUID(made["undo_id"])
    with Session(db) as session:
        assert session.exec(select(ProductionText)).one().text_id == hamlet
        assert session.exec(select(ProductionMembership)).one().person_id == director
        row = session.get(Production, production_id)
        assert row is not None
        assert "2007-07-26" in row.performance_dates
        row.description = "Later edit"
        session.commit()
    with pytest.raises(ValueError, match="changed"):
        mcp_server.undo(token)
    assert mcp_server.changelog()[0]["status"] == "approved"
    with Session(db) as session:
        row = session.get(Production, production_id)
        assert row is not None
        row.description = "Eine Komödie"
        session.commit()
    assert mcp_server.undo(token)["status"] == "undone"
    with Session(db) as session:
        assert session.get(Production, production_id) is None
        case = session.get(ReconciliationCase, case_id)
        assert case is not None and case.status == "pending"
        assert session.get(Person, director)
        assert session.get(Text, hamlet)


def test_url_import_rejects_unconfigured_origin(monkeypatch):
    monkeypatch.setenv("THEATERDB_MCP_IMPORT_ORIGINS", "https://theatre.example")
    with pytest.raises(ValueError, match="outside configured origin"):
        asyncio.run(mcp_server._page("https://somewhere-else.example/programme"))
