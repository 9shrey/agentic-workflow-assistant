"""Google OAuth2 service for Gmail and Calendar API access.

Authorize once with `python -m app.scripts.authorize_google`, which saves the
token to GOOGLE_TOKEN_PATH. The token is stored as JSON, the format google-auth
reads and writes, and not pickled: unpickling a file runs whatever code it
contains. Only used when GOOGLE_API_ENABLED=true.
"""

import os
from typing import Optional

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from app.config import settings

AUTHORIZE_COMMAND = "python -m app.scripts.authorize_google"


class GoogleAuthorizationRequired(RuntimeError):
    """Google access is enabled, but there is no usable OAuth token."""


def not_authorized(api: str) -> GoogleAuthorizationRequired:
    return GoogleAuthorizationRequired(
        f"{api} access is enabled (GOOGLE_API_ENABLED=true) but there is no "
        f"valid OAuth token at {settings.google_token_path}; run "
        f"`{AUTHORIZE_COMMAND}` first"
    )


# Minimal scopes for MVP
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",   # Read email threads
    "https://www.googleapis.com/auth/gmail.compose",     # Create drafts (NEVER send)
    "https://www.googleapis.com/auth/calendar.events",   # Create calendar events
]


def _build_client_config() -> dict:
    """Build the OAuth client config from environment variables."""
    return {
        "installed": {
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "redirect_uris": [settings.google_redirect_uri],
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    }


def save_credentials(creds: Credentials) -> None:
    """Write the token as JSON, readable by its owner only."""
    fd = os.open(settings.google_token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as token_file:
        token_file.write(creds.to_json())


def get_credentials() -> Optional[Credentials]:
    """The saved credentials, refreshed and re-saved if they have expired.

    Returns None when Google access is disabled or nothing has been saved.
    Raises GoogleAuthorizationRequired when the saved token cannot be used
    any more, for example because access was revoked, so the user knows to
    authorize again. A network failure while refreshing is raised as is and
    the token is kept: it says nothing about whether the token is still good.
    """
    if not settings.google_api_enabled:
        return None

    token_path = settings.google_token_path
    if not os.path.exists(token_path):
        return None

    try:
        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    except ValueError as exc:
        # Not JSON (an old pickled token, say), or a field such as the
        # refresh token is missing.
        raise GoogleAuthorizationRequired(
            f"The token at {token_path} could not be read ({exc}); "
            f"run `{AUTHORIZE_COMMAND}` again"
        ) from exc

    if creds.valid:
        return creds

    try:
        creds.refresh(Request())
    except RefreshError as exc:
        raise GoogleAuthorizationRequired(
            f"Google rejected the saved token ({exc}); run `{AUTHORIZE_COMMAND}` again"
        ) from exc
    save_credentials(creds)
    return creds


def initiate_oauth_flow(port: int = 0) -> Credentials:
    """Run the browser consent flow and save the token.

    The local redirect server listens on `port`; the default 0 picks any
    free port, so this works while the API server is running on 8000.
    """
    flow = InstalledAppFlow.from_client_config(_build_client_config(), SCOPES)
    creds = flow.run_local_server(port=port)
    save_credentials(creds)
    return creds


def get_gmail_service():
    """Get a Gmail API service instance, or None if not authorized."""
    creds = get_credentials()
    if not creds:
        return None
    from googleapiclient.discovery import build
    return build("gmail", "v1", credentials=creds)


def get_calendar_service():
    """Get a Calendar API service instance, or None if not authorized."""
    creds = get_credentials()
    if not creds:
        return None
    from googleapiclient.discovery import build
    return build("calendar", "v3", credentials=creds)
