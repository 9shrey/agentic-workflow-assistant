"""The whole workflow in real Google mode, against a fake Google backend.

This is the check that matters for GOOGLE_API_ENABLED=true: the run reads the
mailbox, proposes reminders and follow-ups, and writes nothing to Gmail or
Calendar until a human approves, and then only what was approved.
"""

import pytest
from sqlalchemy.orm import Session

from app.agent.graph import create_initial_state, resume_workflow_after_approval, run_workflow
from app.config import settings
from app.database import init_db, sync_engine
from app.models.approval import Approval
from app.models.audit_log import AuditLog
from app.models.workflow_run import WorkflowRun
from app.tools import calendar_tool, gmail_tool
from tests.fake_google import (
    FakeGoogleHttp,
    add_calendar,
    add_mailbox,
    calendar_service,
    decode_draft,
    gmail_service,
)

FULL_REQUEST = (
    "Find all pending invoices, draft reminder emails, and schedule follow-ups."
)

INBOX = {
    "t-initech": {
        "From": '"Initech Ltd" <ar@initech.com>',
        "Subject": "Third notice: invoice #INIT-889",
        "snippet": "Invoice #INIT-889 for $3,200 is now 21 days overdue.",
    },
    "t-acme": {
        "From": "Billing <billing@acme.com>",
        "Subject": "Invoice INV-7",
        "snippet": "Your invoice INV-7 for $640. Due date: Jan 15, 2027.",
    },
    "t-news": {
        "From": "News <news@example.org>",
        "Subject": "Payment tips for small businesses",
        "snippet": "Five reads for your week",
    },
}


@pytest.fixture(autouse=True)
def setup_db():
    init_db()
    yield


@pytest.fixture
def workflow_ids() -> list[str]:
    return []


@pytest.fixture
def db(workflow_ids: list[str]) -> Session:
    """A session that deletes only the rows of the workflows these tests start."""
    with Session(sync_engine) as session:
        yield session
        for model, column in (
            (AuditLog, AuditLog.workflow_id),
            (Approval, Approval.workflow_id),
            (WorkflowRun, WorkflowRun.id),
        ):
            session.query(model).filter(column.in_(workflow_ids)).delete(
                synchronize_session=False
            )
        session.commit()


@pytest.fixture
def google(monkeypatch) -> FakeGoogleHttp:
    """Real mode, with Gmail and Calendar served by the fake backend."""
    http = FakeGoogleHttp()
    add_mailbox(http, INBOX)
    add_calendar(http)
    monkeypatch.setattr(settings, "google_api_enabled", True)
    monkeypatch.setattr(gmail_tool, "get_gmail_service", lambda: gmail_service(http))
    monkeypatch.setattr(calendar_tool, "get_calendar_service", lambda: calendar_service(http))
    return http


async def _run_to_approval(db: Session, workflow_ids: list[str]):
    workflow_id, state = await create_initial_state(FULL_REQUEST, db)
    workflow_ids.append(workflow_id)
    state = await run_workflow(workflow_id, state, db, stop_at_approval=True)
    return workflow_id, state


def _approval(state, approval_type: str, to_or_summary: str) -> dict:
    return next(
        a
        for a in state.pending_approvals
        if a["approval_type"] == approval_type and to_or_summary in a["proposed_action"]
    )


class TestRealModeBeforeApproval:
    async def test_invoices_are_found_in_the_mailbox(self, db, workflow_ids, google):
        _, state = await _run_to_approval(db, workflow_ids)

        assert state.status == "awaiting_approval"
        assert state.errors == []
        invoices = {i.invoice_number: i for i in state.pending_invoices}
        assert set(invoices) == {"INIT-889", "INV-7"}
        assert invoices["INIT-889"].urgency == "high"
        assert invoices["INV-7"].vendor == "Acme"

    async def test_reminders_and_follow_ups_are_proposed(self, db, workflow_ids, google):
        _, state = await _run_to_approval(db, workflow_ids)

        assert {d.to for d in state.proposed_email_drafts} == {
            "ar@initech.com",
            "billing@acme.com",
        }
        # Only the invoice more than 14 days overdue gets a follow-up.
        [event] = state.proposed_calendar_events
        assert event.summary == "Follow-up: Initech Ltd - INIT-889"

    async def test_nothing_is_written_to_google_before_approval(
        self, db, workflow_ids, google
    ):
        await _run_to_approval(db, workflow_ids)

        assert google.requests, "the mailbox should have been searched"
        assert google.writes() == []


class TestRealModeAfterApproval:
    async def test_only_the_approved_draft_and_event_are_created(
        self, db, workflow_ids, google
    ):
        workflow_id, state = await _run_to_approval(db, workflow_ids)
        decisions = {a["approval_id"]: "rejected" for a in state.pending_approvals}
        decisions[_approval(state, "gmail_draft", "ar@initech.com")["approval_id"]] = "approved"
        decisions[_approval(state, "calendar_event", "Initech")["approval_id"]] = "approved"

        state = resume_workflow_after_approval(
            workflow_id, state, db, decisions=decisions
        )

        assert state.status == "completed"
        assert [w["path"] for w in google.writes()] == [
            "/gmail/v1/users/me/drafts",
            "/calendar/v3/calendars/primary/events",
        ]
        assert decode_draft(google.writes()[0])["To"] == "ar@initech.com"
        assert [d.draft_id for d in state.approved_drafts] == ["r-draft-1"]
        assert [e.event_id for e in state.approved_events] == ["g-event-1"]

    async def test_rejecting_everything_writes_nothing(self, db, workflow_ids, google):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        state = resume_workflow_after_approval(workflow_id, state, db, approved=False)

        assert state.status == "completed"
        assert google.writes() == []

    async def test_no_email_is_ever_sent(self, db, workflow_ids, google):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        resume_workflow_after_approval(workflow_id, state, db, approved=True)

        assert google.writes()
        assert not any(w["path"].endswith("/send") for w in google.requests)
        assert all(
            w["query"].get("sendUpdates") == "none"
            for w in google.writes()
            if "/calendar/" in w["path"]
        )


class TestRealModeWithoutAToken:
    async def test_the_run_reports_the_error_instead_of_using_demo_data(
        self, db, workflow_ids, monkeypatch
    ):
        monkeypatch.setattr(settings, "google_api_enabled", True)
        monkeypatch.setattr(gmail_tool, "get_gmail_service", lambda: None)

        _, state = await _run_to_approval(db, workflow_ids)

        assert state.status == "completed"
        assert state.pending_invoices == []
        assert any("no valid OAuth token" in e["error"] for e in state.errors)
