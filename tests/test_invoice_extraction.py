"""Reading invoice details out of real email threads."""

import pytest

from app.agent import nodes
from app.agent.nodes import extract_invoice_node, summarize_threads_node
from app.agent.state import AgentState
from app.config import settings
from app.schemas.tool_schemas import EmailThreadSummary, SummarizeThreadInput
from app.tools import tool_registry
from app.tools.invoice_extraction import extract_invoice_details, summarize_invoice_thread
from app.tools.mock_tools import DEMO_THREADS


def _demo_thread(thread_id: str) -> dict:
    return next(t for t in DEMO_THREADS if t["thread_id"] == thread_id)


class TestDemoThreads:
    """The rules recover what the hand-written demo summaries say, wherever
    the email text itself states it."""

    @pytest.mark.parametrize(
        "thread_id, number, amount, days_overdue, due_date",
        [
            ("thread-inv-001", "INV-2026-0042", "$5,000", 14, None),
            ("thread-inv-002", "GL-2026-018", "$12,500", 7, None),
            ("thread-inv-003", "INIT-889", "$3,200", 21, None),
            ("thread-inv-004", "CN-2026-099", "$8,750", 0, None),
            ("thread-inv-005", "V-2026-127", "$2,100", 0, "2026-05-20"),
        ],
    )
    def test_invoice_threads(self, thread_id, number, amount, days_overdue, due_date):
        thread = _demo_thread(thread_id)
        details = extract_invoice_details(
            thread["subject"], thread["sender"], thread["snippet"]
        )

        assert details["invoice_number"] == number
        assert details["amount"] == amount
        assert details["days_overdue"] == days_overdue
        assert details["due_date"] == due_date
        assert details["vendor_email"] == thread["sender"]

    def test_newsletter_is_not_an_invoice(self):
        thread = _demo_thread("thread-mkt-001")
        assert extract_invoice_details(
            thread["subject"], thread["sender"], thread["snippet"]
        ) == {}


class TestVendor:
    @pytest.mark.parametrize(
        "sender, vendor",
        [
            ("Acme Billing <billing@acme.com>", "Acme Billing"),
            ('"Initech Ltd" <ar@initech.com>', "Initech Ltd"),
            # Department names say who wrote, not which company: use the domain.
            ("Billing <billing@globex.co.uk>", "Globex"),
            ('"Accounts Payable" <ap@stark-industries.com>', "Stark Industries"),
            ("invoices@mail.initech.com", "Initech"),
        ],
    )
    def test_vendor_name(self, sender, vendor):
        details = extract_invoice_details("Invoice 1001", sender, "Total $40")
        assert details["vendor"] == vendor

    def test_vendor_email_is_the_bare_address(self):
        details = extract_invoice_details(
            "Invoice 1001", "Acme Billing <billing@acme.com>", "Total $40"
        )
        assert details["vendor_email"] == "billing@acme.com"

    def test_sender_without_an_address_is_not_an_invoice(self):
        assert extract_invoice_details("Invoice 1001", "Acme Billing", "Total $40") == {}


class TestInvoiceNumber:
    @pytest.mark.parametrize(
        "text, number",
        [
            ("Invoice No. 4471 is attached", "4471"),
            ("Invoice number: A-19", "A-19"),
            ("please pay invoice #2026/118 today", "2026/118"),
            ("Payment reminder: INV-2291", "INV-2291"),
        ],
    )
    def test_reference_formats(self, text, number):
        details = extract_invoice_details(text, "billing@acme.com", "")
        assert details["invoice_number"] == number

    def test_words_after_invoice_are_not_a_reference(self):
        details = extract_invoice_details(
            "The invoice for March", "billing@acme.com", "Total due $300"
        )
        assert details["invoice_number"] is None


class TestAmount:
    def test_largest_amount_is_the_invoice_total(self):
        details = extract_invoice_details(
            "Invoice 88",
            "billing@acme.com",
            "A late fee of $25 was added. Balance due: $1,250.00",
        )
        assert details["amount"] == "$1,250.00"

    @pytest.mark.parametrize("amount", ["USD 980.50", "€980", "£300", "₹45,000"])
    def test_currencies(self, amount):
        details = extract_invoice_details("Invoice 88", "billing@acme.com", f"Total {amount}")
        assert details["amount"] == amount

    def test_html_entities_in_gmail_snippets_are_decoded(self):
        details = extract_invoice_details(
            "Invoice 88", "billing@acme.com", "Here&#39;s your bill: &pound;300"
        )
        assert details["amount"] == "£300"

    def test_amount_without_a_reference_is_enough(self):
        details = extract_invoice_details(
            "Payment overdue", "billing@acme.com", "You owe $75"
        )
        assert details["amount"] == "$75"
        assert details["invoice_number"] is None


class TestDates:
    @pytest.mark.parametrize(
        "text, due_date",
        [
            ("Due date: May 20, 2026.", "2026-05-20"),
            ("payment is due on 2026-07-01", "2026-07-01"),
            ("Due by 5 June 2026", "2026-06-05"),
            ("due: Jan 15, 2027", "2027-01-15"),
            ("Payment is due within 30 days (net30).", None),
        ],
    )
    def test_due_date(self, text, due_date):
        details = extract_invoice_details("Invoice 12", "billing@acme.com", text)
        assert details["due_date"] == due_date

    @pytest.mark.parametrize(
        "text, days",
        [
            ("now 14 days past due", 14),
            ("this is 1 day overdue", 1),
            ("30 days late", 30),
            ("payable within 30 days", 0),
        ],
    )
    def test_days_overdue(self, text, days):
        details = extract_invoice_details("Invoice 12", "billing@acme.com", text)
        assert details["days_overdue"] == days


class TestSummary:
    def _summarize(self, text: str):
        return summarize_invoice_thread(
            SummarizeThreadInput(
                thread_id="t-1",
                thread_content=text,
                subject="Invoice #77",
                sender="Initech <ar@initech.com>",
            )
        )

    def test_overdue_invoice(self):
        result = self._summarize("Invoice #77 for $3,200 is now 21 days overdue.")
        assert result.summary == "Initech invoice 77 for $3,200 is 21 days overdue."
        assert result.key_points == ["Amount: $3,200", "21 days overdue"]
        assert result.suggested_action == "Draft a reminder and schedule a follow-up"

    def test_invoice_with_a_due_date(self):
        result = self._summarize("Total $90. Due date: May 20, 2026.")
        assert result.summary == "Initech invoice 77 for $90 is due 2026-05-20."

    def test_not_an_invoice(self):
        result = summarize_invoice_thread(
            SummarizeThreadInput(
                thread_id="t-2",
                thread_content="See you at the offsite!",
                subject="Team lunch",
                sender="Dana <dana@acme.com>",
            )
        )
        assert result.invoice_details == {}
        assert result.suggested_action == "Manual review required"

    def test_details_become_a_pending_invoice(self):
        result = self._summarize("Invoice #77 for $3,200 is now 21 days overdue.")
        state = AgentState(summaries=[result])

        [invoice] = extract_invoice_node(state, None)["pending_invoices"]

        assert (invoice.vendor, invoice.vendor_email, invoice.urgency) == (
            "Initech",
            "ar@initech.com",
            "high",
        )


class TestRealModeSummarizer:
    """With GOOGLE_API_ENABLED, threads are summarized by the rules; the mock
    summarizer only knows the demo thread ids."""

    @pytest.fixture(autouse=True)
    def no_audit_log(self, monkeypatch):
        """The summarize node audit logs each call; these tests have no database."""

        class NoAudit:
            def __init__(self, db):
                pass

            def log_call_start(self, **kwargs):
                return "audit-id", None

            def log_call_complete(self, **kwargs):
                pass

        monkeypatch.setattr(nodes, "AuditService", NoAudit)

    THREAD = EmailThreadSummary(
        thread_id="18c2f0a9d3",
        subject="Invoice #INV-7 overdue",
        sender="Acme Billing <billing@acme.com>",
        snippet="Invoice #INV-7 for $640 is 16 days overdue.",
        is_payment_related=True,
    )

    def test_real_mode_reads_the_thread(self, monkeypatch):
        monkeypatch.setattr(settings, "google_api_enabled", True)
        state = AgentState(workflow_id="wf-extract-test", search_results=[self.THREAD])

        [summary] = summarize_threads_node(state, None)["summaries"]

        assert summary.invoice_details["invoice_number"] == "INV-7"
        assert summary.invoice_details["vendor"] == "Acme Billing"

    def test_mock_mode_keeps_the_demo_summaries(self, monkeypatch):
        monkeypatch.setattr(settings, "google_api_enabled", False)
        result = tool_registry.summarize_thread(
            SummarizeThreadInput(thread_id="18c2f0a9d3", thread_content="Invoice #INV-7"),
            None,
        )
        assert result.invoice_details == {}

    def test_thread_with_no_snippet_is_read_from_its_subject(self, monkeypatch):
        monkeypatch.setattr(settings, "google_api_enabled", True)
        thread = self.THREAD.model_copy(update={"snippet": ""})
        state = AgentState(workflow_id="wf-extract-test", search_results=[thread])

        [summary] = summarize_threads_node(state, None)["summaries"]

        assert summary.invoice_details["invoice_number"] == "INV-7"

