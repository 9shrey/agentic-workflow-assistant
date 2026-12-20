"""Real Gmail API integration for email search and draft creation.

Only used when GOOGLE_API_ENABLED=true. NEVER sends emails - only creates
drafts. Errors are raised, never hidden: falling back to the demo data here
would show made-up invoices as if they came from the user's mailbox.
"""

import base64
import html
from datetime import datetime, timezone
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from typing import Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.schemas.tool_schemas import (
    DraftEmailInput,
    DraftEmailOutput,
    EmailSearchInput,
    EmailSearchOutput,
    EmailThreadSummary,
)
from app.services.google_auth_service import GoogleAuthorizationRequired, get_gmail_service

# Reads are retried on rate limits and server errors. Writes are not: a
# create that timed out may still have gone through, and retrying it could
# leave a duplicate draft.
READ_RETRIES = 3


def _gmail():
    service = get_gmail_service()
    if service is None:
        raise GoogleAuthorizationRequired(
            "Gmail access is enabled (GOOGLE_API_ENABLED=true) but there is no "
            f"valid OAuth token at {settings.google_token_path}"
        )
    return service


def _message_date(message: dict, date_header: str) -> Optional[datetime]:
    """When the message was received. Gmail's internalDate is epoch
    milliseconds; the Date header is RFC 2822, which Pydantic cannot parse."""
    if message.get("internalDate"):
        return datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=timezone.utc)
    try:
        return parsedate_to_datetime(date_header) if date_header else None
    except (TypeError, ValueError):
        return None


def real_search_email(input_data: EmailSearchInput, db: Session) -> EmailSearchOutput:
    """Search Gmail threads received in the last `days_back` days.

    Returns structured thread summaries built from each thread's first
    message: its From, Subject and Date headers and its snippet.
    """
    service = _gmail()
    query = f"{input_data.query} newer_than:{input_data.days_back}d"

    results = (
        service.users()
        .threads()
        .list(userId="me", q=query, maxResults=input_data.max_results)
        .execute(num_retries=READ_RETRIES)
    )

    output_threads = []
    for t in results.get("threads", []):
        thread_data = (
            service.users()
            .threads()
            .get(
                userId="me",
                id=t["id"],
                format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            )
            .execute(num_retries=READ_RETRIES)
        )
        messages = thread_data.get("messages", [])
        first_msg = messages[0] if messages else {}

        headers = {
            h["name"]: h["value"]
            for h in first_msg.get("payload", {}).get("headers", [])
        }

        # Gmail returns snippets HTML-escaped ("Here&#39;s your invoice").
        snippet = html.unescape(first_msg.get("snippet", ""))
        subject = headers.get("Subject", "(no subject)")

        output_threads.append(
            EmailThreadSummary(
                thread_id=t["id"],
                subject=subject,
                sender=headers.get("From", "unknown"),
                snippet=snippet,
                is_payment_related=_is_payment_related(subject, snippet),
                date=_message_date(first_msg, headers.get("Date", "")),
            )
        )

    return EmailSearchOutput(threads=output_threads, total_found=len(output_threads))


def real_draft_email(input_data: DraftEmailInput, db: Session) -> DraftEmailOutput:
    """Create a Gmail draft (NEVER sends).

    Uses Gmail API drafts.create, which saves a draft without sending it.
    """
    service = _gmail()

    message = MIMEText(input_data.body)
    message["to"] = input_data.to
    message["subject"] = input_data.subject
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("utf-8")

    draft_body = {"message": {"raw": raw}}
    if input_data.thread_id:
        draft_body["message"]["threadId"] = input_data.thread_id

    draft = service.users().drafts().create(userId="me", body=draft_body).execute()

    return DraftEmailOutput(
        draft_id=draft["id"],
        to=input_data.to,
        subject=input_data.subject,
        body_preview=input_data.body[:100] + ("..." if len(input_data.body) > 100 else ""),
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def _is_payment_related(subject: str, snippet: str) -> bool:
    """Heuristic to detect payment/invoice-related emails."""
    combined = f"{subject} {snippet}".lower()
    keywords = ["invoice", "payment", "overdue", "past due", "billing", "due"]
    return any(kw in combined for kw in keywords)
