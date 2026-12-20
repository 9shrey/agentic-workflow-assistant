"""The real Gmail and Calendar adapters, run against a fake Google backend."""

from datetime import datetime, timezone

import pytest
from googleapiclient.errors import HttpError

from app.schemas.tool_schemas import CalendarEventInput, DraftEmailInput, EmailSearchInput
from app.services.google_auth_service import GoogleAuthorizationRequired
from app.tools import calendar_tool, gmail_tool
from tests.fake_google import (
    FakeGoogleHttp,
    add_calendar,
    add_mailbox,
    calendar_service,
    decode_draft,
    gmail_service,
)

THREADS = {
    "t-acme": {
        "From": "Acme Billing <billing@acme.com>",
        "Subject": "Invoice #INV-7 overdue",
        "Date": "Mon, 07 Dec 2026 09:00:00 +0000",  # sender clock
        "snippet": "Here&#39;s a reminder: invoice #INV-7 for $640 is 16 days overdue.",
        "internalDate": "1796635800000",  # 2026-12-07 09:30 UTC
    },
    "t-news": {
        "From": "News <news@example.org>",
        "Subject": "Weekly digest",
        "Date": "Tue, 08 Dec 2026 10:00:00 +0000",
        "snippet": "Five reads for your week",
    },
}


@pytest.fixture
def http() -> FakeGoogleHttp:
    return FakeGoogleHttp()


@pytest.fixture
def gmail(http, monkeypatch) -> FakeGoogleHttp:
    add_mailbox(http, THREADS)
    monkeypatch.setattr(gmail_tool, "get_gmail_service", lambda: gmail_service(http))
    return http


@pytest.fixture
def calendar(http, monkeypatch) -> FakeGoogleHttp:
    add_calendar(http)
    monkeypatch.setattr(calendar_tool, "get_calendar_service", lambda: calendar_service(http))
    return http


def _search(**overrides):
    return gmail_tool.real_search_email(
        EmailSearchInput(query="invoice OR payment", **overrides), None
    )


class TestSearch:
    def test_threads_are_read_from_their_first_message(self, gmail):
        acme = _search().threads[0]

        assert acme.thread_id == "t-acme"
        assert acme.subject == "Invoice #INV-7 overdue"
        assert acme.sender == "Acme Billing <billing@acme.com>"
        assert acme.is_payment_related

    def test_snippet_html_entities_are_decoded(self, gmail):
        acme = _search().threads[0]
        assert acme.snippet.startswith("Here's a reminder")

    def test_date_comes_from_internal_date(self, gmail):
        acme = _search().threads[0]
        assert acme.date == datetime(2026, 12, 7, 9, 30, tzinfo=timezone.utc)

    def test_rfc_2822_date_header_is_parsed(self, gmail):
        # Without internalDate the Date header is used. Pydantic rejects RFC
        # 2822 dates, which used to fail every real search.
        news = _search().threads[1]
        assert news.date == datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)

    def test_search_is_limited_to_recent_mail(self, gmail):
        _search(days_back=7, max_results=5)

        [list_request] = [r for r in gmail.requests if r["path"].endswith("/threads")]
        assert list_request["query"]["q"] == "invoice OR payment newer_than:7d"
        assert list_request["query"]["maxResults"] == "5"

    def test_only_the_needed_headers_are_fetched(self, gmail):
        _search()

        get_request = next(r for r in gmail.requests if "/threads/" in r["path"])
        assert get_request["query"]["format"] == "metadata"
        assert get_request["query"]["metadataHeaders"] == ["From", "Subject", "Date"]

    def test_search_only_reads(self, gmail):
        _search()
        assert gmail.writes() == []

    def test_api_error_is_raised_not_replaced_by_demo_data(self, http, monkeypatch):
        http.route(
            "GET",
            r"/threads$",
            lambda request: (403, {"error": {"code": 403, "message": "Insufficient Permission"}}),
        )
        monkeypatch.setattr(gmail_tool, "get_gmail_service", lambda: gmail_service(http))

        with pytest.raises(HttpError):
            _search()

    def test_server_errors_on_reads_are_retried(self, http, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda seconds: None)
        attempts = []

        def flaky(request):
            attempts.append(request)
            if len(attempts) == 1:
                return 503, {"error": {"code": 503, "message": "Backend Error"}}
            return {"threads": []}

        http.route("GET", r"/threads$", flaky)
        monkeypatch.setattr(gmail_tool, "get_gmail_service", lambda: gmail_service(http))

        assert _search().threads == []
        assert len(attempts) == 2

    def test_missing_token_is_an_error_not_demo_data(self, monkeypatch):
        monkeypatch.setattr(gmail_tool, "get_gmail_service", lambda: None)

        with pytest.raises(GoogleAuthorizationRequired):
            _search()


DRAFT = DraftEmailInput(
    to="billing@acme.com",
    subject="Reminder: INV-7",
    body="Dear Acme Billing,\n\n" + "We are following up on invoice INV-7. " * 5,
    thread_id="t-acme",
)


class TestDraft:
    def test_a_draft_is_created_and_nothing_is_sent(self, gmail):
        result = gmail_tool.real_draft_email(DRAFT, None)

        [write] = gmail.writes()
        assert write["path"] == "/gmail/v1/users/me/drafts"
        assert not any("/send" in r["path"] for r in gmail.requests)
        assert result.draft_id == "r-draft-1"

    def test_the_draft_holds_the_whole_email(self, gmail):
        gmail_tool.real_draft_email(DRAFT, None)

        [write] = gmail.writes()
        message = decode_draft(write)
        assert message["To"] == DRAFT.to
        assert message["Subject"] == DRAFT.subject
        assert message.get_payload(decode=True).decode() == DRAFT.body
        assert write["body"]["message"]["threadId"] == "t-acme"

    def test_preview_is_cut_at_100_characters(self, gmail):
        result = gmail_tool.real_draft_email(DRAFT, None)
        assert result.body_preview == DRAFT.body[:100] + "..."

    def test_api_error_is_raised_not_replaced_by_a_fake_draft(self, http, monkeypatch):
        http.route("POST", r"/drafts$", lambda request: (400, {"error": {"code": 400}}))
        monkeypatch.setattr(gmail_tool, "get_gmail_service", lambda: gmail_service(http))

        with pytest.raises(HttpError):
            gmail_tool.real_draft_email(DRAFT, None)

    def test_draft_creation_is_not_retried(self, http, monkeypatch):
        # A create that failed may still have gone through; retrying could
        # leave a duplicate draft.
        monkeypatch.setattr("time.sleep", lambda seconds: None)
        http.route("POST", r"/drafts$", lambda request: (503, {"error": {"code": 503}}))
        monkeypatch.setattr(gmail_tool, "get_gmail_service", lambda: gmail_service(http))

        with pytest.raises(HttpError):
            gmail_tool.real_draft_email(DRAFT, None)
        assert len(http.writes()) == 1


EVENT = CalendarEventInput(
    summary="Follow-up: Acme - INV-7",
    description="Follow up on INV-7 for $640.",
    start_time="2026-12-21T10:00:00Z",
    end_time="2026-12-21T10:30:00Z",
    attendees=["billing@acme.com"],
)


class TestCalendarEvent:
    def test_event_is_created_on_the_primary_calendar(self, calendar):
        result = calendar_tool.real_create_calendar_event(EVENT, None)

        [write] = calendar.writes()
        assert write["path"] == "/calendar/v3/calendars/primary/events"
        assert write["body"]["summary"] == EVENT.summary
        assert write["body"]["start"] == {"dateTime": EVENT.start_time, "timeZone": "UTC"}
        assert write["body"]["attendees"] == [{"email": "billing@acme.com"}]
        assert result.event_id == "g-event-1"

    def test_attendees_are_not_emailed_an_invitation(self, calendar):
        calendar_tool.real_create_calendar_event(EVENT, None)

        [write] = calendar.writes()
        assert write["query"]["sendUpdates"] == "none"

    def test_api_error_is_raised_not_replaced_by_a_fake_event(self, http, monkeypatch):
        http.route("POST", r"/events$", lambda request: (403, {"error": {"code": 403}}))
        monkeypatch.setattr(calendar_tool, "get_calendar_service", lambda: calendar_service(http))

        with pytest.raises(HttpError):
            calendar_tool.real_create_calendar_event(EVENT, None)

    def test_missing_token_is_an_error(self, monkeypatch):
        monkeypatch.setattr(calendar_tool, "get_calendar_service", lambda: None)

        with pytest.raises(GoogleAuthorizationRequired):
            calendar_tool.real_create_calendar_event(EVENT, None)
