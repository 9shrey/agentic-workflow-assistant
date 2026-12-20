"""draft_email_node must write each reminder in the vendor's remembered tone."""

import pytest
from sqlalchemy.orm import Session

from app.agent.nodes import _reminder_body, draft_email_node
from app.agent.state import AgentState
from app.database import init_db, sync_engine
from app.models.audit_log import AuditLog
from app.models.contact_memory import ContactMemory
from app.schemas.tool_schemas import PendingInvoice

WORKFLOW_ID = "wf-tone-test"


@pytest.fixture(autouse=True)
def setup_db():
    init_db()
    yield


@pytest.fixture
def db() -> Session:
    with Session(sync_engine) as session:
        yield session
        session.query(AuditLog).filter(AuditLog.workflow_id == WORKFLOW_ID).delete(
            synchronize_session=False
        )
        session.query(ContactMemory).filter(ContactMemory.key.like("vendor:test_%")).delete(
            synchronize_session=False
        )
        session.commit()


def _invoice(vendor: str = "Test Vendor", **overrides) -> PendingInvoice:
    fields = {
        "vendor": vendor,
        "vendor_email": "ap@example.com",
        "amount": "$1,200",
        "invoice_number": "INV-1",
        "thread_id": "thread-1",
        "urgency": "medium",
    }
    fields.update(overrides)
    return PendingInvoice(**fields)


def _remember(db: Session, key: str, metadata) -> None:
    db.add(ContactMemory(key=key, value="test entry", category="vendor", metadata_json=metadata))
    db.commit()


def _draft_for(db: Session, invoice: PendingInvoice):
    state = AgentState(workflow_id=WORKFLOW_ID, pending_invoices=[invoice])
    [draft] = draft_email_node(state, db)["proposed_email_drafts"]
    return draft


class TestToneFromContactMemory:
    def test_vendor_with_a_concise_tone_gets_the_concise_reminder(self, db: Session):
        _remember(db, "vendor:test_concise", {"tone": "polite_concise"})
        draft = _draft_for(db, _invoice("Test Concise"))
        assert draft.body_preview.startswith("Hi Test Concise,")

    def test_vendor_without_memory_gets_the_formal_reminder(self, db: Session):
        draft = _draft_for(db, _invoice("Test Unknown"))
        assert draft.body_preview.startswith("Dear Test Unknown,")

    def test_unrecognised_tone_falls_back_to_the_formal_reminder(self, db: Session):
        _remember(db, "vendor:test_odd_tone", {"tone": "pirate"})
        draft = _draft_for(db, _invoice("Test Odd Tone"))
        assert draft.body_preview.startswith("Dear Test Odd Tone,")

    def test_memory_saved_without_metadata_does_not_crash(self, db: Session):
        # metadata_json is nullable and POST /memory lets clients omit it.
        _remember(db, "vendor:test_no_metadata", None)
        draft = _draft_for(db, _invoice("Test No Metadata"))
        assert draft.body_preview.startswith("Dear Test No Metadata,")


class TestReminderBody:
    @pytest.mark.parametrize("tone", ["professional", "polite_concise"])
    def test_body_does_not_repeat_the_subject_line(self, tone: str):
        assert "Subject:" not in _reminder_body(_invoice(), tone)

    @pytest.mark.parametrize("tone", ["professional", "polite_concise"])
    def test_body_names_the_invoice_and_amount(self, tone: str):
        body = _reminder_body(_invoice(), tone)
        assert "invoice INV-1 for $1,200" in body

    @pytest.mark.parametrize("tone", ["professional", "polite_concise"])
    def test_overdue_invoice_is_called_past_due(self, tone: str):
        assert "past due" in _reminder_body(_invoice(urgency="high"), tone)
        assert "past due" not in _reminder_body(_invoice(urgency="medium"), tone)

    def test_missing_number_and_amount_read_naturally(self):
        body = _reminder_body(_invoice(invoice_number=None, amount=None), "professional")
        assert "follow up on the outstanding invoice." in body
