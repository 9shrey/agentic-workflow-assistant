"""Saving, loading and refreshing the Google OAuth token."""

import json
import os
import pickle
import stat
from datetime import datetime, timedelta, timezone

import pytest
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials

from app.config import settings
from app.scripts import authorize_google
from app.services import google_auth_service as auth
from app.services.google_auth_service import GoogleAuthorizationRequired


def _utcnow() -> datetime:
    # google-auth compares expiry against naive UTC times.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _credentials(token: str = "access-1", expires_in: timedelta = timedelta(hours=1)):
    return Credentials(
        token=token,
        refresh_token="refresh-1",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="client-id",
        client_secret="client-secret",
        scopes=auth.SCOPES,
        expiry=_utcnow() + expires_in,
    )


@pytest.fixture
def token_path(tmp_path, monkeypatch) -> str:
    path = str(tmp_path / "google_token.json")
    monkeypatch.setattr(settings, "google_token_path", path)
    monkeypatch.setattr(settings, "google_api_enabled", True)
    return path


class TestSavedToken:
    def test_token_is_saved_as_json(self, token_path):
        auth.save_credentials(_credentials())

        with open(token_path) as token_file:
            saved = json.load(token_file)
        assert saved["refresh_token"] == "refresh-1"

    def test_token_file_is_private_to_its_owner(self, token_path):
        auth.save_credentials(_credentials())

        assert stat.S_IMODE(os.stat(token_path).st_mode) == 0o600

    def test_valid_token_is_loaded_without_refreshing(self, token_path, monkeypatch):
        auth.save_credentials(_credentials())
        monkeypatch.setattr(Credentials, "refresh", _fail_if_called)

        creds = auth.get_credentials()

        assert creds.token == "access-1"

    def test_no_saved_token_means_not_authorized(self, token_path):
        assert auth.get_credentials() is None

    def test_disabled_mode_ignores_the_token(self, token_path, monkeypatch):
        auth.save_credentials(_credentials())
        monkeypatch.setattr(settings, "google_api_enabled", False)

        assert auth.get_credentials() is None

    def test_old_pickled_token_is_not_unpickled(self, token_path):
        with open(token_path, "wb") as token_file:
            pickle.dump({"token": "from-an-old-version"}, token_file)

        with pytest.raises(GoogleAuthorizationRequired, match="authorize_google"):
            auth.get_credentials()


class TestExpiredToken:
    @pytest.fixture
    def expired(self, token_path) -> str:
        auth.save_credentials(_credentials(expires_in=-timedelta(minutes=5)))
        return token_path

    def test_refreshed_token_is_saved(self, expired, monkeypatch):
        def refresh(creds, request):
            creds.token = "access-2"
            creds.expiry = _utcnow() + timedelta(hours=1)

        monkeypatch.setattr(Credentials, "refresh", refresh)

        assert auth.get_credentials().token == "access-2"
        with open(expired) as token_file:
            assert json.load(token_file)["token"] == "access-2"

    def test_revoked_token_asks_to_authorize_again(self, expired, monkeypatch):
        def refresh(creds, request):
            raise RefreshError("invalid_grant: Token has been expired or revoked.")

        monkeypatch.setattr(Credentials, "refresh", refresh)

        with pytest.raises(GoogleAuthorizationRequired, match="authorize_google"):
            auth.get_credentials()

    def test_network_failure_keeps_the_token(self, expired, monkeypatch):
        # The token used to be deleted on any refresh failure, so one dropped
        # connection meant going through the consent screen again.
        def refresh(creds, request):
            raise TransportError("connection reset")

        monkeypatch.setattr(Credentials, "refresh", refresh)

        with pytest.raises(TransportError):
            auth.get_credentials()
        assert os.path.exists(expired)

    def test_token_without_a_refresh_token_asks_to_authorize_again(
        self, token_path, monkeypatch
    ):
        creds = _credentials(expires_in=-timedelta(minutes=5))
        creds._refresh_token = None
        auth.save_credentials(creds)

        with pytest.raises(GoogleAuthorizationRequired, match="authorize_google"):
            auth.get_credentials()


class TestConsentFlow:
    def test_flow_saves_the_token_and_uses_a_free_port(self, token_path, monkeypatch):
        ports = []

        class FakeFlow:
            def run_local_server(self, port):
                ports.append(port)
                return _credentials(token="from-consent")

        monkeypatch.setattr(
            auth.InstalledAppFlow, "from_client_config", lambda config, scopes: FakeFlow()
        )

        auth.initiate_oauth_flow()

        assert ports == [0]
        assert auth.get_credentials().token == "from-consent"


class TestAuthorizeCommand:
    def test_refuses_without_client_credentials(self, token_path, monkeypatch, capsys):
        monkeypatch.setattr(settings, "google_client_id", "")
        monkeypatch.setattr(settings, "google_client_secret", "")

        assert authorize_google.main() == 1
        assert "GOOGLE_CLIENT_ID" in capsys.readouterr().err

    def test_runs_the_consent_flow(self, token_path, monkeypatch, capsys):
        monkeypatch.setattr(settings, "google_client_id", "client-id")
        monkeypatch.setattr(settings, "google_client_secret", "client-secret")
        flows = []
        monkeypatch.setattr(authorize_google, "initiate_oauth_flow", lambda: flows.append(1))

        assert authorize_google.main() == 0
        assert flows == [1]
        assert token_path in capsys.readouterr().out


def _fail_if_called(*args, **kwargs):
    raise AssertionError("a valid token must not be refreshed")
