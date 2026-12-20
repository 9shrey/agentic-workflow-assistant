"""Node implementations for the LangGraph workflow.

Each node is a pure function that takes AgentState and returns a partial update.
"""

from datetime import datetime, time, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.agent.planner import WorkflowPlan, create_plan
from app.agent.state import AgentState
from app.schemas.tool_schemas import (
    EmailSearchInput,
    PendingInvoice,
    ProposedCalendarEvent,
    ProposedEmailDraft,
    SummarizeThreadInput,
)
from app.tools.tool_registry import (
    create_calendar_event,
    draft_email,
    read_contact_memory,
    search_email,
    summarize_thread,
)
from app.services.audit_service import AuditService


def planner_node(state: AgentState, db: Session) -> dict:
    """Generate a structured plan from the user request."""
    audit = AuditService(db)
    audit.log_call(
        workflow_id=state.workflow_id,
        tool_name="planner",
        input_payload={"user_request": state.user_request},
    )

    plan: WorkflowPlan = create_plan(state.user_request)
    state.plan = plan
    state.status = "planning_complete"

    audit.log_call(
        workflow_id=state.workflow_id,
        tool_name="planner",
        input_payload={"plan": plan.model_dump()},
    )

    return {
        "plan": plan,
        "status": "planning_complete",
        "current_step_index": 0,
    }


def search_email_node(state: AgentState, db: Session) -> dict:
    """Search email threads for invoice/payment-related messages."""
    audit = AuditService(db)
    plan_step = state.plan.steps[state.current_step_index] if state.plan else None
    config = plan_step.config if plan_step else {}

    input_data = EmailSearchInput(
        query=config.get("query", "invoice payment billing overdue"),
        max_results=config.get("max_results", 20),
    )

    audit_id, start_time = audit.log_call_start(
        workflow_id=state.workflow_id,
        tool_name="search_email",
        input_payload=input_data.model_dump(),
    )

    try:
        result = search_email(input_data, db)
        audit.log_call_complete(
            audit_id=audit_id,
            output_payload=result.model_dump(),
            started_at=start_time,
        )
        # Filter to payment-related only for invoice workflow
        payment_threads = [
            t for t in result.threads if t.is_payment_related
        ]
        return {
            "search_results": payment_threads,
            "completed_tool_calls": state.completed_tool_calls + ["search_email"],
        }
    except Exception as e:
        audit.log_call_complete(
            audit_id=audit_id,
            error_message=str(e),
            started_at=start_time,
        )
        state.add_error("search_email", str(e))
        # Return the errors: LangGraph keeps only what a node returns, so an
        # error added to the input state alone would be lost.
        return {"search_results": [], "errors": list(state.errors)}


def summarize_threads_node(state: AgentState, db: Session) -> dict:
    """Summarize each found email thread."""
    audit = AuditService(db)
    summaries = []

    for thread in state.search_results:
        audit_id, start_time = audit.log_call_start(
            workflow_id=state.workflow_id,
            tool_name="summarize_thread",
            input_payload={"thread_id": thread.thread_id},
        )
        try:
            input_data = SummarizeThreadInput(
                thread_id=thread.thread_id,
                # An email whose body is only an attachment has no snippet.
                thread_content=thread.snippet or thread.subject,
                subject=thread.subject,
                sender=thread.sender,
            )
            result = summarize_thread(input_data, db)
            audit.log_call_complete(
                audit_id=audit_id,
                output_payload=result.model_dump(),
                started_at=start_time,
            )
            summaries.append(result)
        except Exception as e:
            audit.log_call_complete(
                audit_id=audit_id,
                error_message=str(e),
                started_at=start_time,
            )
            state.add_error(f"summarize_{thread.thread_id}", str(e))

    return {
        "summaries": summaries,
        "errors": list(state.errors),
        "completed_tool_calls": state.completed_tool_calls + ["summarize_threads"],
    }


def extract_invoice_node(state: AgentState, db: Session) -> dict:
    """Extract pending invoice details from summaries."""
    invoices = []
    for summary in state.summaries:
        details = summary.invoice_details
        if details and details.get("vendor"):
            invoices.append(
                PendingInvoice(
                    vendor=details.get("vendor", "Unknown"),
                    vendor_email=details.get("vendor_email", ""),
                    amount=details.get("amount"),
                    invoice_number=details.get("invoice_number"),
                    due_date=details.get("due_date"),
                    thread_id=summary.thread_id,
                    urgency="high" if details.get("days_overdue", 0) > 14 else "medium",
                    notes=summary.summary,
                )
            )
    return {
        "pending_invoices": invoices,
        "completed_tool_calls": state.completed_tool_calls + ["extract_invoices"],
    }


DEFAULT_TONE = "professional"
CONCISE_TONES = {"concise", "polite_concise"}


def _vendor_tone(memory: Optional[dict]) -> str:
    """The tone saved in a vendor's contact memory, or the default.

    metadata_json is nullable (POST /memory lets clients omit it), so an
    entry without metadata must fall back instead of crashing.
    """
    metadata = (memory or {}).get("metadata_json") or {}
    return metadata.get("tone") or DEFAULT_TONE


def _reminder_body(invoice: PendingInvoice, tone: str) -> str:
    """Reminder text for one invoice. Unrecognised tones get the formal text."""
    reference = (
        f"invoice {invoice.invoice_number}"
        if invoice.invoice_number
        else "the outstanding invoice"
    )
    amount = f" for {invoice.amount}" if invoice.amount else ""
    past_due = "This invoice is past due. " if invoice.urgency == "high" else ""

    if tone in CONCISE_TONES:
        return (
            f"Hi {invoice.vendor},\n\n"
            f"{past_due}Could you confirm the payment status of {reference}{amount}?\n\n"
            "Thanks,\n"
            "Billing Department"
        )
    return (
        f"Dear {invoice.vendor},\n\n"
        f"{past_due}We are writing to follow up on {reference}{amount}.\n\n"
        "Please confirm the status of this payment at your earliest convenience.\n\n"
        "Thank you,\n"
        "Billing Department"
    )


def draft_email_node(state: AgentState, db: Session) -> dict:
    """Propose a reminder email for each pending invoice.

    Nothing is written to Gmail here. Each reminder becomes a proposal for a
    human to approve or reject, and execute_approved_actions_node creates only
    the approved ones.
    """
    drafts = []

    for invoice in state.pending_invoices:
        # Contact memory can hold a per-vendor tone preference.
        memory_key = f"vendor:{invoice.vendor.lower().replace(' ', '_')}"
        tone = _vendor_tone(read_contact_memory(memory_key, db))

        drafts.append(
            ProposedEmailDraft(
                to=invoice.vendor_email,
                subject=f"Reminder: {invoice.invoice_number or 'Outstanding Invoice'}",
                body=_reminder_body(invoice, tone),
                thread_id=invoice.thread_id,
            )
        )

    return {
        "proposed_email_drafts": drafts,
        "completed_tool_calls": state.completed_tool_calls + ["draft_emails"],
    }


DEFAULT_FOLLOW_UP_TIME = time(10, 0)
FOLLOW_UP_LENGTH = timedelta(minutes=30)


def _parse_clock_time(value: Optional[str]) -> Optional[time]:
    """Parse a saved time such as "10:00 AM" or "14:30"; None if unreadable."""
    for fmt in ("%I:%M %p", "%H:%M"):
        try:
            return datetime.strptime((value or "").strip(), fmt).time()
        except ValueError:
            continue
    return None


def _next_follow_up_slot(
    now: datetime, at: time, skip_weekends: bool
) -> tuple[datetime, datetime]:
    """Start and end (UTC) of a follow-up on the day after `now` at `at`,
    moved to Monday when weekends are off-limits."""
    day = now.astimezone(timezone.utc).date() + timedelta(days=1)
    while skip_weekends and day.weekday() >= 5:  # Saturday or Sunday
        day += timedelta(days=1)
    start = datetime.combine(day, at, tzinfo=timezone.utc)
    return start, start + FOLLOW_UP_LENGTH


def _follow_up_slot(db: Session, now: datetime) -> tuple[datetime, datetime]:
    """Next follow-up slot, honouring the follow-up time and weekend
    preferences saved in contact memory."""
    time_pref = read_contact_memory("preference:followup_time", db) or {}
    weekend_pref = read_contact_memory("preference:weekend_policy", db) or {}
    at = _parse_clock_time(time_pref.get("value")) or DEFAULT_FOLLOW_UP_TIME
    skip_weekends = weekend_pref.get("value") == "do_not_follow_up"
    return _next_follow_up_slot(now, at, skip_weekends)


def propose_calendar_node(state: AgentState, db: Session) -> dict:
    """Propose a follow-up event for each high-urgency invoice.

    Like the drafts, these are only proposals: nothing is written to Google
    Calendar until a human approves them.
    """
    events = []
    start, end = _follow_up_slot(db, datetime.now(timezone.utc))

    for invoice in state.pending_invoices:
        if invoice.urgency == "high":
            # Schedule a 30-min follow-up for high-urgency invoices
            event = ProposedCalendarEvent(
                summary=f"Follow-up: {invoice.vendor} - {invoice.invoice_number or 'Invoice'}",
                description=(
                    f"Follow up on {invoice.invoice_number or 'outstanding invoice'} "
                    f"{'for ' + invoice.amount if invoice.amount else ''}. "
                    f"{invoice.notes[:200]}"
                ),
                start_time=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end_time=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                attendees=[invoice.vendor_email] if invoice.vendor_email else [],
            )
            events.append(event)

    return {
        "proposed_calendar_events": events,
        "completed_tool_calls": state.completed_tool_calls + ["propose_calendar"],
    }


def approval_checkpoint_node(state: AgentState, db: Session) -> dict:
    """Create approval records and pause for human approval."""
    approvals = []

    for draft in state.proposed_email_drafts:
        approvals.append({
            "workflow_id": state.workflow_id,
            "approval_type": "gmail_draft",
            "proposed_action": f"Create Gmail draft to {draft.to}",
            "proposed_payload": draft.model_dump(mode="json"),
        })

    for event in state.proposed_calendar_events:
        approvals.append({
            "workflow_id": state.workflow_id,
            "approval_type": "calendar_event",
            "proposed_action": f"Create calendar event: {event.summary}",
            "proposed_payload": event.model_dump(mode="json"),
        })

    return {
        "pending_approvals": approvals,
        "approval_status": "awaiting_approval",
        "status": "awaiting_approval",
    }


def _create_approved(
    state: AgentState, audit: AuditService, tool_name: str, tool, proposal, db: Session
):
    """Run one approved write through its tool, audit logged.

    Returns the created draft or event, or None if the tool failed. A failure
    is recorded as a workflow error so that one bad item does not stop the
    other approved actions.
    """
    audit_id, started_at = audit.log_call_start(
        workflow_id=state.workflow_id,
        tool_name=tool_name,
        input_payload=proposal.model_dump(),
    )
    try:
        result = tool(proposal, db)
    except Exception as exc:
        audit.log_call_complete(
            audit_id=audit_id, error_message=str(exc), started_at=started_at
        )
        state.add_error(tool_name, f"{proposal.proposal_id}: {exc}")
        return None
    audit.log_call_complete(
        audit_id=audit_id, output_payload=result.model_dump(), started_at=started_at
    )
    return result


def execute_approved_actions_node(state: AgentState, db: Session) -> dict:
    """Create exactly the drafts and events a human approved.

    This is the only step that writes to Gmail or Google Calendar. Approvals
    are matched **per item**, by the proposal_id carried in each approval's
    payload, not per approval_type: approving one draft and rejecting another
    creates only the approved one.

    The node is idempotent: the plan can route through it more than once (one
    step per action type), so once the actions have run it returns without
    re-executing or re-logging them.
    """
    if state.approval_status == "approved_actions_executed":
        return {}

    audit = AuditService(db)

    approved: set[tuple[str, str]] = set()
    for approval_data in state.pending_approvals:
        if approval_data.get("status") != "approved":
            continue
        payload = approval_data.get("proposed_payload") or {}
        if payload.get("proposal_id"):
            approved.add((approval_data.get("approval_type"), payload["proposal_id"]))

    created_drafts = []
    for proposal in state.proposed_email_drafts:
        if ("gmail_draft", proposal.proposal_id) in approved:
            draft = _create_approved(state, audit, "draft_email", draft_email, proposal, db)
            if draft is not None:
                created_drafts.append(draft)

    created_events = []
    for proposal in state.proposed_calendar_events:
        if ("calendar_event", proposal.proposal_id) in approved:
            event = _create_approved(
                state, audit, "create_calendar_event", create_calendar_event, proposal, db
            )
            if event is not None:
                created_events.append(event)

    return {
        "approved_drafts": created_drafts,
        "approved_events": created_events,
        "errors": list(state.errors),
        "completed_tool_calls": state.completed_tool_calls + ["execute_approved"],
        "approval_status": "approved_actions_executed",
    }


def final_summary_node(state: AgentState, db: Session) -> dict:
    """Generate a final summary of actions taken."""
    audit = AuditService(db)

    total_invoices = len(state.pending_invoices)
    total_drafts = len(state.proposed_email_drafts)
    total_events = len(state.proposed_calendar_events)
    total_errors = len(state.errors)
    total_approved = len(state.approved_drafts) + len(state.approved_events)

    summary_parts = [
        f"Workflow Complete: {state.workflow_id}",
        "",
        "Summary:",
        f"- {total_invoices} pending invoices found",
        f"- {total_drafts} reminder email drafts proposed",
        f"- {total_events} calendar follow-ups proposed",
        f"- {total_errors} errors encountered",
        "",
    ]

    if state.pending_approvals:
        pending_count = sum(
            1 for a in state.pending_approvals if a.get("status") == "pending"
        )
        summary_parts.append(f"Approvals: {pending_count} action(s) awaiting human approval")
    else:
        summary_parts.append("All proposed actions have been processed.")

    if total_approved > 0:
        summary_parts.append(f"{total_approved} approved actions were executed.")

    if state.pending_invoices:
        summary_parts.append("")
        summary_parts.append("Pending Invoices:")
        for inv in state.pending_invoices:
            summary_parts.append(
                f"  - {inv.vendor}: {inv.invoice_number or 'N/A'} "
                f"({inv.amount or 'Unknown amount'}) [{inv.urgency} urgency]"
            )

    final_response = "\n".join(summary_parts)

    audit.log_call(
        workflow_id=state.workflow_id,
        tool_name="final_summary",
        output_payload={"summary": final_response},
    )

    return {
        "final_response": final_response,
        "status": "completed",
    }
