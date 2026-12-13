import copy
import errno
import gc
import json
import os
import pickle
import socket
import subprocess
import sys
import time
import traceback
import uuid
import webbrowser
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlparse

import fsspec
import httplib2
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from filelock import Timeout
from google.auth import jwt
from google.auth.exceptions import RefreshError as GoogleRefreshError
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp, Request

from pydrive2._credentials import CredentialStore
from pydrive2.auth import (
    AuthenticationError,
    GoogleAuth,
    InvalidCredentialsError,
    LoadAuth,
    RefreshError,
)
from pydrive2.drive import GoogleDrive
from pydrive2.fs import GDriveFileSystem
from pydrive2.fs.spec import GDriveAuthError
from pydrive2.settings import InvalidConfigError, SettingsError
from pydrive2.test import test_util
from pydrive2.test.test_util import pydrive_retry

TOKEN_URI = "https://oauth2.googleapis.com/token"
EMAIL = "service@example.test"


@pytest.fixture(autouse=True)
def allow_interactive_login(monkeypatch):
    monkeypatch.delenv("GDRIVE_NON_INTERACTIVE", raising=False)


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def service_info(key):
    return {
        "type": "service_account",
        "client_email": EMAIL,
        "private_key_id": "test-key",
        "token_uri": TOKEN_URI,
        "private_key": key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    }


@pytest.fixture
def token_endpoint(monkeypatch):
    calls = []

    def request(http, uri, method="GET", body=None, **kwargs):
        assert (uri, method) == (TOKEN_URI, "POST")
        calls.append(
            parse_qs(body.decode() if isinstance(body, bytes) else body)
        )
        return (
            httplib2.Response({"status": "200"}),
            json.dumps(
                {
                    "access_token": "fresh",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                }
            ).encode(),
        )

    monkeypatch.setattr(httplib2.Http, "request", request)
    return calls


@pytest.mark.parametrize("backend", ["file", "dictionary"])
def test_automatic_http_refresh_is_saved(backend, monkeypatch, tmp_path):
    settings = {
        "client_config_backend": "file",
        "save_credentials": True,
        "save_credentials_backend": backend,
    }
    if backend == "file":
        settings["save_credentials_file"] = str(tmp_path / "user.json")
    else:
        settings.update(save_credentials_dict={}, save_credentials_key="user")
    auth = GoogleAuth(settings=settings)
    auth.credentials = Credentials(
        "old",
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
        expiry=datetime(2099, 1, 1),
    )
    auth.SaveCredentials()
    auth.LoadCredentials()
    export = tmp_path / "export.json"
    auth.SaveCredentialsFile(export)
    http = auth.Get_Http_Object()
    access_tokens = []

    def request(uri, method="GET", headers=None, **kwargs):
        if uri == TOKEN_URI:
            return (
                httplib2.Response({"status": "200"}),
                json.dumps(
                    {
                        "access_token": "new",
                        "refresh_token": "rotated",
                        "expires_in": 3600,
                    }
                ).encode(),
            )
        access_tokens.append(headers["authorization"])
        status = "200" if headers["authorization"] == "Bearer new" else "401"
        return httplib2.Response({"status": status}), b"{}"

    monkeypatch.setattr(http.http, "request", request)
    assert http.request("https://example.test/drive")[0].status == 200
    assert access_tokens == ["Bearer old", "Bearer new"]
    reopened = GoogleAuth(settings=settings)
    reopened.LoadCredentials()
    assert reopened.credentials.refresh_token == "rotated"
    assert json.loads(export.read_text())["refresh_token"] == "refresh"


@pytest.mark.parametrize("save_credentials", [False, True])
def test_login_respects_save_credentials(
    save_credentials, tmp_path, mocker, token_endpoint
):
    path = tmp_path / "user.json"
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": save_credentials,
            "save_credentials_backend": "file",
            "save_credentials_file": str(path),
        }
    )
    auth.LoadCredentialsFile(path)
    auth.flow = mocker.Mock()
    auth.flow.run_local_server.return_value = Credentials(
        "initial",
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    auth.LocalWebserverAuth(launch_browser=False)
    assert path.exists() == save_credentials
    # The transport can refresh the login before a subsequent LoadCredentials.
    http = auth.Get_Http_Object()
    http.credentials.refresh(Request(http.http))
    assert len(token_endpoint) == 1
    if save_credentials:
        assert json.loads(path.read_text())["token"] == "fresh"
    else:
        assert not path.exists()

    auth.SaveCredentials()
    assert json.loads(path.read_text())["token"] == "fresh"


def test_refresh_only_credentials_round_trip(tmp_path, token_endpoint):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        None,
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    path = tmp_path / "user.json"
    auth.SaveCredentialsFile(path)

    other = GoogleAuth(settings_file=None)
    other.LoadCredentialsFile(path)
    other.LocalWebserverAuth()
    assert other.credentials.valid
    assert json.loads(path.read_text())["token"] == "fresh"
    assert len(token_endpoint) == 1


def test_refresh_retries_failed_cache_write(tmp_path, mocker, token_endpoint):
    path = tmp_path / "user.json"
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        None,
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    auth.SaveCredentialsFile(path)
    auth.LoadCredentialsFile(path)
    replace = mocker.patch("os.replace", side_effect=OSError("replace failed"))
    with pytest.raises(OSError, match="replace failed"):
        auth.Refresh()
    mocker.stop(replace)
    auth.Refresh()
    assert len(token_endpoint) == 1
    assert json.loads(path.read_text())["token"] == "fresh"


@pytest.mark.parametrize(
    ("status", "response", "message"),
    [
        pytest.param(
            "400",
            json.dumps(
                {
                    "error": "invalid_grant",
                    "error_description": "Token has been revoked.",
                    "refresh_token": "secret-value",
                }
            ),
            "Access token refresh failed: "
            "(invalid_grant) Token has been revoked.",
            id="oauth-error",
        ),
        pytest.param(
            "400",
            json.dumps(
                {"error": "invalid_client", "id_token": "secret-value"}
            ),
            "Access token refresh failed: (invalid_client)",
            id="oauth-error-without-description",
        ),
        pytest.param(
            "200",
            json.dumps({"id_token": "secret-value"}),
            "Access token refresh failed.",
            id="no-access-token",
        ),
        pytest.param(
            "400",
            json.dumps({"message": "secret-value"}),
            "Access token refresh failed.",
            id="json-without-an-error",
        ),
    ],
)
def test_refresh_after_a_failed_token_response_reports_only_its_oauth_error(
    monkeypatch, status, response, message
):
    def request(http, uri, method="GET", body=None, **kwargs):
        return httplib2.Response({"status": status}), response.encode()

    monkeypatch.setattr(httplib2.Http, "request", request)
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        "old",
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    with pytest.raises(RefreshError) as error:
        auth.Refresh()
    assert str(error.value) == message


@pytest.fixture
def login_drive_rejects():
    """A login whose token Drive rejects and whose refresh Google refuses.

    The token has not expired by the clock, so no refresh happens before
    a request: google-auth refreshes after Drive answers 401.
    """
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        "made-up-token",
        refresh_token="made-up-refresh-token",
        client_id="000000000000-made-up.apps.googleusercontent.com",
        client_secret="made-up-secret",
        token_uri=TOKEN_URI,
        expiry=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
    )
    return auth


@pytest.mark.drive
@pytest.mark.parametrize(
    "request_drive",
    [
        pytest.param(lambda auth: auth.Refresh(), id="refresh"),
        pytest.param(
            lambda auth: (
                GoogleDrive(auth).CreateFile({"id": "root"}).FetchMetadata()
            ),
            id="file-metadata",
        ),
        pytest.param(
            lambda auth: GoogleDrive(auth).ListFile().GetList(),
            id="file-list",
        ),
        pytest.param(
            lambda auth: (
                GoogleDrive(auth)
                .CreateFile({"id": "root"})
                .GetContentIOBuffer()
            ),
            id="download",
        ),
        pytest.param(lambda auth: GoogleDrive(auth).GetAbout(), id="about"),
        pytest.param(
            lambda auth: GDriveFileSystem("root", auth).ls("root"),
            id="filesystem",
        ),
    ],
)
def test_request_whose_token_refresh_fails_raises_refresh_error(
    login_drive_rejects, request_drive
):
    with pytest.raises(RefreshError) as error:
        request_drive(login_drive_rejects)
    message = str(error.value)
    assert message.startswith("Access token refresh failed: (invalid_client) ")
    assert "{" not in message
    assert isinstance(error.value.__cause__, GoogleRefreshError)


@pytest.mark.drive
def test_download_whose_refresh_fails_after_the_first_chunk_raises_refresh_error(
    service_auth, new_file, monkeypatch
):
    drive = GoogleDrive(service_auth)
    file = new_file({"name": uuid.uuid4().hex})
    file.SetContentString("x" * 2048)
    pydrive_retry(file.Upload)
    reader = drive.CreateFile({"id": file["id"]})
    stream = reader.GetContentIOBuffer(chunksize=1024)
    assert stream.read() == b"x" * 1024

    # The login expires between chunks, and Google refuses to refresh it.
    expired = Credentials(
        "made-up-token",
        refresh_token="made-up-refresh-token",
        client_id="000000000000-made-up.apps.googleusercontent.com",
        client_secret="made-up-secret",
        token_uri=TOKEN_URI,
        expiry=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1),
    )
    monkeypatch.setattr(reader.http, "credentials", expired)
    with pytest.raises(RefreshError) as error:
        stream.read()
    message = str(error.value)
    assert message.startswith("Access token refresh failed: (invalid_client) ")
    assert "{" not in message
    assert isinstance(error.value.__cause__, GoogleRefreshError)


@pytest.mark.drive
def test_service_auth_after_google_refuses_the_account_reports_its_oauth_error(
    service_info,
):
    auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": {"client_json_dict": service_info},
        }
    )
    with pytest.raises(RefreshError) as error:
        auth.ServiceAuth()
    message = str(error.value)
    assert message.startswith("Access token refresh failed: (invalid_grant) ")
    assert "{" not in message


def test_concurrent_login_refreshes_and_saves_once(mocker, token_endpoint):
    saved = {}
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": True,
            "save_credentials_backend": "dictionary",
            "save_credentials_dict": saved,
            "save_credentials_key": "user",
        }
    )
    auth.credentials = Credentials(
        None,
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    refresh_if_expired = auth._refresh_if_expired
    workers = Barrier(2)

    def refresh_together():
        workers.wait(timeout=10)
        refresh_if_expired()

    mocker.patch.object(
        auth, "_refresh_if_expired", side_effect=refresh_together
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(auth.LocalWebserverAuth) for _ in range(2)]
        for call in calls:
            call.result()

    assert len(token_endpoint) == 1
    assert json.loads(saved["user"])["token"] == "fresh"


@pytest.mark.parametrize("local_server", [False, True])
def test_scope_change_raises_authentication_error(mocker, local_server):
    auth = GoogleAuth(settings_file=None)
    auth.flow = mocker.Mock()
    error = Warning("Scope has changed")
    if local_server:
        auth.flow.run_local_server.side_effect = error
    else:
        auth.flow.fetch_token.side_effect = error
    with pytest.raises(AuthenticationError) as raised:
        if local_server:
            auth.LocalWebserverAuth(launch_browser=False)
        else:
            auth.Authenticate("code")
    assert raised.value.__cause__ is error


@pytest.mark.parametrize(
    "source",
    [
        "client_json",
        "client_json_dict",
        "client_json_file_path",
        "client_pkcs12_file_path",
    ],
)
def test_service_account_signing(
    source, service_info, key, tmp_path, token_endpoint
):
    config = {"client_user_email": "delegate@example.test"}
    if source == "client_json_dict":
        config[source] = service_info
    elif source == "client_json":
        config[source] = json.dumps(service_info)
    else:
        keyfile = tmp_path / "key"
        if source == "client_pkcs12_file_path":
            keyfile.write_bytes(
                pkcs12.serialize_key_and_certificates(
                    b"key",
                    key,
                    None,
                    None,
                    serialization.BestAvailableEncryption(b"notasecret"),
                )
            )
            config["client_service_email"] = EMAIL
        else:
            keyfile.write_text(json.dumps(service_info))
        config[source] = str(keyfile)
    settings = {
        "client_config_backend": "service",
        "service_config": config,
        "oauth_scope": ["scope-a", "scope-b"],
        "save_credentials": True,
        "save_credentials_backend": "dictionary",
        "save_credentials_dict": {},
        "save_credentials_key": "account",
    }
    auth = GoogleAuth(settings=settings)
    auth.ServiceAuth()
    assertion = token_endpoint[0]["assertion"][0]
    claims = jwt.decode(assertion, verify=False)
    assert (claims["iss"], claims["sub"], claims["scope"]) == (
        EMAIL,
        "delegate@example.test",
        "scope-a scope-b",
    )
    assert auth.credentials.valid
    assert isinstance(auth.http, AuthorizedHttp)
    assert auth.http.http is not auth.Get_Http_Object().http
    assert 308 not in auth.http.http.redirect_codes
    assert not settings["save_credentials_dict"]
    with pytest.raises(InvalidCredentialsError):
        auth.SaveCredentials()


def test_login_options_and_port_fallback(mocker):
    auth = GoogleAuth(
        settings={
            "client_config_backend": "settings",
            "get_refresh_token": True,
            "client_config": {"client_id": "id", "client_secret": "secret"},
        }
    )
    query = parse_qs(urlparse(auth.GetAuthUrl()).query)
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"]
    mocker.patch("webbrowser.get", side_effect=webbrowser.Error("No browser"))
    login = mocker.patch.object(
        auth.flow,
        "run_local_server",
        side_effect=[
            OSError(errno.EADDRINUSE, "busy"),
            Credentials("token"),
        ],
    )
    auth.LocalWebserverAuth(
        port_numbers=[8080, 8090],
        host_name="localhost",
        bind_addr="127.0.0.1",
    )
    assert [call.kwargs["port"] for call in login.call_args_list] == [
        8080,
        8090,
    ]
    assert login.call_args.kwargs["open_browser"] is False
    assert login.call_args.kwargs["bind_addr"] == "127.0.0.1"
    assert auth.service is not None


def test_custom_auth_and_online_only_cache(tmp_path, mocker):
    path = tmp_path / "online"
    auth = GoogleAuth(
        settings={
            "client_config_backend": "settings",
            "save_credentials": True,
            "save_credentials_backend": "file",
            "save_credentials_file": str(path),
            "client_config": {
                "client_id": "id",
                "client_secret": "secret",
                "redirect_uri": "https://example.test/callback",
            },
        }
    )
    query = parse_qs(urlparse(auth.GetAuthUrl()).query)
    assert query["access_type"] == ["online"]
    assert query["redirect_uri"] == ["https://example.test/callback"]
    mocker.patch.object(auth.flow, "fetch_token")
    auth.flow.oauth2session.token = {
        "access_token": "online",
        "expires_at": 4102444800,
    }
    auth.Auth("code")
    auth.flow.fetch_token.assert_called_once_with(code="code")
    other = GoogleAuth(settings_file=None)
    other.LoadCredentialsFile(path)
    assert other.credentials.valid
    assert other.credentials.refresh_token is None


def test_loopback_code_exchange(tmp_path, monkeypatch, mocker):
    auth = GoogleAuth(
        settings={
            "client_config_backend": "settings",
            "client_config": {
                "client_id": "client",
                "client_secret": "secret",
            },
            "get_refresh_token": True,
            "save_credentials": True,
            "save_credentials_backend": "file",
            "save_credentials_file": str(tmp_path / "user.json"),
        }
    )
    challenge = None
    callback = None

    def open_browser(url, **kwargs):
        nonlocal challenge, callback
        query = parse_qs(urlparse(url).query)
        assert query["code_challenge_method"] == ["S256"]
        challenge = query["code_challenge"][0]
        redirect = urlparse(query["redirect_uri"][0])
        callback = HTTPConnection(redirect.hostname, redirect.port, timeout=5)
        params = urlencode({"state": query["state"][0], "code": "approved"})
        callback.request("GET", f"{redirect.path}?{params}")
        return True

    def token_response(session, request, **kwargs):
        form = parse_qs(request.body)
        assert form["code"] == ["approved"]
        digest = sha256(form["code_verifier"][0].encode()).digest()
        assert urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge
        response = requests.Response()
        response.request = request
        response.status_code = 200
        response._content = json.dumps(
            {
                "access_token": "access",
                "refresh_token": "refresh",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        ).encode()
        return response

    monkeypatch.setattr(
        webbrowser, "get", lambda *args: mocker.Mock(open=open_browser)
    )
    monkeypatch.setattr(requests.Session, "send", token_response)
    try:
        auth.LocalWebserverAuth(host_name="127.0.0.1", port_numbers=[0])
        assert callback.getresponse().status == 200
    finally:
        if callback is not None:
            callback.close()
    auth.LoadCredentials()
    assert auth.credentials.valid
    assert auth.credentials.refresh_token == "refresh"


def test_failed_file_save_preserves_previous_credentials(tmp_path, mocker):
    path = tmp_path / "user.json"
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        "original", client_id="id", client_secret="secret"
    )
    auth.SaveCredentialsFile(path)
    original_files = set(tmp_path.iterdir())
    auth.credentials = Credentials("updated")
    mocker.patch("os.replace", side_effect=OSError("replace failed"))
    with pytest.raises(OSError, match="replace failed"):
        auth.SaveCredentialsFile(path)
    auth.LoadCredentialsFile(path)
    assert auth.credentials.token == "original"
    assert set(tmp_path.iterdir()) == original_files


LEGACY_CREDENTIALS = json.dumps(
    {"_class": "OAuth2Credentials", "access_token": "old"}
)


def test_loading_a_credentials_file_saved_by_1x_names_the_file_and_the_cause(
    tmp_path,
):
    path = tmp_path / "credentials.json"
    path.write_text(LEGACY_CREDENTIALS)
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(
        InvalidCredentialsError, match="saved by PyDrive2 1.x"
    ) as error:
        auth.LoadCredentialsFile(path)
    assert str(path) in str(error.value)


def test_loading_dictionary_credentials_saved_by_1x_names_the_cause():
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": True,
            "save_credentials_backend": "dictionary",
            "save_credentials_dict": {"user": LEGACY_CREDENTIALS},
            "save_credentials_key": "user",
        }
    )
    with pytest.raises(
        InvalidCredentialsError, match="saved by PyDrive2 1.x"
    ) as error:
        auth.LoadCredentials()
    assert "new save_credentials_key" in str(error.value)
    assert "save_credentials_key 'user'" in str(error.value)


def test_loading_a_bare_token_response_is_not_called_a_1x_file(tmp_path):
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"access_token": "token", "expires_in": 3599}))
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(
        InvalidCredentialsError, match="not in the format"
    ) as error:
        auth.LoadCredentialsFile(path)
    assert "1.x" not in str(error.value)


def test_loading_a_credentials_file_that_is_not_json_names_the_file(tmp_path):
    path = tmp_path / "credentials.json"
    path.write_text("not json")
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(
        InvalidCredentialsError, match="Expecting value"
    ) as error:
        auth.LoadCredentialsFile(path)
    assert str(path) in str(error.value)


def test_missing_client_secrets_file_is_named_with_the_reason(tmp_path):
    path = tmp_path / "client_secrets.json"
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(InvalidConfigError, match="No such file") as error:
        auth.LoadClientConfigFile(path)
    assert str(path) in str(error.value)


def test_incomplete_client_secrets_file_names_the_missing_key(tmp_path):
    path = tmp_path / "client_secrets.json"
    client = {
        "client_id": "id",
        "auth_uri": "https://example.test/auth",
        "token_uri": TOKEN_URI,
        "redirect_uris": ["http://localhost"],
    }
    path.write_text(json.dumps({"installed": client}))
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(
        InvalidConfigError, match="missing 'client_secret'"
    ) as error:
        auth.LoadClientConfigFile(path)
    assert str(path) in str(error.value)


def test_client_secrets_file_of_another_kind_names_what_is_expected(tmp_path):
    path = tmp_path / "service_account.json"
    path.write_text(json.dumps({"type": "service_account", "project_id": "p"}))
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(
        InvalidConfigError, match="'web' or 'installed'"
    ) as error:
        auth.LoadClientConfigFile(path)
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    ("redirect_uris"), [[], "http://localhost"], ids=["empty", "string"]
)
def test_client_secrets_file_without_a_redirect_uri_list_names_the_field(
    tmp_path, redirect_uris
):
    client = {
        "client_id": "id",
        "client_secret": "secret",
        "auth_uri": "https://example.test/auth",
        "token_uri": TOKEN_URI,
        "redirect_uris": redirect_uris,
    }
    path = tmp_path / "client_secrets.json"
    path.write_text(json.dumps({"installed": client}))
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(InvalidConfigError, match="'redirect_uris'") as error:
        auth.LoadClientConfigFile(path)
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    "content", ['["web"]', "null", "123", '{"web": "client"}']
)
def test_client_secrets_file_that_is_not_a_client_object_says_what_is_expected(
    tmp_path, content
):
    path = tmp_path / "client_secrets.json"
    path.write_text(content)
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(InvalidConfigError, match="'web' or 'installed'"):
        auth.LoadClientConfigFile(path)


def test_client_config_with_a_revoke_uri_is_accepted():
    auth = GoogleAuth(
        settings={
            "client_config_backend": "settings",
            "client_config": {
                "client_id": "id",
                "client_secret": "secret",
                "revoke_uri": "https://oauth2.googleapis.com/revoke",
            },
        }
    )
    assert "client_id=id" in auth.GetAuthUrl()


def test_filesystem_error_for_a_missing_key_file_names_the_file(tmp_path):
    path = tmp_path / "missing.json"
    with pytest.raises(GDriveAuthError, match="No such file") as error:
        GDriveFileSystem(
            "root", use_service_account=True, client_json_file_path=str(path)
        )
    assert str(path) in str(error.value)


def test_filesystem_error_for_a_malformed_key_file_names_the_file(tmp_path):
    path = tmp_path / "service_account.json"
    path.write_text('{"type": "service_account",')
    with pytest.raises(GDriveAuthError, match="Expecting") as error:
        GDriveFileSystem(
            "root", use_service_account=True, client_json_file_path=str(path)
        )
    assert str(path) in str(error.value)


def test_filesystem_error_for_1x_client_json_does_not_mention_a_dictionary():
    with pytest.raises(
        GDriveAuthError, match="saved by PyDrive2 1.x"
    ) as error:
        GDriveFileSystem(
            "root",
            client_id="id",
            client_secret="secret",
            client_json=LEGACY_CREDENTIALS,
        )
    assert "in client_json" in str(error.value)
    assert "save_credentials_key" not in str(error.value)


def test_filesystem_error_for_an_unreachable_token_server_says_so(
    monkeypatch, service_info
):
    def request(http, uri, method="GET", body=None, **kwargs):
        raise httplib2.ServerNotFoundError("Unable to find the server")

    monkeypatch.setattr(httplib2.Http, "request", request)
    with pytest.raises(GDriveAuthError, match="could not reach Google"):
        GDriveFileSystem(
            "root",
            use_service_account=True,
            client_json=json.dumps(service_info),
        )


def test_filesystem_refresh_error_leaves_out_the_token_response(
    monkeypatch, service_info
):
    def request(http, uri, method="GET", body=None, **kwargs):
        response = json.dumps({"id_token": "secret-value"}).encode()
        return httplib2.Response({"status": "200"}), response

    monkeypatch.setattr(httplib2.Http, "request", request)
    with pytest.raises(
        GDriveAuthError, match="could not be refreshed"
    ) as error:
        GDriveFileSystem(
            "root",
            use_service_account=True,
            client_json=json.dumps(service_info),
        )
    assert "secret-value" not in str(error.value)


@pytest.fixture
def service_account_auth():
    return GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": {
                "client_json_file_path": "service-account.json"
            },
        }
    )


def test_get_auth_url_with_service_account_settings_says_to_call_service_auth(
    service_account_auth,
):
    with pytest.raises(InvalidConfigError, match=r"Call ServiceAuth\(\)"):
        service_account_auth.GetAuthUrl()


@pytest.mark.parametrize(
    "environment",
    [{}, {"GDRIVE_NON_INTERACTIVE": "true"}],
    ids=["interactive", "non-interactive"],
)
def test_first_drive_call_with_service_account_settings_says_to_call_service_auth(
    service_account_auth, monkeypatch, environment
):
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(InvalidConfigError, match=r"Call ServiceAuth\(\)"):
        GoogleDrive(service_account_auth).ListFile().GetList()


def test_get_auth_url_with_service_account_settings_uses_a_loaded_oauth_client(
    service_account_auth, tmp_path
):
    client = {
        "client_id": "loaded-client-id",
        "client_secret": "secret",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": TOKEN_URI,
        "redirect_uris": ["http://localhost"],
    }
    path = tmp_path / "client_secrets.json"
    path.write_text(json.dumps({"installed": client}))
    service_account_auth.LoadClientConfigFile(path)
    assert "client_id=loaded-client-id" in service_account_auth.GetAuthUrl()


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        pytest.param({}, "'service_config' setting", id="default-settings"),
        pytest.param(
            {"client_config_backend": "service", "service_config": {}},
            "'service_config' setting",
            id="empty-service-config",
        ),
        pytest.param(
            {"client_config_backend": "file", "service_config": "key.json"},
            "'service_config' setting must be a mapping",
            id="service-config-that-is-not-a-mapping",
        ),
        pytest.param(
            {"client_config_backend": "file", "service_config": []},
            "'service_config' setting must be a mapping",
            id="service-config-that-is-an-empty-list",
        ),
    ],
)
def test_service_auth_without_a_usable_service_config_names_the_setting(
    settings, message
):
    auth = GoogleAuth(settings=settings)
    with pytest.raises(InvalidConfigError, match=message):
        auth.ServiceAuth()


DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"


@pytest.fixture
def default_settings(monkeypatch):
    settings = copy.deepcopy(GoogleAuth.DEFAULT_SETTINGS)
    monkeypatch.setattr(GoogleAuth, "DEFAULT_SETTINGS", settings)
    return settings


def test_settings_changed_on_one_instance_do_not_reach_the_next(
    default_settings,
):
    first = GoogleAuth(settings_file=None)
    first.settings["client_config_file"] = "first.json"
    first.settings["oauth_scope"].append("extra")
    second = GoogleAuth(settings_file=None)
    assert second.settings["client_config_file"] == "client_secrets.json"
    assert second.settings["oauth_scope"] == [DRIVE_SCOPE]
    assert default_settings["oauth_scope"] == [DRIVE_SCOPE]


def test_default_scopes_are_not_shared_between_settings_dictionaries():
    first = GoogleAuth(settings={"client_config_backend": "file"})
    first.settings["oauth_scope"].append("extra")
    second = GoogleAuth(settings={"client_config_backend": "file"})
    assert second.settings["oauth_scope"] == [DRIVE_SCOPE]


def test_class_default_set_before_creating_an_instance_is_used(
    default_settings,
):
    default_settings["client_config_file"] = "custom.json"
    auth = GoogleAuth(settings_file=None)
    assert auth.settings["client_config_file"] == "custom.json"


def test_class_default_set_after_creating_an_instance_does_not_reach_it(
    default_settings,
):
    auth = GoogleAuth(settings_file=None)
    default_settings["client_config_file"] = "late.json"
    assert auth.settings["client_config_file"] == "client_secrets.json"


def test_credential_dictionary_on_the_class_default_receives_the_token(
    default_settings,
):
    saved = {}
    default_settings.update(
        save_credentials=True,
        save_credentials_backend="dictionary",
        save_credentials_dict=saved,
        save_credentials_key="user",
    )
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("token")
    auth.SaveCredentials()
    assert json.loads(saved["user"])["token"] == "token"


def test_filesystems_do_not_share_their_scope_list():
    first, second = (
        GDriveFileSystem(
            "root",
            client_id="id",
            client_secret="secret",
            client_json=Credentials("token").to_json(),
            skip_instance_cache=True,
        )
        for _ in range(2)
    )
    first.client.auth.settings["oauth_scope"].append("extra")
    assert "extra" not in second.client.auth.settings["oauth_scope"]


def test_empty_settings_dictionary_becomes_the_settings_of_the_instance(
    default_settings,
):
    settings = {}
    auth = GoogleAuth(settings=settings)
    assert auth.settings is settings
    assert settings["client_config_file"] == "client_secrets.json"
    assert settings["oauth_scope"] is not default_settings["oauth_scope"]


@pytest.mark.parametrize(
    "use_cache",
    [
        pytest.param(GoogleAuth.LocalWebserverAuth, id="LocalWebserverAuth"),
        pytest.param(lambda auth: auth.Auth("code"), id="Auth"),
        pytest.param(GoogleAuth.Refresh, id="Refresh"),
    ],
)
@pytest.mark.parametrize(
    "cache_settings",
    [
        pytest.param({}, id="only-the-flag"),
        pytest.param(
            {
                "save_credentials_backend": "file",
                "save_credentials_file": "token.json",
            },
            id="flag-and-file",
        ),
    ],
)
def test_sign_in_after_saving_is_turned_on_later_raises_invalid_config(
    use_cache, cache_settings
):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("test")
    auth.settings.update(cache_settings, save_credentials=True)
    with pytest.raises(InvalidConfigError, match="changed after this"):
        use_cache(auth)


@pytest.fixture
def cache_files(tmp_path):
    return str(tmp_path / "first.json"), str(tmp_path / "second.json")


@pytest.mark.parametrize(
    "use_cache",
    [GoogleAuth.LoadCredentials, GoogleAuth.SaveCredentials],
    ids=["LoadCredentials", "SaveCredentials"],
)
@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda files: {"save_credentials_file": files[1]},
            id="another-file",
        ),
        pytest.param(
            lambda files: {
                "save_credentials_backend": "dictionary",
                "save_credentials_dict": {},
                "save_credentials_key": "user",
            },
            id="another-backend",
        ),
    ],
)
def test_cache_use_after_its_destination_changes_raises_and_writes_nothing(
    use_cache, change, cache_files
):
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": True,
            "save_credentials_backend": "file",
            "save_credentials_file": cache_files[0],
        }
    )
    auth.credentials = Credentials("test")
    auth.settings.update(change(cache_files))
    with pytest.raises(InvalidConfigError, match="changed after this"):
        use_cache(auth)
    assert not any(os.path.exists(path) for path in cache_files)
    assert not auth.settings.get("save_credentials_dict")


def test_auth_after_an_explicit_load_and_saving_turned_on_later_raises(
    cache_files,
):
    auth = GoogleAuth(settings_file=None)
    auth.LoadCredentialsFile(cache_files[0])
    auth.settings["save_credentials"] = True
    with pytest.raises(InvalidConfigError, match="changed after this"):
        auth.Auth("code")


@pytest.mark.parametrize(
    ("created_with", "changed_to"),
    [
        ("{here}/token.json", "{here}/./token.json"),
        ("token.json", "{here}/token.json"),
        ("{here}/token.json", "token.json"),
    ],
    ids=["with-a-dot", "relative-to-absolute", "absolute-to-relative"],
)
def test_save_credentials_after_the_cache_file_is_written_another_way_saves(
    tmp_path, monkeypatch, created_with, changed_to
):
    monkeypatch.chdir(tmp_path)
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": True,
            "save_credentials_backend": "file",
            "save_credentials_file": created_with.format(here=tmp_path),
        }
    )
    auth.credentials = Credentials("test")
    auth.settings["save_credentials_file"] = changed_to.format(here=tmp_path)
    auth.SaveCredentials()
    assert json.loads((tmp_path / "token.json").read_text())["token"] == "test"


def test_save_credentials_after_a_chdir_writes_the_cache_chosen_at_creation(
    tmp_path, monkeypatch
):
    start, elsewhere = tmp_path / "start", tmp_path / "elsewhere"
    start.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(start)
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": True,
            "save_credentials_backend": "file",
            "save_credentials_file": "token.json",
        }
    )
    auth.credentials = Credentials("test")
    monkeypatch.chdir(elsewhere)
    auth.SaveCredentials()
    assert json.loads((start / "token.json").read_text())["token"] == "test"
    assert list(elsewhere.iterdir()) == []


def dictionary_cache_auth(saved):
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": True,
            "save_credentials_backend": "dictionary",
            "save_credentials_dict": saved,
            "save_credentials_key": "user",
        }
    )
    auth.credentials = Credentials("test")
    return auth


def test_save_credentials_after_the_cache_dictionary_is_replaced_writes_nothing():
    first = {}
    auth = dictionary_cache_auth(first)
    auth.settings["save_credentials_dict"] = second = {}
    with pytest.raises(InvalidConfigError, match="changed after this"):
        auth.SaveCredentials()
    assert first == second == {}


def test_refresh_of_a_cached_login_after_its_cache_setting_changes_raises():
    first = {}
    auth = dictionary_cache_auth(first)
    auth.SaveCredentials()
    auth.LoadCredentials()
    saved = dict(first)
    auth.settings.update(save_credentials=False, save_credentials_dict={})
    with pytest.raises(InvalidConfigError, match="changed after this"):
        auth.Refresh()
    assert first == saved


def test_save_credentials_after_an_unused_cache_setting_changes_saves(
    cache_files,
):
    saved = {}
    auth = dictionary_cache_auth(saved)
    auth.settings["save_credentials_file"] = cache_files[0]
    auth.SaveCredentials()
    assert json.loads(saved["user"])["token"] == "test"
    assert not os.path.exists(cache_files[0])


def test_credentials_file_rejects_symlinks(tmp_path):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("test")
    link = tmp_path / "link"
    target = tmp_path / "target"
    target.write_text("original")
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Symlinks unavailable")
    with pytest.raises(InvalidCredentialsError):
        auth.SaveCredentialsFile(link)
    with pytest.raises(InvalidCredentialsError):
        auth.LoadCredentialsFile(link)
    assert target.read_text() == "original"


def test_credential_cache_preserves_granted_scopes_separately_from_requested(
    tmp_path,
):
    auth = GoogleAuth(settings_file=None)
    full = "https://www.googleapis.com/auth/drive"
    auth.credentials = Credentials(
        "token", scopes=[full], granted_scopes=[full + ".file"]
    )
    path = tmp_path / "user.json"
    auth.SaveCredentialsFile(path)
    auth.LoadCredentialsFile(path)
    assert auth.credentials.scopes == [full]
    assert auth.credentials.granted_scopes == [full + ".file"]


def test_save_waits_for_open_credential_reader(tmp_path, monkeypatch):
    path = tmp_path / "user.json"
    writer = CredentialStore(path)
    writer.lock.timeout = 0
    writer.save(Credentials("original"))
    reader = GoogleAuth(settings_file=None)
    opened, finish = Event(), Event()

    @contextmanager
    def hold_reader(*args, **kwargs):
        with open(*args, **kwargs) as stream:
            opened.set()
            assert finish.wait(10)
            yield stream

    monkeypatch.setattr(
        "pydrive2._credentials.open", hold_reader, raising=False
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        loading = pool.submit(reader.LoadCredentialsFile, path)
        try:
            assert opened.wait(10)
            with pytest.raises(Timeout):
                writer.save(Credentials("updated"))
        finally:
            finish.set()
        loading.result(timeout=10)
    assert reader.credentials.token == "original"
    writer.save(Credentials("updated"))
    assert writer.load().token == "updated"


def test_read_only_and_missing_cache(tmp_path, mocker):
    path = tmp_path / "user.json"
    store = CredentialStore(path)
    acquire = mocker.patch.object(
        store.lock, "acquire", side_effect=OSError(errno.EROFS, "read only")
    )
    assert store.load() is None
    acquire.assert_not_called()
    path.write_text('{"token": "provisioned"}')
    assert store.load().token == "provisioned"
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("source", ["file", "assignment"])
def test_switching_credentials_rebuilds_transports(source, tmp_path, mocker):
    auth = GoogleAuth(settings_file=None)
    raw_http = httplib2.Http()
    auth.http = raw_http
    first = Credentials("first")
    auth.credentials = first
    drive = GoogleDrive(auth)
    execute = mocker.patch(
        "googleapiclient.http.HttpRequest.execute",
        autospec=True,
        return_value={},
    )
    drive.GetAbout()
    old_service = auth.service
    old_thread_http = drive.http
    auth.credentials = first
    assert auth.service is old_service

    second = Credentials("second")
    if source == "file":
        path = tmp_path / "second.json"
        path.write_text(second.to_json())
        auth.LoadCredentialsFile(path)
    else:
        auth.credentials = second
    assert auth.service is None
    file = drive.CreateFile({"id": "test-file"})
    file.DeletePermission("test-permission")
    request = execute.call_args.args[0]
    assert auth.service is not old_service
    assert request.http is auth.http
    assert request.http.http is raw_http
    assert request.http.credentials is auth.credentials
    assert execute.call_args.kwargs["http"] is file.http
    assert file.http is not old_thread_http
    assert file.http.credentials is auth.credentials
    assert auth.credentials.token == "second"


def test_expired_user_credentials_after_service_login(
    service_info, token_endpoint, mocker
):
    auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": {"client_json_dict": service_info},
        }
    )
    auth.ServiceAuth()
    auth.credentials = Credentials(
        None,
        refresh_token="user-refresh",
        token_uri=TOKEN_URI,
        client_id="id",
        client_secret="secret",
    )
    mocker.patch("googleapiclient.http.HttpRequest.execute", return_value={})
    GoogleDrive(auth).GetAbout()
    assert token_endpoint[-1]["refresh_token"] == ["user-refresh"]
    assert auth.http.credentials is auth.credentials


def test_reauth_uses_explicit_profile(tmp_path, mocker):
    default = tmp_path / "default.json"
    profile = tmp_path / "profile.json"
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": True,
            "save_credentials_backend": "file",
            "save_credentials_file": str(default),
        }
    )
    auth.credentials = Credentials("default-user")
    auth.SaveCredentials()
    auth.credentials = Credentials("expired", expiry=datetime(2001, 1, 1))
    auth.SaveCredentialsFile(profile)
    auth.LoadCredentialsFile(profile)
    auth.flow = mocker.Mock()
    auth.flow.run_local_server.return_value = Credentials("new-profile-user")
    auth.LocalWebserverAuth()
    assert json.loads(profile.read_text())["token"] == "new-profile-user"
    assert json.loads(default.read_text())["token"] == "default-user"


@pytest.mark.parametrize("backend", ["file", "dictionary"])
def test_shared_cache_refresh_rotation(backend, tmp_path, monkeypatch):
    settings = {
        "client_config_backend": "file",
        "save_credentials": True,
        "save_credentials_backend": backend,
    }
    if backend == "file":
        settings["save_credentials_file"] = str(tmp_path / "user.json")
    else:
        settings.update(save_credentials_dict={}, save_credentials_key="user")
    first, second = (GoogleAuth(settings=settings) for _ in range(2))
    first.credentials = Credentials(
        None,
        refresh_token="original",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    first.SaveCredentials()
    first.LoadCredentials()
    second.LoadCredentials()
    arrivals = Barrier(2)
    token_requests = []

    def request(http, uri, method, body=None, **kwargs):
        assert uri == TOKEN_URI
        assert parse_qs(body.decode())["refresh_token"] == ["original"]
        token_requests.append(uri)
        return httplib2.Response({"status": "200"}), json.dumps(
            {
                "access_token": "fresh",
                "refresh_token": "rotated",
                "expires_in": 3600,
            }
        ).encode()

    def refresh(auth):
        arrivals.wait(timeout=10)
        auth.Refresh()

    monkeypatch.setattr(httplib2.Http, "request", request)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(refresh, [first, second]))
    assert len(token_requests) == 1
    for auth in (first, second):
        assert (auth.credentials.token, auth.credentials.refresh_token) == (
            "fresh",
            "rotated",
        )
        assert auth.credentials.valid
    detached = pickle.loads(pickle.dumps(second.credentials))
    assert detached.refresh_token == "rotated"
    assert detached.store is None


def test_refresh_does_not_overwrite_a_different_login(
    tmp_path, token_endpoint
):
    path = tmp_path / "user.json"
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        None,
        refresh_token="first",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    auth.SaveCredentialsFile(path)
    auth.LoadCredentialsFile(path)
    replacement = GoogleAuth(settings_file=None)
    replacement.credentials = Credentials("second-user")
    replacement.SaveCredentialsFile(path)

    auth.Refresh()
    assert len(token_endpoint) == 1
    assert auth.credentials.token == "fresh"
    replacement.LoadCredentialsFile(path)
    assert replacement.credentials.token == "second-user"


@pytest.mark.parametrize("backend", ["settings", "file"])
def test_token_endpoint_comes_from_client_configuration(
    backend, tmp_path, monkeypatch
):
    path = tmp_path / "user.json"
    endpoint = "https://proxy.example.test/oauth/token"
    config = {
        "client_id": "id",
        "client_secret": "secret",
        "token_uri": endpoint,
    }
    settings = {"client_config_backend": backend}
    if backend == "settings":
        settings["client_config"] = config
    else:
        client_file = tmp_path / "client_secrets.json"
        client_file.write_text(
            json.dumps(
                {
                    "web": {
                        **config,
                        "auth_uri": "https://accounts.example.test/auth",
                        "redirect_uris": ["http://localhost"],
                    }
                }
            )
        )
        settings["client_config_file"] = str(client_file)
    auth = GoogleAuth(settings=settings)
    auth.credentials = Credentials(
        None,
        refresh_token="refresh",
        token_uri="https://cache-only.example.test/token",
        client_id="id",
        client_secret="secret",
    )
    auth.SaveCredentialsFile(path)
    other = GoogleAuth(settings=settings)
    other.LoadCredentialsFile(path)
    calls = []

    def request(http, uri, **kwargs):
        calls.append(uri)
        return httplib2.Response(
            {"status": "200"}
        ), b'{"access_token":"fresh","expires_in":3600}'

    monkeypatch.setattr(httplib2.Http, "request", request)
    other.Refresh()
    assert calls == [endpoint]
    assert other.client_config == {}


@pytest.mark.parametrize("client_file", ["malformed", "service", "other-user"])
def test_cached_login_ignores_unrelated_client_config(
    tmp_path, monkeypatch, client_file
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "user.json"
    cached = Credentials(
        None,
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri="https://cache-only.example.test/token",
    )
    path.write_text(cached.to_json())
    config = tmp_path / "client_secrets.json"
    if client_file == "malformed":
        config.write_text("{")
    elif client_file == "service":
        config.write_text('{"type":"service_account"}')
    else:
        config.write_text(
            json.dumps(
                {
                    "installed": {
                        "client_id": "other",
                        "client_secret": "other-secret",
                        "token_uri": "https://other.example.test/token",
                        "auth_uri": "https://other.example.test/auth",
                        "redirect_uris": ["http://localhost"],
                    }
                }
            )
        )
    auth = GoogleAuth(settings_file=None)
    auth.LoadCredentialsFile(path)
    assert auth.credentials.refresh_token == "refresh"
    assert auth.credentials.token_uri == TOKEN_URI
    assert auth.client_config == {}
    if client_file != "other-user":
        with pytest.raises(InvalidConfigError):
            auth.LoadClientConfigFile()


@pytest.mark.parametrize("expiry", [None, datetime(2099, 1, 1)])
def test_token_only_cache(tmp_path, expiry):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("token", expiry=expiry)
    path = tmp_path / "user.json"
    auth.SaveCredentialsFile(path)
    auth.LoadCredentialsFile(path)
    assert auth.credentials.valid
    assert auth.credentials.expiry == expiry


def test_noninteractive_refresh_handler(monkeypatch):
    monkeypatch.setenv("GDRIVE_NON_INTERACTIVE", "true")
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        None,
        refresh_handler=lambda request, scopes=None: (
            "brokered",
            datetime(2099, 1, 1),
        ),
    )
    auth.LocalWebserverAuth()
    assert auth.credentials.token == "brokered"
    assert auth.credentials.valid


def test_fsspec_upgrade_uses_new_cache(tmp_path, mocker):
    mocker.patch(
        "pydrive2.fs.spec._user_cache_dir", return_value=str(tmp_path)
    )
    legacy = json.dumps({"_class": "OAuth2Credentials", "access_token": "old"})
    old_path = tmp_path / "client" / "default.json"
    old_path.parent.mkdir()
    old_path.write_text(legacy)
    login = mocker.patch(
        "google_auth_oauthlib.flow.InstalledAppFlow.run_local_server",
        return_value=Credentials("new-token"),
    )
    for _ in range(2):
        fs = GDriveFileSystem(
            "root",
            client_id="client",
            client_secret="secret",
            skip_instance_cache=True,
        )
        assert fs.client.auth.credentials.token == "new-token"
    login.assert_called_once()
    assert (tmp_path / "v2" / "client" / "default.json").is_file()
    for source in (
        {"client_json": legacy},
        {"client_json_file_path": str(old_path)},
    ):
        with pytest.raises(GDriveAuthError, match="PyDrive2 1.x") as exc:
            GDriveFileSystem(
                "root",
                client_id="client",
                client_secret="secret",
                skip_instance_cache=True,
                **source,
            )
        assert isinstance(exc.value.__cause__, InvalidCredentialsError)
    assert old_path.read_text() == legacy


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACL")
def test_windows_cache_preserves_file_permissions(tmp_path, monkeypatch):
    import win32security as security

    path = tmp_path / "user.json"
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("first")
    auth.SaveCredentialsFile(path)
    flags = security.DACL_SECURITY_INFORMATION

    def dacl(filename):
        sd = security.GetFileSecurity(str(filename), flags)
        return security.ConvertSecurityDescriptorToStringSecurityDescriptor(
            sd, 1, flags
        )

    assert "(A;;FA;;;OW)" in dacl(path)
    # Add a distinct explicit grant so an always-owner-only replacement also fails.
    sd = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "D:P(A;;FA;;;OW)(A;;FR;;;SY)", 1
    )
    security.SetFileSecurity(str(path), flags, sd)
    original = dacl(path)
    replace = os.replace

    def check_staged_acl(src, dst):
        if dst == path:
            assert dacl(src) == original
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", check_staged_acl)
    auth.credentials = Credentials("updated")
    auth.SaveCredentialsFile(path)
    assert dacl(path) == original
    assert json.loads(path.read_text())["token"] == "updated"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file compression")
def test_windows_compressed_cache(tmp_path):
    from ctypes import byref, c_int, windll

    import win32api

    if win32api.GetVolumeInformation(tmp_path.anchor)[4] != "NTFS":
        pytest.skip("WOF compression requires NTFS")

    path = tmp_path / "user.json"
    path.write_bytes(b'{"token":"compressed"}' + b" " * 65536)
    subprocess.run(
        ["compact.exe", "/C", "/EXE:XPRESS4K", "/F", str(path)], check=True
    )
    backed = c_int()
    assert (
        windll.wofutil.WofIsExternalFile(
            str(path), byref(backed), None, None, None
        )
        == 0
    )
    assert backed.value
    auth = GoogleAuth(settings_file=None)
    auth.LoadCredentialsFile(path)
    assert auth.credentials.token == "compressed"


def _sign_in_with_default_token_cache(monkeypatch, mocker):
    monkeypatch.delenv("GDRIVE_NON_INTERACTIVE", raising=False)
    mocker.patch(
        "google_auth_oauthlib.flow.InstalledAppFlow.run_local_server",
        return_value=Credentials("token"),
    )
    GDriveFileSystem(
        "root",
        client_id="client",
        client_secret="secret",
        skip_instance_cache=True,
    )


XDG_PLATFORMS = pytest.mark.skipif(
    sys.platform in ("win32", "darwin"),
    reason="Windows and macOS do not read XDG_CACHE_HOME",
)
MACOS = pytest.mark.skipif(
    sys.platform != "darwin", reason="only macOS uses ~/Library/Caches"
)


@pytest.mark.parametrize(
    ("xdg_cache_home", "cache_folder"),
    [
        pytest.param("xdg", "xdg", marks=XDG_PLATFORMS, id="xdg-set"),
        pytest.param("", ".cache", marks=XDG_PLATFORMS, id="xdg-empty"),
        pytest.param("xdg", "Library/Caches", marks=MACOS, id="macos"),
    ],
)
def test_default_token_cache_is_in_the_user_cache_folder(
    tmp_path, monkeypatch, mocker, xdg_cache_home, cache_folder
):
    home = tmp_path / "home"
    working_folder = tmp_path / "work"
    working_folder.mkdir()
    monkeypatch.chdir(working_folder)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(
        "XDG_CACHE_HOME", xdg_cache_home and str(home / xdg_cache_home)
    )
    _sign_in_with_default_token_cache(monkeypatch, mocker)
    cache = home / cache_folder / "pydrive2fs"
    assert (cache / "v2" / "client" / "default.json").is_file()
    assert not list(working_folder.iterdir())


@pytest.mark.skipif(
    sys.platform != "win32", reason="only Windows asks the shell"
)
def test_default_token_cache_on_windows_uses_shell_local_appdata(
    tmp_path, monkeypatch, mocker
):
    from ctypes import windll

    def local_app_data(owner, folder, token, flags, buffer):
        assert folder == 28
        buffer.value = str(tmp_path)
        return 0

    mocker.patch.object(windll.shell32, "SHGetFolderPathW", local_app_data)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    _sign_in_with_default_token_cache(monkeypatch, mocker)
    (token,) = tmp_path.rglob("default.json")
    assert token.parts[-5:] == (
        "pydrive2fs",
        "Cache",
        "v2",
        "client",
        "default.json",
    )


@pytest.mark.skipif(
    sys.platform != "win32", reason="only Windows asks the shell"
)
def test_default_token_cache_on_windows_raises_when_the_shell_lookup_fails(
    tmp_path, monkeypatch, mocker
):
    from ctypes import windll

    file_not_found = -2147024894
    mocker.patch.object(
        windll.shell32, "SHGetFolderPathW", return_value=file_not_found
    )
    monkeypatch.chdir(tmp_path)
    with pytest.raises(OSError, match="Local AppData folder"):
        _sign_in_with_default_token_cache(monkeypatch, mocker)
    assert not list(tmp_path.iterdir())


def test_missing_default_settings_file_gives_the_default_settings(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    assert GoogleAuth().settings["client_config_backend"] == "file"


def test_empty_settings_file_gives_the_default_settings(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("")
    assert GoogleAuth(path).settings["client_config_backend"] == "file"


@pytest.mark.parametrize("contents", ["", "# local settings\n"])
def test_empty_local_test_settings_use_auth_defaults(
    tmp_path, monkeypatch, contents
):
    monkeypatch.setattr(test_util, "LOCAL_PATH", tmp_path)
    (tmp_path / "local.yaml").write_text(contents)

    assert test_util.auth_test_settings("local.yaml", tmp_path) == {}


@pytest.mark.parametrize(
    "field", ["client_json_file_path", "client_pkcs12_file_path"]
)
def test_local_service_key_is_relative_to_test_directory(
    tmp_path, monkeypatch, field
):
    monkeypatch.delenv(test_util.GDRIVE_USER_CREDENTIALS_DATA, raising=False)
    monkeypatch.setattr(test_util, "LOCAL_PATH", tmp_path)
    monkeypatch.setattr(test_util, "TESTS_ROOTDIR", tmp_path / "test")
    (tmp_path / "local.yaml").write_text(
        f"service_config:\n  {field}: credentials/key\n"
    )

    settings = test_util.auth_test_settings("local.yaml", tmp_path)
    assert (
        Path(settings["service_config"][field])
        == tmp_path / "test/credentials/key"
    )


def test_settings_file_passed_by_path_is_used(tmp_path):
    path = tmp_path / "custom.yaml"
    path.write_text("save_credentials: false\nget_refresh_token: true\n")
    assert GoogleAuth(path).settings["get_refresh_token"] is True


def test_explicit_settings_file_that_does_not_exist_raises_with_its_path(
    tmp_path,
):
    path = tmp_path / "typo.yaml"
    with pytest.raises(SettingsError, match="No such file") as error:
        GoogleAuth(path)
    assert str(path) in str(error.value)


def test_malformed_default_settings_file_raises_with_the_position(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    content = "client_config:\n  client_id: id\n bad_indent: 1\n"
    (tmp_path / "settings.yaml").write_text(content)
    with pytest.raises(SettingsError, match="(?s)settings.yaml.*line 3"):
        GoogleAuth()


def test_default_settings_file_that_cannot_be_read_raises(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "settings.yaml").mkdir()
    with pytest.raises(SettingsError, match="Cannot read settings file"):
        GoogleAuth()


@pytest.mark.parametrize("content", ["- save_credentials\n", "text\n", "42\n"])
def test_settings_file_that_is_not_a_mapping_raises_with_its_path(
    tmp_path, content
):
    path = tmp_path / "settings.yaml"
    path.write_text(content)
    with pytest.raises(SettingsError, match="mapping") as error:
        GoogleAuth(path)
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    "settings_file",
    ["settings.yaml", Path("settings.yaml"), "./settings.yaml"],
    ids=["name", "path-object", "relative-path"],
)
def test_default_settings_name_passed_explicitly_must_exist(
    tmp_path, monkeypatch, settings_file
):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SettingsError, match="No such file"):
        GoogleAuth(settings_file)


def test_dangling_default_settings_link_raises(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    try:
        (tmp_path / "settings.yaml").symlink_to(tmp_path / "missing.yaml")
    except OSError:
        pytest.skip("Symlinks unavailable")
    with pytest.raises(SettingsError, match="settings.yaml"):
        GoogleAuth()


@pytest.mark.parametrize(
    "line",
    ["client_secret: !secret-value x", 'client_secret: !!int "secret-value"'],
    ids=["unknown-tag", "failed-conversion"],
)
def test_settings_file_error_does_not_quote_the_file(tmp_path, line):
    path = tmp_path / "settings.yaml"
    path.write_text(f"client_config:\n  {line}\n")
    with pytest.raises(SettingsError, match="invalid YAML") as error:
        GoogleAuth(path)
    assert str(path) in str(error.value)
    shown = "".join(traceback.format_exception(error.value))
    assert "secret-value" not in shown


def test_settings_file_with_an_invalid_date_raises_with_its_path(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_text("client_config_file: 2026-02-31\n")
    with pytest.raises(SettingsError, match="invalid YAML") as error:
        GoogleAuth(path)
    assert str(path) in str(error.value)


def test_settings_file_with_invalid_bytes_raises_with_its_path(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_bytes(b"client_config_file: \xff\xfe.json\n")
    with pytest.raises(SettingsError, match="invalid YAML") as error:
        GoogleAuth(path)
    assert str(path) in str(error.value)


def test_settings_file_in_utf16_is_read(tmp_path):
    path = tmp_path / "settings.yaml"
    path.write_bytes("get_refresh_token: true\n".encode("utf-16"))
    assert GoogleAuth(path).settings["get_refresh_token"] is True


CLIENT_SETTINGS = {
    "client_config_backend": "settings",
    "client_config": {"client_id": "id", "client_secret": "secret"},
}


def test_requests_time_out_after_60_seconds_by_default():
    assert GoogleAuth(settings_file=None).Get_Http_Object().timeout == 60


def test_http_timeout_none_waits_without_a_limit():
    auth = GoogleAuth(settings_file=None, http_timeout=None)
    assert auth.Get_Http_Object().timeout is None


def test_filesystem_passes_http_timeout_to_a_user_login():
    fs = fsspec.filesystem(
        "gdrive",
        client_id="id",
        client_secret="secret",
        client_json=Credentials("token").to_json(),
        http_timeout=7,
        skip_instance_cache=True,
    )
    assert fs.client.auth.Get_Http_Object().timeout == 7


def test_filesystem_passes_http_timeout_to_a_service_account(
    service_info, monkeypatch
):
    timeouts = []

    def request(self, uri, *args, **kwargs):
        timeouts.append(self.timeout)
        token = {"access_token": "token", "expires_in": 3600}
        return httplib2.Response({"status": "200"}), json.dumps(token).encode()

    monkeypatch.setattr(httplib2.Http, "request", request)
    fs = fsspec.filesystem(
        "gdrive",
        use_service_account=True,
        client_json=json.dumps(service_info),
        http_timeout=7,
        skip_instance_cache=True,
    )
    assert timeouts == [7]
    assert fs.client.auth.Get_Http_Object().timeout == 7


def test_login_that_gets_no_callback_names_the_address_it_listened_on(
    mocker, monkeypatch
):
    monkeypatch.delenv("GDRIVE_NON_INTERACTIVE", raising=False)
    auth = GoogleAuth(settings=dict(CLIENT_SETTINGS))
    address = None

    def connect_without_a_request(url, **kwargs):
        nonlocal address
        address = parse_qs(urlparse(url).query)["redirect_uri"][0]
        callback = urlparse(address)
        socket.create_connection((callback.hostname, callback.port), 5).close()
        return True

    monkeypatch.setattr(
        webbrowser,
        "get",
        lambda *args: mocker.Mock(open=connect_without_a_request),
    )
    with pytest.raises(AuthenticationError) as error:
        auth.LocalWebserverAuth(host_name="127.0.0.1", port_numbers=[0])
    assert urlparse(address).port
    assert f"No sign-in response reached {address}." in str(error.value)


def test_authenticate_prints_nothing(mocker, capsys):
    auth = GoogleAuth(settings=dict(CLIENT_SETTINGS))
    auth.GetFlow()
    mocker.patch.object(auth.flow, "fetch_token")
    auth.flow.oauth2session.token = {
        "access_token": "token",
        "expires_at": 4102444800,
    }
    auth.Authenticate("code")
    assert auth.credentials.token == "token"
    assert capsys.readouterr().out == ""


def _clear_ca_env(monkeypatch):
    for name in ("HTTPLIB2_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)


def _make_refresh_credentials(kind, service_info, expiry):
    if kind == "service":
        creds = service_account.Credentials.from_service_account_info(
            service_info, scopes=["https://www.googleapis.com/auth/drive"]
        )
        creds.token = "old"
        creds.expiry = expiry
        return creds
    return Credentials(
        "old",
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
        expiry=expiry,
    )


def test_download_session_closes_replaced_session_on_credential_change(mocker):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("first")
    first = auth._download_session()
    shared_refresh = first._auth_request.func.session
    close_first = mocker.spy(first, "close")
    close_refresh = mocker.spy(shared_refresh, "close")

    auth.credentials = Credentials("second")
    second = auth._download_session()

    assert second is not first
    assert close_first.call_count == 1
    assert close_refresh.call_count == 0
    assert second._auth_request.func.session is shared_refresh

    # Garbage-collecting replaced or exited-thread sessions must not close the
    # shared refresh session owned by GoogleAuth.
    del first, close_first
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(auth._download_session).result()
    gc.collect()
    assert close_refresh.call_count == 0
    auth.close()
    assert close_refresh.call_count == 1


def test_google_auth_close_closes_sessions_refresh_session_and_http(mocker):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("token")
    auth.Authorize()
    main_session = auth._download_session()
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker_session = pool.submit(auth._download_session).result()
    http_obj = auth.Get_Http_Object()
    refresh_session = auth._refresh_session
    assert refresh_session is not None

    close_main = mocker.spy(main_session, "close")
    close_worker = mocker.spy(worker_session, "close")
    close_refresh = mocker.spy(refresh_session, "close")
    close_http_obj = mocker.spy(http_obj, "close")
    close_auth_http = mocker.spy(auth.http, "close")

    auth.close()
    auth.close()

    assert close_main.call_count == 1
    assert close_worker.call_count == 1
    assert close_refresh.call_count == 1
    assert close_http_obj.call_count == 1
    assert close_auth_http.call_count == 2
    assert auth._refresh_session is None

    reopened = auth._download_session()
    assert reopened is not main_session
    assert reopened._auth_request.func.session is not refresh_session
    auth.close()


def test_load_auth_and_worker_transports_recreate_without_double_close(mocker):
    class _Caller:
        def __init__(self, auth):
            self.auth = auth
            self.http = None

        @LoadAuth
        def fetch(self):
            return self.http

    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("first", expiry=datetime(2099, 1, 1))
    auth.Authorize()
    caller = _Caller(auth)

    # Credential change replaces and closes the thread-local HTTP object.
    first_http = caller.fetch()
    close_first_http = mocker.spy(first_http, "close")
    auth.credentials = Credentials("second", expiry=datetime(2099, 1, 1))
    auth.Authorize()
    second_http = caller.fetch()
    assert second_http is not first_http
    assert close_first_http.call_count == 1

    # On a long-lived worker thread, auth.close() marks cached transports closed
    # so the worker recreates them without closing the old ones a second time.
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker_http = pool.submit(caller.fetch).result()
        worker_session = pool.submit(auth._download_session).result()
        close_worker_http = mocker.spy(worker_http, "close")
        close_worker_session = mocker.spy(worker_session, "close")

        auth.close()
        assert close_worker_http.call_count == 1
        assert close_worker_session.call_count == 1

        reopened_http = pool.submit(caller.fetch).result()
        reopened_session = pool.submit(auth._download_session).result()

    assert reopened_http is not worker_http
    assert reopened_session is not worker_session
    assert close_worker_http.call_count == 1
    assert close_worker_session.call_count == 1
    auth.close()


def test_filesystem_close_closes_only_owned_auth(
    mocker, service_info, token_endpoint
):
    owned_user = GDriveFileSystem(
        "root",
        client_id="id",
        client_secret="secret",
        client_json=Credentials("token").to_json(),
        skip_instance_cache=True,
    )
    close_owned_user = mocker.spy(owned_user.client.auth, "close")
    owned_user.close()
    assert close_owned_user.call_count == 1

    owned_service = GDriveFileSystem(
        "root",
        use_service_account=True,
        client_json=json.dumps(service_info),
        skip_instance_cache=True,
    )
    close_owned_service = mocker.spy(owned_service.client.auth, "close")
    owned_service.close()
    assert close_owned_service.call_count == 1

    external_auth = GoogleAuth(settings_file=None)
    external_auth.credentials = Credentials("token")
    close_external = mocker.spy(external_auth, "close")
    borrowed = GDriveFileSystem(
        "root", google_auth=external_auth, skip_instance_cache=True
    )
    borrowed.close()
    assert close_external.call_count == 0
    external_auth.close()


def test_download_sessions_share_refresh_session_and_rebuild_on_config_change(
    monkeypatch, mocker, tmp_path
):
    _clear_ca_env(monkeypatch)
    auth = GoogleAuth(settings_file=None, http_timeout=30)
    auth.credentials = Credentials("token")
    barrier = Barrier(3)

    def get_session():
        session = auth._download_session()
        barrier.wait(timeout=5)
        return session

    with ThreadPoolExecutor(max_workers=3) as pool:
        sessions = list(pool.map(lambda _: get_session(), range(3)))

    assert len({id(s) for s in sessions}) == 3
    refresh_sessions = {s._auth_request.func.session for s in sessions}
    assert len(refresh_sessions) == 1
    first_refresh = next(iter(refresh_sessions))
    close_first_refresh = mocker.spy(first_refresh, "close")

    # Changing http_timeout rebuilds and closes the old shared refresh session.
    auth.http_timeout = 12
    after_timeout = auth._download_session()
    second_refresh = after_timeout._auth_request.func.session
    assert second_refresh is not first_refresh
    assert close_first_refresh.call_count == 1
    assert second_refresh.get_adapter("https://").max_retries.total == 3

    # Changing CA bundle also rebuilds and closes the previous refresh session.
    close_second_refresh = mocker.spy(second_refresh, "close")
    bundle = tmp_path / "ca.pem"
    bundle.write_text("dummy")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    after_bundle = auth._download_session()
    third_refresh = after_bundle._auth_request.func.session
    assert third_refresh is not second_refresh
    assert close_second_refresh.call_count == 1
    assert after_bundle.verify == str(bundle)
    assert after_bundle._auth_request.keywords["verify"] == str(bundle)
    auth.close()


class _MockRefreshAdapter(requests.adapters.BaseAdapter):
    def __init__(self, handler):
        super().__init__()
        self.handler = handler

    def send(self, request, **kwargs):
        status, body = self.handler(request)
        resp = requests.Response()
        resp.status_code = status
        resp._content = body
        resp.url = request.url
        resp.request = request
        return resp

    def close(self):
        pass


@pytest.mark.parametrize("transport", ["download_session", "authorized_http"])
@pytest.mark.parametrize("trigger", ["expired", "401"])
@pytest.mark.parametrize("kind", ["user", "service"])
def test_concurrent_transport_refresh_is_serialized_under_refresh_lock(
    service_info, monkeypatch, transport, trigger, kind
):
    _clear_ca_env(monkeypatch)
    auth = GoogleAuth(settings_file=None)
    expiry = (
        datetime(2000, 1, 1) if trigger == "expired" else datetime(2099, 1, 1)
    )
    auth.credentials = _make_refresh_credentials(kind, service_info, expiry)

    workers = 4
    start_barrier = Barrier(workers)
    unauthorized_barrier = Barrier(workers)
    state_lock = Lock()
    state = {"in_flight": 0}
    in_flight_peaks = []

    def exchange_token():
        with state_lock:
            state["in_flight"] += 1
            in_flight_peaks.append(state["in_flight"])
        time.sleep(0.05)
        with state_lock:
            state["in_flight"] -= 1
        return 200, json.dumps(
            {"access_token": "fresh", "expires_in": 3600}
        ).encode()

    def handle_resource(auth_header):
        if auth_header == "Bearer old":
            unauthorized_barrier.wait(timeout=5)
            return 401, b"unauthorized"
        assert auth_header == "Bearer fresh"
        return 200, b"ok"

    if transport == "download_session":
        auth._download_session()._auth_request.func.session.mount(
            "https://", _MockRefreshAdapter(lambda _req: exchange_token())
        )
        download_adapter = _MockRefreshAdapter(
            lambda req: handle_resource(req.headers.get("authorization"))
        )

        def run(_):
            session = auth._download_session()
            session.mount("https://", download_adapter)
            start_barrier.wait(timeout=5)
            resp = session.get("https://example.test/file")
            return resp.status_code, resp.content
    else:

        def fake_http_request(self, uri, method="GET", headers=None, **kwargs):
            if uri == TOKEN_URI:
                status, payload = exchange_token()
                return httplib2.Response({"status": str(status)}), payload
            status, payload = handle_resource(
                (headers or {}).get("authorization")
            )
            return httplib2.Response({"status": str(status)}), payload

        monkeypatch.setattr(httplib2.Http, "request", fake_http_request)

        def run(_):
            http = auth.Get_Http_Object()
            start_barrier.wait(timeout=5)
            resp, content = http.request("https://example.test/drive")
            return resp.status, content

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run, range(workers)))

    assert results == [(200, b"ok")] * workers
    assert max(in_flight_peaks) == 1
    assert len(in_flight_peaks) == 1
    auth.close()


@pytest.mark.parametrize(
    (
        "before_costs",
        "download_costs",
        "refresh_cost",
        "max_allowed_time",
        "expected_requests",
        "expected_refreshes",
        "expected_closed",
        "should_timeout",
    ),
    [
        pytest.param(
            [5.0],
            [],
            0.0,
            5.0,
            0,
            0,
            [],
            True,
            id="expires-during-before-request",
        ),
        pytest.param(
            [2.0],
            [3.0],
            0.0,
            5.0,
            1,
            0,
            [401],
            True,
            id="expires-during-initial-request",
        ),
        pytest.param(
            [1.0],
            [2.0],
            2.0,
            5.0,
            1,
            1,
            [401],
            True,
            id="expires-during-401-refresh",
        ),
        pytest.param(
            [1.0, 0.5],
            [1.5, 1.0],
            1.0,
            5.0,
            2,
            1,
            [401, 200],
            True,
            id="expires-during-retry-after-401",
        ),
        pytest.param(
            [1.0, 0.5],
            [1.5, 1.0],
            1.0,
            5.5,
            2,
            1,
            [401],
            False,
            id="succeeds-within-budget-across-401-retry",
        ),
    ],
)
def test_download_session_enforces_max_allowed_time_across_steps(
    monkeypatch,
    before_costs,
    download_costs,
    refresh_cost,
    max_allowed_time,
    expected_requests,
    expected_refreshes,
    expected_closed,
    should_timeout,
):
    _clear_ca_env(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(
        "google.auth.transport.requests.time",
        SimpleNamespace(time=lambda: now[0]),
    )

    auth = GoogleAuth(settings_file=None)
    creds = Credentials(
        "old",
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
        expiry=datetime(2099, 1, 1),
    )
    orig_before_request = creds.before_request
    remaining_before = list(before_costs)

    def timed_before_request(request, method, url, headers):
        now[0] += remaining_before.pop(0)
        return orig_before_request(request, method, url, headers)

    monkeypatch.setattr(creds, "before_request", timed_before_request)
    auth.credentials = creds

    refresh_calls = []
    download_calls = []
    closed_statuses = []
    remaining_downloads = list(download_costs)

    def handle_token(request):
        refresh_calls.append(request.url)
        now[0] += refresh_cost
        payload = json.dumps(
            {"access_token": "fresh", "expires_in": 3600}
        ).encode()
        return 200, payload

    def handle_download(request):
        download_calls.append(request.headers.get("authorization"))
        now[0] += remaining_downloads.pop(0)
        if request.headers.get("authorization") == "Bearer old":
            return 401, b"unauthorized"
        return 200, b"ok"

    class _TrackingResponseAdapter(_MockRefreshAdapter):
        def send(self, request, **kwargs):
            resp = super().send(request, **kwargs)
            orig_close = resp.close

            def tracked_close():
                closed_statuses.append(resp.status_code)
                orig_close()

            resp.close = tracked_close
            return resp

    session = auth._download_session()
    session._auth_request.func.session.mount(
        "https://", _MockRefreshAdapter(handle_token)
    )
    session.mount("https://", _TrackingResponseAdapter(handle_download))

    if should_timeout:
        with pytest.raises(requests.exceptions.Timeout):
            session.get(
                "https://example.test/file", max_allowed_time=max_allowed_time
            )
    else:
        resp = session.get(
            "https://example.test/file", max_allowed_time=max_allowed_time
        )
        assert resp.status_code == 200
        assert resp.content == b"ok"

    assert len(download_calls) == expected_requests
    assert len(refresh_calls) == expected_refreshes
    assert closed_statuses == expected_closed
    auth.close()


def test_concurrent_mixed_transport_401_refreshes_once_with_token_rotation(
    monkeypatch,
):
    _clear_ca_env(monkeypatch)
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        "old",
        refresh_token="refresh-1",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
        expiry=datetime(2099, 1, 1),
    )

    start_barrier = Barrier(2)
    unauthorized_barrier = Barrier(2)
    state_lock = Lock()
    state = {"refresh_token": "refresh-1", "in_flight": 0}
    in_flight_peaks = []
    refresh_exchanges = []

    def exchange_token(body):
        raw = body.decode("utf-8") if isinstance(body, bytes) else (body or "")
        submitted = parse_qs(raw).get("refresh_token", [None])[0]
        with state_lock:
            state["in_flight"] += 1
            in_flight_peaks.append(state["in_flight"])
            refresh_exchanges.append(submitted)
            valid = submitted == state["refresh_token"]
            if valid:
                state["refresh_token"] = "refresh-2"
        time.sleep(0.05)
        with state_lock:
            state["in_flight"] -= 1
        if not valid:
            return 400, json.dumps({"error": "invalid_grant"}).encode()
        payload = json.dumps(
            {
                "access_token": "fresh",
                "refresh_token": "refresh-2",
                "expires_in": 3600,
            }
        ).encode()
        return 200, payload

    def handle_token_request(request):
        return exchange_token(request.body)

    def handle_download(request):
        auth_header = request.headers.get("authorization")
        if auth_header == "Bearer old":
            unauthorized_barrier.wait(timeout=5)
            return 401, b"unauthorized"
        assert auth_header == "Bearer fresh"
        return 200, b"payload"

    def fake_http_request(
        self, uri, method="GET", body=None, headers=None, **kwargs
    ):
        if uri == TOKEN_URI:
            status, payload = exchange_token(body)
            return httplib2.Response({"status": str(status)}), payload
        lowered = {k.lower(): v for k, v in (headers or {}).items()}
        auth_header = lowered.get("authorization")
        if auth_header == "Bearer old":
            unauthorized_barrier.wait(timeout=5)
            return httplib2.Response({"status": "401"}), b"unauthorized"
        assert auth_header == "Bearer fresh"
        return httplib2.Response({"status": "200"}), b'{"id": "meta"}'

    monkeypatch.setattr(httplib2.Http, "request", fake_http_request)
    auth._download_session()._auth_request.func.session.mount(
        "https://", _MockRefreshAdapter(handle_token_request)
    )
    download_adapter = _MockRefreshAdapter(handle_download)

    def run_metadata():
        http = auth.Get_Http_Object()
        start_barrier.wait(timeout=5)
        resp, content = http.request(
            "https://example.test/drive/v3/files/meta"
        )
        return resp.status, content

    def run_download():
        session = auth._download_session()
        session.mount("https://", download_adapter)
        start_barrier.wait(timeout=5)
        resp = session.get(
            "https://example.test/drive/v3/files/meta?alt=media"
        )
        return resp.status_code, resp.content

    with ThreadPoolExecutor(max_workers=2) as pool:
        metadata_future = pool.submit(run_metadata)
        download_future = pool.submit(run_download)
        metadata_result = metadata_future.result()
        download_result = download_future.result()

    assert metadata_result == (200, b'{"id": "meta"}')
    assert download_result == (200, b"payload")
    assert refresh_exchanges == ["refresh-1"]
    assert max(in_flight_peaks) == 1
    assert auth.credentials.token == "fresh"
    assert auth.credentials.refresh_token == "refresh-2"
    auth.close()
