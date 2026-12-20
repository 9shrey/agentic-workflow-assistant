"""Drafts and calendar events are written only after a human approves them.

The proposal steps used to call the draft and calendar tools directly, so with
the real Google adapters a draft or event would already exist before anyone
had approved it. These tests watch every call to the write tools.
"""

import pytest
from sqlalchemy.orm import Session

from app.agent import nodes
from app.agent.graph import create_initial_state, resume_workflow_after_approval, run_workflow
from app.database import init_db, sync_engine
from app.models.approval import Approval
from app.models.audit_log import AuditLog
from app.models.workflow_run import WorkflowRun
from app.tools.mock_tools import mock_create_calendar_event, mock_draft_email

FULL_REQUEST = (
    "Find all pending invoices, draft reminder emails, and schedule follow-ups."
)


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
def writes(monkeypatch) -> list[tuple[str, object]]:
    """Record every call to the write tools, then behave like the mocks."""
    calls: list[tuple[str, object]] = []

    def draft_email(input_data, db):
        calls.append(("draft_email", input_data))
        return mock_draft_email(input_data, db)

    def create_calendar_event(input_data, db):
        calls.append(("create_calendar_event", input_data))
        return mock_create_calendar_event(input_data, db)

    monkeypatch.setattr(nodes, "draft_email", draft_email)
    monkeypatch.setattr(nodes, "create_calendar_event", create_calendar_event)
    return calls


async def _run_to_approval(db: Session, workflow_ids: list[str]):
    workflow_id, state = await create_initial_state(FULL_REQUEST, db)
    workflow_ids.append(workflow_id)
    state = await run_workflow(workflow_id, state, db, stop_at_approval=True)
    assert state.status == "awaiting_approval"
    return workflow_id, state


def _first(state, approval_type: str) -> dict:
    return next(a for a in state.pending_approvals if a["approval_type"] == approval_type)


class TestNothingIsWrittenBeforeApproval:
    async def test_proposing_drafts_and_events_calls_no_write_tool(
        self, db, workflow_ids, writes
    ):
        _, state = await _run_to_approval(db, workflow_ids)

        assert state.proposed_email_drafts
        assert state.proposed_calendar_events
        assert writes == []

    async def test_reviewer_sees_the_whole_email(self, db, workflow_ids, writes):
        _, state = await _run_to_approval(db, workflow_ids)

        payloads = {
            a["proposed_payload"]["proposal_id"]: a["proposed_payload"]
            for a in state.pending_approvals
            if a["approval_type"] == "gmail_draft"
        }
        for draft in state.proposed_email_drafts:
            assert payloads[draft.proposal_id]["body"] == draft.body
            assert payloads[draft.proposal_id]["to"] == draft.to

    async def test_rejecting_everything_writes_nothing(self, db, workflow_ids, writes):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        state = resume_workflow_after_approval(workflow_id, state, db, approved=False)

        assert state.status == "completed"
        assert writes == []


class TestApprovedActionsAreCreated:
    async def test_only_the_approved_items_are_written(self, db, workflow_ids, writes):
        workflow_id, state = await _run_to_approval(db, workflow_ids)
        draft_approval = _first(state, "gmail_draft")
        event_approval = _first(state, "calendar_event")

        decisions = {a["approval_id"]: "rejected" for a in state.pending_approvals}
        decisions[draft_approval["approval_id"]] = "approved"
        decisions[event_approval["approval_id"]] = "approved"
        state = resume_workflow_after_approval(
            workflow_id, state, db, decisions=decisions
        )

        assert [(name, call.proposal_id) for name, call in writes] == [
            ("draft_email", draft_approval["proposed_payload"]["proposal_id"]),
            ("create_calendar_event", event_approval["proposed_payload"]["proposal_id"]),
        ]
        assert len(state.approved_drafts) == 1
        assert len(state.approved_events) == 1

    async def test_the_approved_email_is_written_in_full(self, db, workflow_ids, writes):
        workflow_id, state = await _run_to_approval(db, workflow_ids)
        approved = _first(state, "gmail_draft")["proposed_payload"]

        resume_workflow_after_approval(
            workflow_id,
            state,
            db,
            decisions={_first(state, "gmail_draft")["approval_id"]: "approved"},
        )

        [(_, written)] = writes
        assert (written.to, written.subject, written.body, written.thread_id) == (
            approved["to"],
            approved["subject"],
            approved["body"],
            approved["thread_id"],
        )

    async def test_each_write_is_audit_logged(self, db, workflow_ids, writes):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        state = resume_workflow_after_approval(workflow_id, state, db, approved=True)

        logged = (
            db.query(AuditLog)
            .filter(
                AuditLog.workflow_id == workflow_id,
                AuditLog.tool_name.in_(["draft_email", "create_calendar_event"]),
            )
            .all()
        )
        assert len(logged) == len(writes)
        assert {entry.status for entry in logged} == {"success"}


class TestAFailedWrite:
    @pytest.fixture
    def first_draft_fails(self, monkeypatch) -> list[str]:
        attempted: list[str] = []

        def draft_email(input_data, db):
            attempted.append(input_data.proposal_id)
            if len(attempted) == 1:
                raise RuntimeError("Gmail is unavailable")
            return mock_draft_email(input_data, db)

        monkeypatch.setattr(nodes, "draft_email", draft_email)
        return attempted

    async def test_does_not_stop_the_other_approved_actions(
        self, db, workflow_ids, first_draft_fails
    ):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        state = resume_workflow_after_approval(workflow_id, state, db, approved=True)

        assert len(first_draft_fails) == len(state.proposed_email_drafts)
        assert len(state.approved_drafts) == len(state.proposed_email_drafts) - 1
        assert state.status == "completed"

    async def test_is_recorded_as_an_error(self, db, workflow_ids, first_draft_fails):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        state = resume_workflow_after_approval(workflow_id, state, db, approved=True)

        failed_id = first_draft_fails[0]
        assert any(
            e["step"] == "draft_email" and failed_id in e["error"] for e in state.errors
        )
        failed_log = (
            db.query(AuditLog)
            .filter(AuditLog.workflow_id == workflow_id, AuditLog.status != "success")
            .one()
        )
        assert failed_log.tool_name == "draft_email"
        assert "Gmail is unavailable" in failed_log.error_message
