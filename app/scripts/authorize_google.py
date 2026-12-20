"""Authorize Gmail and Calendar access for real Google mode.

Opens Google's consent screen in a browser and saves the token to
GOOGLE_TOKEN_PATH. Run once, after setting GOOGLE_CLIENT_ID and
GOOGLE_CLIENT_SECRET in .env:

    python -m app.scripts.authorize_google
"""

import sys

from app.config import settings
from app.services.google_auth_service import SCOPES, initiate_oauth_flow


def main() -> int:
    if not (settings.google_client_id and settings.google_client_secret):
        print(
            "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env first "
            "(see Google OAuth Setup in the README).",
            file=sys.stderr,
        )
        return 1

    print("Requesting access to:")
    for scope in SCOPES:
        print(f"  {scope}")
    initiate_oauth_flow()

    print(f"Saved the token to {settings.google_token_path}")
    if not settings.google_api_enabled:
        print("Set GOOGLE_API_ENABLED=true in .env to use it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
