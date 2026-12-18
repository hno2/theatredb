from uuid import UUID

import pytest
from sqlmodel import Session, select
from streamlit.testing.v1 import AppTest

from backend import easy_edit, easy_edit_jobs
from backend.ai import AIError
from backend.crawling import queue as background_queue
from backend.models import (
    EntitySource,
    Organization,
    Person,
    Production,
    ProductionMembership,
    ProductionText,
    ReconciliationCase,
    SourceRecord,
    Text,
    TextContribution,
)
from backend.production_import import production_review, resolve_production_case
from backend.reconciliation import approve_case, list_mergeable_cases


@pytest.fixture
def theatre(db):
    with Session(db) as session:
        row = Organization(name="Kammertheater Karlsruhe")
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


def proposal(title, *, theatre=None):
    return {
        "title": title,
        "theatre": theatre,
        "description": "Eine Komödie",
        "premiere": None,
        "performance_dates": ["2007-07-26T19:30", "2007-07-27T19:30"],
        "venue": "Kammertheater",
        "critics": ["Einfach klasse"],
        "text_title": title,
        "authors": ["Yasmina Reza"],
        "memberships": [{"name": "István Bödy", "role_name": "Regie"}],
    }


def draft(title, *, theatre=None):
    person = lambda name: {"@type": "Person", "name": name}
    return {
        "production": {
            "@type": "Play",
            "name": title,
            "description": "Eine Komödie",
            "creator": [{"@type": "Role", "roleName": "Regie", "creator": [person("István Bödy")]}],
            "isBasedOn": [{"@type": "Play", "name": title, "author": [person("Yasmina Reza")]}],
            "events": [],
        },
        "evidence": {
            "theatre": theatre,
            "venue": "Kammertheater",
            "events": [
                {"@type": "Event", "startDate": "2007-07-26", "eventType": ["Premiere"], "location": []},
                {"@type": "Event", "startDate": "2007-07-27T19:30", "eventType": [], "location": []},
            ],
        },
    }


def test_extraction_saves_two_durable_cases_without_catalogue_writes(db, theatre, monkeypatch):
    results = [draft("Kunst", theatre=theatre.name), draft("Ein spanisches Stück")]
    results[0]["production"]["events"] = [results[0]["evidence"]["events"].pop()]

    def complete(prompt, schema, *, timeout, structured):
        assert timeout == 900
        assert structured is True
        return {"productions": results}

    monkeypatch.setattr(easy_edit, "complete_json", complete)
    text = "Kunst und Ein spanisches Stück"
    extracted = easy_edit.extract(text)
    assert extracted == results
    assert extracted[0]["production"]["events"] == []
    assert len(extracted[0]["evidence"]["events"]) == 2
    with Session(db) as session:
        ids = easy_edit.queue(session, text, extracted, actor_id="editor")
        session.commit()
    with Session(db) as session:
        cases = session.exec(select(ReconciliationCase)).all()
        assert len(ids) == len(cases) == 2
        assert all(case.context["pasted_evidence"] == text and case.status == "pending" for case in cases)
        assert session.exec(select(Production)).all() == []
        assert easy_edit.suggested_theatre(session, theatre.name) == theatre.id
        assert easy_edit.suggested_theatre(session, None) is None
    assert list_mergeable_cases(kind="production") == []
    with pytest.raises(ValueError, match="Easy Edit"):
        approve_case(ids[0], revision="", actor_id="editor", allow_create=True)


def test_orif_draft_preserves_incomplete_events_and_imports_only_after_review(db, theatre):
    record = draft("Kunst", theatre=theatre.name)
    with Session(db) as session:
        case_id = easy_edit.queue(session, "Pasted evidence", [record], actor_id="editor")[0]
        easy_edit.prepare_review(session, case_id, record, theatre.id, actor_id="editor")
        session.commit()
        assert not session.exec(select(Production)).all()
    review = production_review(case_id)
    production_id = resolve_production_case(case_id, revision=review["revision"], actor_id="editor", create=True)
    with Session(db) as session:
        production = session.get(Production, production_id)
        assert production is not None
        assert production.performance_dates == ["2007-07-26", "2007-07-27T19:30"]
        assert production.performance_venues == {
            "2007-07-26": "Kammertheater",
            "2007-07-27T19:30": "Kammertheater",
        }
        assert production.premiere is not None
        assert production.premiere.date().isoformat() == "2007-07-26"
        assert production.critics == []
        assert session.exec(select(Text).where(Text.title == "Kunst")).one()
        assert session.exec(select(Person).where(Person.name == "István Bödy")).one()
        source = session.exec(select(SourceRecord).where(SourceRecord.entity_id == production_id)).one()
        assert source.payload["pasted_evidence"] == "Pasted evidence"
        assert source.external_url is None


def test_review_imports_only_after_approval_and_preserves_original_evidence(db, theatre):
    record = proposal("Kunst", theatre=theatre.name)
    with Session(db) as session:
        unrelated = Production(name="Unrelated", organization_id=theatre.id)
        session.add(unrelated)
        case_id = easy_edit.queue(session, "Pasted evidence", [record], actor_id="editor")[0]
        session.commit()
    with Session(db) as session:
        easy_edit.prepare_review(session, case_id, record, theatre.id, actor_id="editor")
        session.commit()
        assert len(session.exec(select(Production)).all()) == 1
    review = production_review(case_id)
    assert review["target"] is None
    created_id = resolve_production_case(case_id, revision=review["revision"], actor_id="editor", create=True)
    with Session(db) as session:
        production = session.get(Production, created_id)
        assert production is not None
        assert production.name == "Kunst"
        assert production.performance_dates == record["performance_dates"]
        assert production.performance_venues == dict.fromkeys(record["performance_dates"], "Kammertheater")
        assert production.critics == ["Einfach klasse"]
        assert session.exec(select(ProductionText).where(ProductionText.production_id == created_id)).first()
        assert session.exec(select(Text).where(Text.title == "Kunst")).first()
        person = session.exec(select(Person).where(Person.name == "István Bödy")).one()
        assert session.exec(
            select(ProductionMembership).where(
                ProductionMembership.production_id == created_id, ProductionMembership.person_id == person.id
            )
        ).first()
        source = session.exec(select(SourceRecord).where(SourceRecord.entity_id == created_id)).one()
        assert source.payload["pasted_evidence"] == "Pasted evidence"
        assert source.external_url is None
        assert all(link.external_url is None for link in session.exec(select(EntitySource)).all())
        case = session.get(ReconciliationCase, case_id)
        assert case is not None and case.status == "approved"


def test_invalid_proposal_does_not_queue_or_transition(db, theatre):
    bad = proposal("Kunst")
    bad["performance_dates"] = ["2007-02-31"]
    with Session(db) as session, pytest.raises(ValueError):
        easy_edit.queue(session, "Evidence", [bad], actor_id="editor")
    with Session(db) as session:
        assert session.exec(select(ReconciliationCase)).all() == []
        case_id = easy_edit.queue(session, "Evidence", [proposal("Kunst")], actor_id="editor")[0]
        session.commit()
    with Session(db) as session, pytest.raises(ValueError):
        easy_edit.prepare_review(session, case_id, bad, theatre.id, actor_id="editor")
    with Session(db) as session:
        case = session.get(ReconciliationCase, case_id)
        assert case is not None and case.operation == easy_edit.EASY_EDIT


def test_review_reuses_matching_text_and_person(db, theatre):
    with Session(db) as session:
        author = Person(name="Yasmina Reza")
        director = Person(name="István Bödy")
        text = Text(title="Kunst")
        session.add_all([author, director, text])
        session.flush()
        session.add(TextContribution(text_id=text.id, person_id=author.id, role="author"))
        record = proposal("Kunst")
        case_id = easy_edit.queue(session, "Evidence", [record], actor_id="editor")[0]
        easy_edit.prepare_review(session, case_id, record, theatre.id, actor_id="editor")
        session.commit()
        text_id, director_id = text.id, director.id
    review = production_review(case_id, create=True)
    production_id = resolve_production_case(case_id, revision=review["revision"], actor_id="editor", create=True)
    with Session(db) as session:
        link = session.exec(select(ProductionText).where(ProductionText.production_id == production_id)).one()
        assert link.text_id == text_id
        credit = session.exec(
            select(ProductionMembership).where(ProductionMembership.production_id == production_id)
        ).one()
        assert credit.person_id == director_id


def test_no_work_is_invented_when_source_does_not_name_one(db, theatre):
    record = proposal("Festival")
    record["text_title"] = None
    record["authors"] = []
    with Session(db) as session:
        case_id = easy_edit.queue(session, "Evidence", [record], actor_id="editor")[0]
        easy_edit.prepare_review(session, case_id, record, theatre.id, actor_id="editor")
        session.commit()
    review = production_review(case_id, create=True)
    resolve_production_case(case_id, revision=review["revision"], actor_id="editor", create=True)
    with Session(db) as session:
        assert not session.exec(select(Text)).all()


def test_easy_edit_interface_queues_and_opens_review(db, theatre, monkeypatch):
    jobs = []
    monkeypatch.setattr(background_queue, "enqueue_easy_edit", lambda session, case_id: jobs.append(case_id) or 1)
    monkeypatch.setattr(easy_edit, "extract", lambda text: [draft("Kunst", theatre=theatre.name)])
    app = AppTest.from_string("from frontend.management.reconciliation import render\nrender()", default_timeout=10)
    app.session_state["reconciliation_tab"] = "Easy Edit"
    app.run()
    assert not app.button(key="easy_edit_extract").disabled
    app.text_area(key="easy_edit_text").set_value("Source text")
    app.button(key="easy_edit_extract").click().run()
    assert not app.exception
    assert len(jobs) == 1
    with Session(db) as session:
        job = session.get(ReconciliationCase, UUID(jobs[0]))
        assert job is not None and job.status == "queued"
        assert job.context["pasted_evidence"] == "Source text"
        assert not session.exec(select(Production)).all()
    easy_edit_jobs.execute_extraction(jobs[0])
    app = AppTest.from_string("from frontend.management.reconciliation import render\nrender()", default_timeout=10)
    app.session_state["reconciliation_tab"] = "Easy Edit"
    app.run()
    app.button(key=f"easy_edit_queue_{jobs[0]}").click().run()
    assert not app.exception
    with Session(db) as session:
        job = session.get(ReconciliationCase, UUID(jobs[0]))
        assert job is not None and job.status == "approved"
        case_id = UUID(job.context["case_ids"][0])
    app = AppTest.from_string("from frontend.management.reconciliation import render\nrender()", default_timeout=10)
    app.session_state["reconciliation_tab"] = "Produktionen (1)"
    app.run()
    assert not app.exception
    app.button(key=f"easy_next_{case_id}").click().run()
    assert not app.exception
    with Session(db) as session:
        case = session.get(ReconciliationCase, case_id)
        assert case is not None and case.operation == "production_upload"
        assert not session.exec(select(Production)).all()


def test_failed_extraction_can_be_retried_without_losing_input(db, monkeypatch):
    enqueued = []
    monkeypatch.setattr(background_queue, "enqueue_easy_edit", lambda session, case_id: enqueued.append(case_id) or 1)
    case_id = easy_edit_jobs.start("Original", actor_id="editor")

    def fail(_text):
        raise AIError("AI HTTP error 401")

    monkeypatch.setattr(easy_edit, "extract", fail)
    with pytest.raises(AIError, match="401"):
        easy_edit_jobs.execute_extraction(str(case_id))
    job = easy_edit_jobs.jobs(actor_id="editor")[0]
    assert job["status"] == "failed"
    assert "401" in job["context"]["error"]
    assert easy_edit_jobs.jobs(actor_id="other") == []
    with pytest.raises(ValueError):
        easy_edit_jobs.retry(case_id, actor_id="other")
    easy_edit_jobs.retry(case_id, actor_id="editor")
    assert len(enqueued) == 2
    monkeypatch.setattr(easy_edit, "extract", lambda text: [proposal(text)])
    easy_edit_jobs.execute_extraction(str(case_id))
    easy_edit_jobs.execute_extraction(str(case_id))
    result = easy_edit_jobs.jobs(actor_id="editor")[0]
    assert result["status"] == "extracted"
    assert result["context"]["pasted_evidence"] == "Original"
    assert result["context"]["proposals"][0]["title"] == "Original"
    ids = easy_edit_jobs.save_proposals(case_id, result["context"]["proposals"], actor_id="editor")
    with pytest.raises(ValueError, match="bereits"):
        easy_edit_jobs.save_proposals(case_id, result["context"]["proposals"], actor_id="editor")
    assert len(ids) == 1


def test_enqueue_failure_rolls_back_saved_input(db, monkeypatch):
    def fail(_session, _case_id):
        raise ValueError("queue unavailable")

    monkeypatch.setattr(background_queue, "enqueue_easy_edit", fail)
    with pytest.raises(ValueError, match="queue unavailable"):
        easy_edit_jobs.start("Source", actor_id="editor")
    assert easy_edit_jobs.jobs(actor_id="editor") == []
