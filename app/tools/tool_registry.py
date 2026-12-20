"""Tool registry that dispatches to mock or real tools based on GOOGLE_API_ENABLED.

The flag is read on every call rather than once at import, so the mode
follows the settings the process is actually running with.
"""

from app.config import settings
from app.schemas.tool_schemas import (
    CalendarEventInput,
    CalendarEventOutput,
    DraftEmailInput,
    DraftEmailOutput,
    EmailSearchInput,
    EmailSearchOutput,
    SummarizeThreadInput,
    SummarizeThreadOutput,
)
from app.tools.calendar_tool import real_create_calendar_event
from app.tools.gmail_tool import real_draft_email, real_search_email
from app.tools.invoice_extraction import summarize_invoice_thread
from app.tools.mock_tools import (
    mock_create_calendar_event,
    mock_draft_email,
    mock_read_contact_memory,
    mock_search_email,
    mock_summarize_thread,
    mock_write_contact_memory,
)
from sqlalchemy.orm import Session
from typing import Optional


def _use_mock() -> bool:
    return not settings.google_api_enabled


def search_email(input_data: EmailSearchInput, db: Session) -> EmailSearchOutput:
    if _use_mock():
        return mock_search_email(input_data, db)
    return real_search_email(input_data, db)


def summarize_thread(input_data: SummarizeThreadInput, db: Session) -> SummarizeThreadOutput:
    if _use_mock():
        return mock_summarize_thread(input_data, db)
    return summarize_invoice_thread(input_data)


def draft_email(input_data: DraftEmailInput, db: Session) -> DraftEmailOutput:
    if _use_mock():
        return mock_draft_email(input_data, db)
    return real_draft_email(input_data, db)


def create_calendar_event(input_data: CalendarEventInput, db: Session) -> CalendarEventOutput:
    if _use_mock():
        return mock_create_calendar_event(input_data, db)
    return real_create_calendar_event(input_data, db)


def read_contact_memory(key: str, db: Session) -> Optional[dict]:
    return mock_read_contact_memory(key, db)


def write_contact_memory(
    key: str, value: str, category: str, metadata_json: Optional[dict], db: Session
) -> dict:
    return mock_write_contact_memory(key, value, category, metadata_json, db)
