"""A stand-in for Google's servers, for testing the real Gmail and Calendar adapters.

The services are built by googleapiclient from the discovery documents it
ships with (no network), so requests are formed exactly as in production;
only the HTTP layer is replaced. Every request is recorded, so a test can
check exactly what would have reached Google.
"""

import base64
import email
import json
import re
from typing import Callable
from urllib.parse import parse_qs, urlparse

import httplib2
from googleapiclient.discovery import build


class FakeGoogleHttp:
    """Answers API requests from registered routes and records every one."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self._routes: list[tuple[str, re.Pattern, Callable]] = []

    def route(self, method: str, path_pattern: str, handler: Callable) -> None:
        """Register handler(request) -> payload, or (status, payload)."""
        self._routes.append((method, re.compile(path_pattern), handler))

    def request(
        self, uri, method="GET", body=None, headers=None, redirections=1, connection_type=None
    ):
        parsed = urlparse(uri)
        request = {
            "method": method,
            "path": parsed.path,
            "query": {
                key: values[0] if len(values) == 1 else values
                for key, values in parse_qs(parsed.query).items()
            },
            "body": json.loads(body) if body else None,
        }
        self.requests.append(request)
        for route_method, pattern, handler in self._routes:
            if route_method == method and pattern.search(parsed.path):
                result = handler(request)
                status, payload = result if isinstance(result, tuple) else (200, result)
                return _response(status, payload)
        return _response(
            404, {"error": {"code": 404, "message": f"no fake route for {method} {parsed.path}"}}
        )

    def writes(self) -> list[dict]:
        """Every request that could change something in the user's account."""
        return [r for r in self.requests if r["method"] != "GET"]


def _response(status: int, payload: dict):
    headers = httplib2.Response({"status": status, "content-type": "application/json"})
    return headers, json.dumps(payload).encode("utf-8")


def gmail_service(http: FakeGoogleHttp):
    return build("gmail", "v1", http=http, static_discovery=True, cache_discovery=False)


def calendar_service(http: FakeGoogleHttp):
    return build("calendar", "v3", http=http, static_discovery=True, cache_discovery=False)


def add_mailbox(http: FakeGoogleHttp, threads: dict[str, dict]) -> None:
    """Serve Gmail threads and accept draft creation.

    `threads` maps a thread id to its first message's From, Subject and
    snippet, plus internalDate (epoch milliseconds) when given.
    """

    def list_threads(request):
        ids = list(threads)[: int(request["query"].get("maxResults", 100))]
        return {"threads": [{"id": thread_id} for thread_id in ids]}

    def get_thread(request):
        thread_id = request["path"].rsplit("/", 1)[1]
        thread = threads[thread_id]
        headers = [
            {"name": name, "value": thread[name]}
            for name in ("From", "Subject", "Date")
            if name in thread
        ]
        message = {"id": f"msg-{thread_id}", "snippet": thread["snippet"], "payload": {"headers": headers}}
        if "internalDate" in thread:
            message["internalDate"] = thread["internalDate"]
        return {"id": thread_id, "messages": [message]}

    created = iter(range(1, 1000))

    def create_draft(request):
        return {"id": f"r-draft-{next(created)}", "message": {"id": "m-1"}}

    http.route("GET", r"/gmail/v1/users/me/threads$", list_threads)
    http.route("GET", r"/gmail/v1/users/me/threads/[^/]+$", get_thread)
    http.route("POST", r"/gmail/v1/users/me/drafts$", create_draft)


def add_calendar(http: FakeGoogleHttp) -> None:
    """Accept event creation on the primary calendar."""
    created = iter(range(1, 1000))
    http.route(
        "POST",
        r"/calendar/v3/calendars/primary/events$",
        lambda request: {"id": f"g-event-{next(created)}", "status": "confirmed"},
    )


def decode_draft(request: dict) -> email.message.Message:
    """The MIME message inside a drafts.create request."""
    raw = request["body"]["message"]["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw))
