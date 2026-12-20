"""Edge cases at the approval checkpoint."""

import pytest
from sqlalchemy.orm import Session

from app.agent import nodes
from app.agent.graph import (
    build_workflow_graph,
    create_initial_state,
    resume_workflow_after_approval,
    run_workflow,
)
from app.database import init_db, sync_engine
from app.models.approval import Approval
from app.models.audit_log import AuditLog
from app.models.workflow_run import WorkflowRun
from app.schemas.tool_schemas import EmailSearchOutput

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
    """A session that deletes only the rows of the workflows these tests start.

    The tests share the local development database, so wiping whole tables
    would erase the developer's own workflow history.
    """
    with Session(sync_engine) as session:
        yield session
        session.query(AuditLog).filter(AuditLog.workflow_id.in_(workflow_ids)).delete(
            synchronize_session=False
        )
        session.query(Approval).filter(Approval.workflow_id.in_(workflow_ids)).delete(
            synchronize_session=False
        )
        session.query(WorkflowRun).filter(WorkflowRun.id.in_(workflow_ids)).delete(
            synchronize_session=False
        )
        session.commit()


async def _run_to_approval(db: Session, workflow_ids: list[str]):
    workflow_id, state = await create_initial_state(FULL_REQUEST, db)
    workflow_ids.append(workflow_id)
    state = await run_workflow(workflow_id, state, db, stop_at_approval=True)
    return workflow_id, state


class TestNothingToApprove:
    """With no pending invoices there is nothing to approve, so the run must
    finish rather than pause for decisions that can never be made."""

    @pytest.fixture(autouse=True)
    def empty_inbox(self, monkeypatch):
        monkeypatch.setattr(
            nodes, "search_email", lambda input_data, db: EmailSearchOutput()
        )

    async def test_run_completes_instead_of_waiting(self, db, workflow_ids):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        assert state.status == "completed"
        assert state.pending_approvals == []
        assert "0 pending invoices found" in state.final_response

    async def test_graph_is_not_left_paused(self, db, workflow_ids):
        workflow_id, _ = await _run_to_approval(db, workflow_ids)

        snapshot = build_workflow_graph(db).get_state(
            {"configurable": {"thread_id": workflow_id}}
        )
        assert snapshot.next == ()

    async def test_no_approval_rows_are_created(self, db, workflow_ids):
        workflow_id, _ = await _run_to_approval(db, workflow_ids)

        rows = db.query(Approval).filter(Approval.workflow_id == workflow_id).count()
        assert rows == 0

    async def test_persisted_run_is_completed(self, db, workflow_ids):
        workflow_id, _ = await _run_to_approval(db, workflow_ids)

        run = db.query(WorkflowRun).filter(WorkflowRun.id == workflow_id).one()
        assert run.status == "completed"


class TestRemindersToTheSameAddress:
    """Two reminders to one address are two actions with separate decisions.

    Approval rows used to be matched on their action text, "Create Gmail draft
    to <address>", so every draft to that address shared one approval row:
    the reviewer saw a single item, and approving it approved them all.
    """

    @pytest.fixture(autouse=True)
    def one_vendor_address(self, monkeypatch):
        summarize = nodes.summarize_thread

        def same_address(input_data, db):
            result = summarize(input_data, db)
            if result.invoice_details:
                result.invoice_details["vendor_email"] = "billing@acme.example.com"
            return result

        monkeypatch.setattr(nodes, "summarize_thread", same_address)

    async def test_each_draft_gets_its_own_approval(self, db, workflow_ids):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        drafts = [
            a for a in state.pending_approvals if a["approval_type"] == "gmail_draft"
        ]
        assert len(drafts) > 1, "need several drafts to the same address"
        assert len({a["approval_id"] for a in drafts}) == len(drafts)

        rows = db.query(Approval).filter(Approval.workflow_id == workflow_id).count()
        assert rows == len(state.pending_approvals)

    async def test_approving_one_draft_executes_only_that_draft(self, db, workflow_ids):
        workflow_id, state = await _run_to_approval(db, workflow_ids)

        decisions = {a["approval_id"]: "rejected" for a in state.pending_approvals}
        first_draft = next(
            a for a in state.pending_approvals if a["approval_type"] == "gmail_draft"
        )
        decisions[first_draft["approval_id"]] = "approved"

        state = resume_workflow_after_approval(
            workflow_id, state, db, decisions=decisions
        )

        assert len(state.approved_drafts) == 1
        assert state.approved_events == []

    async def test_resuming_reuses_the_same_rows(self, db, workflow_ids):
        workflow_id, state = await _run_to_approval(db, workflow_ids)
        ids_before = [a["approval_id"] for a in state.pending_approvals]

        state = resume_workflow_after_approval(workflow_id, state, db, approved=False)

        assert [a["approval_id"] for a in state.pending_approvals] == ids_before
        rows = db.query(Approval).filter(Approval.workflow_id == workflow_id).count()
        assert rows == len(ids_before)
