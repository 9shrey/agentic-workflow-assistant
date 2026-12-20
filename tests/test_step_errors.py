"""A failed search or summary must show up in the workflow's errors.

The search and summarize steps recorded failures on their input state but
did not return them. LangGraph keeps only what a node returns, so the error
reached the audit log but not the run: the summary said "0 errors
encountered" and an inbox that could not be read looked like an empty one.
"""

import pytest
from sqlalchemy.orm import Session

from app.agent import nodes
from app.agent.graph import create_initial_state, run_workflow
from app.database import init_db, sync_engine
from app.models.approval import Approval
from app.models.audit_log import AuditLog
from app.models.workflow_run import WorkflowRun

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


async def _run(db: Session, workflow_ids: list[str]):
    workflow_id, state = await create_initial_state(FULL_REQUEST, db)
    workflow_ids.append(workflow_id)
    return await run_workflow(workflow_id, state, db, stop_at_approval=True)


class TestFailedSearch:
    @pytest.fixture(autouse=True)
    def search_fails(self, monkeypatch):
        def search_email(input_data, db):
            raise RuntimeError("mailbox unavailable")

        monkeypatch.setattr(nodes, "search_email", search_email)

    async def test_error_is_kept_in_the_workflow(self, db, workflow_ids):
        state = await _run(db, workflow_ids)

        [error] = state.errors
        assert (error["step"], error["error"]) == ("search_email", "mailbox unavailable")

    async def test_summary_counts_the_error(self, db, workflow_ids):
        state = await _run(db, workflow_ids)

        assert "- 1 errors encountered" in state.final_response

    async def test_error_is_saved_with_the_run(self, db, workflow_ids):
        state = await _run(db, workflow_ids)

        run = db.query(WorkflowRun).filter(WorkflowRun.id == state.workflow_id).one()
        assert [e["step"] for e in run.agent_state["errors"]] == ["search_email"]


class TestFailedSummary:
    @pytest.fixture(autouse=True)
    def one_summary_fails(self, monkeypatch):
        summarize = nodes.summarize_thread

        def summarize_thread(input_data, db):
            if input_data.thread_id == "thread-inv-002":
                raise RuntimeError("could not read thread")
            return summarize(input_data, db)

        monkeypatch.setattr(nodes, "summarize_thread", summarize_thread)

    async def test_error_is_kept_and_other_threads_go_on(self, db, workflow_ids):
        state = await _run(db, workflow_ids)

        assert [e["step"] for e in state.errors] == ["summarize_thread-inv-002"]
        assert "GL-2026-018" not in {i.invoice_number for i in state.pending_invoices}
        assert len(state.pending_invoices) == 4
