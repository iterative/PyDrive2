import copy
import errno
import json
import os
import pickle
import socket
import subprocess
import sys
import traceback
import uuid
import webbrowser
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier, BrokenBarrierError, Event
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
from oauthlib import oauth2

from pydrive2._credentials import CredentialStore
from pydrive2.auth import (
    AuthenticationError,
    AuthenticationRejected,
    GoogleAuth,
    InvalidCredentialsError,
    RefreshError,
)
from pydrive2.drive import GoogleDrive
from pydrive2.fs import GDriveFileSystem
from pydrive2.fs.spec import GDriveAuthError
from pydrive2.settings import (
    InvalidConfigError,
    SettingsError,
    ValidateSettings,
)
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
            "save_credentials_file": path,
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


def _assert_authorized(auth):
    assert auth.service is not None
    assert isinstance(auth.http, AuthorizedHttp)
    assert auth.http.credentials is auth.credentials


@pytest.mark.parametrize(
    "login", [GoogleAuth.LocalWebserverAuth, GoogleAuth.CommandLineAuth]
)
def test_refresh_only_credentials_round_trip(login, tmp_path, token_endpoint):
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
    login(other)
    assert other.credentials.valid
    _assert_authorized(other)
    assert json.loads(path.read_text())["token"] == "fresh"
    assert len(token_endpoint) == 1

    service = other.service
    other.credentials.expiry = datetime(2000, 1, 1)
    login(other)
    assert other.service is service
    assert len(token_endpoint) == 2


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


def _assert_no_payload(error):
    assert "secret-value" not in "".join(traceback.format_exception(error))
    while error is not None:
        # Even a suppressed context can retain the original response.
        assert (
            error.__context__ is None or error.__context__ is error.__cause__
        )
        assert "secret-value" not in repr((error, error.args, vars(error)))
        error = error.__cause__


@pytest.mark.parametrize(
    ("status", "payload", "message"),
    [
        (
            "400",
            {
                "error": "invalid_grant",
                "error_description": "secret-value",
                "refresh_token": "secret-value",
            },
            "Access token refresh failed: (invalid_grant)",
        ),
        (
            "400",
            {"error": "invalid_client", "id_token": "secret-value"},
            "Access token refresh failed: (invalid_client)",
        ),
        ("200", {"id_token": "secret-value"}, "Access token refresh failed."),
        ("400", {"message": "secret-value"}, "Access token refresh failed."),
        ("400", {"error": "secret-value"}, "Access token refresh failed."),
    ],
)
def test_refresh_reports_only_known_oauth_errors(
    monkeypatch, status, payload, message
):
    def request(http, uri, method="GET", body=None, **kwargs):
        return httplib2.Response({"status": status}), json.dumps(
            payload
        ).encode()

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
    assert isinstance(error.value.__cause__, GoogleRefreshError)
    _assert_no_payload(error.value)


def test_http_and_download_refresh_errors_scrub_raw_token_payloads(
    monkeypatch, mocker
):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        "old",
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
        expiry=datetime(2099, 1, 1),
    )

    http = auth.Get_Http_Object()

    def http_request(uri, method="GET", **kwargs):
        if uri == TOKEN_URI:
            payload = {
                "error": "invalid_grant",
                "error_description": "Token has been revoked.",
                "refresh_token": "secret-value",
            }
            return httplib2.Response({"status": "400"}), json.dumps(
                payload
            ).encode()
        return httplib2.Response({"status": "401"}), b"{}"

    monkeypatch.setattr(http.http, "request", http_request)
    with pytest.raises(RefreshError) as http_error:
        http.request("https://example.test/drive")
    assert http.credentials is auth.credentials
    assert http_error.value.__cause__.retryable is False
    _assert_no_payload(http_error.value)

    with auth._download_session() as session:
        mocker.patch.object(
            auth.credentials,
            "before_request",
            side_effect=GoogleRefreshError(
                "raw token response: secret-value",
                {"error": "invalid_grant", "id_token": "secret-value"},
                retryable=True,
            ),
        )
        with pytest.raises(RefreshError) as download_error:
            session.get("https://example.test/file")
        assert session.credentials is auth.credentials
    assert download_error.value.__cause__.retryable is True
    _assert_no_payload(download_error.value)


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
    assert str(error.value) == "Access token refresh failed: (invalid_client)"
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
    assert str(error.value) == "Access token refresh failed: (invalid_client)"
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
    assert str(error.value) == "Access token refresh failed: (invalid_grant)"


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
    authorize = mocker.spy(auth, "Authorize")
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(auth.LocalWebserverAuth) for _ in range(2)]
        for call in calls:
            call.result()

    assert len(token_endpoint) == 1
    assert json.loads(saved["user"])["token"] == "fresh"
    assert authorize.call_count == 1
    _assert_authorized(auth)


@pytest.mark.parametrize("command_line", [False, True])
def test_login_discards_scope_warning_with_tokens(mocker, command_line):
    auth = GoogleAuth(settings_file=None)
    auth.flow = mocker.Mock()
    warning = Warning("Scope has changed")
    warning.token = {"access_token": "secret-value"}
    auth.flow.run_local_server.side_effect = warning
    with pytest.raises(
        AuthenticationError, match="OAuth2 authorization failed"
    ) as error:
        if command_line:
            auth.CommandLineAuth()
        else:
            auth.LocalWebserverAuth(launch_browser=False)
    _assert_no_payload(error.value)


@pytest.mark.parametrize(
    ("failure", "expected", "message"),
    [
        (
            oauth2.OAuth2Error,
            AuthenticationError,
            "OAuth2 authorization failed",
        ),
        (
            oauth2.AccessDeniedError,
            AuthenticationRejected,
            "User rejected authentication",
        ),
    ],
)
def test_browser_login_discards_oauth_details(
    mocker, failure, expected, message
):
    auth = GoogleAuth(settings_file=None)
    auth.flow = mocker.Mock()
    auth.flow.run_local_server.side_effect = failure(
        description="secret-value"
    )
    with pytest.raises(expected, match=message) as error:
        auth.LocalWebserverAuth(launch_browser=False)
    _assert_no_payload(error.value)


@pytest.mark.parametrize(
    ("status_code", "payload"),
    [
        (
            200,
            {
                "access_token": "secret-value",
                "refresh_token": "secret-value",
                "id_token": "secret-value",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "https://www.googleapis.com/auth/drive.readonly",
            },
        ),
        (400, {"error": "invalid_grant", "error_description": "secret-value"}),
    ],
)
def test_code_exchange_discards_token_response(
    monkeypatch, status_code, payload
):
    monkeypatch.delenv("OAUTHLIB_RELAX_TOKEN_SCOPE", raising=False)
    flow_auth = GoogleAuth(settings=dict(CLIENT_SETTINGS))

    def token_response(session, request, **kwargs):
        response = requests.Response()
        response.request = request
        response.status_code = status_code
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", token_response)
    with pytest.raises(AuthenticationError) as raised:
        flow_auth.Authenticate("code")

    assert str(raised.value) == "OAuth2 code exchange failed"
    _assert_no_payload(raised.value)


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b'{"token": "secret-value",', "line 1 column"),
        (b'{"token": "secret-value"\xff', "invalid UTF-8"),
    ],
)
def test_credential_file_errors_omit_the_input(tmp_path, content, reason):
    path = tmp_path / "bad.json"
    path.write_bytes(content)
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(InvalidCredentialsError, match=reason) as user:
        auth.LoadCredentialsFile(path)
    with pytest.raises(InvalidConfigError, match=reason) as client:
        auth.LoadClientConfigFile(path)
    service_auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": {"client_json_file_path": str(path)},
        }
    )
    with pytest.raises(InvalidConfigError, match=reason) as service:
        service_auth.ServiceAuth()
    for error in (user, client, service):
        assert str(path) in str(error.value)
        _assert_no_payload(error.value)


def test_service_account_discards_invalid_key_details():
    auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": {
                "client_json_dict": {
                    "type": "service_account",
                    "client_email": EMAIL,
                    "private_key": ["secret-value"],
                }
            },
        }
    )
    with pytest.raises(
        InvalidConfigError,
        match="Invalid service account key in client_json_dict",
    ) as error:
        auth.ServiceAuth()
    _assert_no_payload(error.value)


@pytest.mark.parametrize(
    ("service", "payload", "expected"),
    [
        (True, '{"private_key":"secret-value",', InvalidConfigError),
        (
            True,
            json.dumps(
                {
                    "type": "service_account",
                    "client_email": EMAIL,
                    "private_key": ["secret-value"],
                }
            ),
            InvalidConfigError,
        ),
        (False, '{"token":"secret-value",', InvalidCredentialsError),
        (
            False,
            '{"token":"tok","expiry":"secret-value"}',
            InvalidCredentialsError,
        ),
    ],
)
def test_filesystem_omits_invalid_client_json(service, payload, expected):
    options = {} if service else {"client_id": "id", "client_secret": "secret"}
    with pytest.raises(GDriveAuthError, match="in client_json") as error:
        GDriveFileSystem(
            "root",
            use_service_account=service,
            client_json=payload,
            skip_instance_cache=True,
            **options,
        )
    assert isinstance(error.value.__cause__, expected)
    _assert_no_payload(error.value)


def test_saved_credentials_discard_sdk_error_text(tmp_path, mocker):
    path = tmp_path / "credentials.json"
    path.write_text('{"token":"tok"}')
    mocker.patch.object(
        Credentials,
        "from_authorized_user_info",
        side_effect=ValueError("they contain secret-value"),
    )
    with pytest.raises(
        InvalidCredentialsError, match="invalid credential data"
    ) as error:
        GoogleAuth(settings_file=None).LoadCredentialsFile(path)
    _assert_no_payload(error.value)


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
        config[source] = keyfile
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
    refresh_err = error.value.__cause__
    assert isinstance(refresh_err, RefreshError)
    assert isinstance(refresh_err.__cause__, GoogleRefreshError)
    _assert_no_payload(error.value)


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
    "settings",
    [
        pytest.param({}, id="default-settings"),
        pytest.param(
            {"client_config_backend": "service", "service_config": {}},
            id="empty-service-config",
        ),
    ],
)
def test_service_auth_without_a_usable_service_config_names_the_setting(
    settings,
):
    auth = GoogleAuth(settings=settings)
    with pytest.raises(InvalidConfigError, match="'service_config' setting"):
        auth.ServiceAuth()


@pytest.mark.parametrize("service_config", ["key.json", []])
def test_service_auth_rechecks_mutated_service_config(service_config):
    auth = GoogleAuth(settings_file=None)
    auth.settings["service_config"] = service_config
    with pytest.raises(
        InvalidConfigError, match="'service_config' setting must be a mapping"
    ):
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


@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM, errno.EROFS])
def test_read_only_and_missing_cache(tmp_path, mocker, code):
    path = tmp_path / "user.json"
    store = CredentialStore(path)
    acquire = mocker.patch.object(
        store.lock, "acquire", side_effect=OSError(code, "read only")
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
        settings["client_config_file"] = client_file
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
@pytest.mark.parametrize(
    "login", [GoogleAuth.LocalWebserverAuth, GoogleAuth.CommandLineAuth]
)
def test_token_only_cache(tmp_path, expiry, login):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("token", expiry=expiry)
    path = tmp_path / "user.json"
    auth.SaveCredentialsFile(path)
    auth.LoadCredentialsFile(path)
    assert auth.credentials.valid
    assert auth.credentials.expiry == expiry

    login(auth)
    _assert_authorized(auth)
    service = auth.service
    login(auth)
    assert auth.service is service


@pytest.mark.parametrize(
    "login", [GoogleAuth.LocalWebserverAuth, GoogleAuth.CommandLineAuth]
)
def test_noninteractive_refresh_handler(monkeypatch, login):
    monkeypatch.setenv("GDRIVE_NON_INTERACTIVE", "true")
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        None,
        refresh_handler=lambda request, scopes=None: (
            "brokered",
            datetime(2099, 1, 1),
        ),
    )
    login(auth)
    assert auth.credentials.token == "brokered"
    assert auth.credentials.valid
    _assert_authorized(auth)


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


def test_settings_file_is_streamed_from_the_given_path(tmp_path, mocker):
    import yaml

    load = mocker.spy(yaml, "load")
    path = tmp_path / "custom.yaml"
    path.write_text("save_credentials: false\nget_refresh_token: true\n")
    auth = GoogleAuth(path)
    assert auth.settings["get_refresh_token"] is True
    assert auth.settings["client_config_file"] == "client_secrets.json"
    (stream,) = load.call_args.args
    assert stream.name == str(path)
    assert stream.closed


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
    assert error.value.__context__ is None
    assert str(path) in str(error.value)
    _assert_no_payload(error.value)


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


@pytest.mark.parametrize(
    "extra", [{}, {"client_config": None}, {"client_config": {}}]
)
def test_partial_settings_can_refresh_a_cached_login(
    extra, tmp_path, monkeypatch, token_endpoint
):
    monkeypatch.chdir(tmp_path)
    auth = GoogleAuth(settings={"get_refresh_token": True, **extra})
    assert auth.settings["client_config_backend"] == "file"
    assert auth.settings["client_config_file"] == "client_secrets.json"
    assert auth.settings["save_credentials"] is False
    assert auth.settings["oauth_scope"] == [DRIVE_SCOPE]

    path = tmp_path / "user.json"
    path.write_text(
        Credentials(
            None,
            refresh_token="refresh",
            client_id="id",
            client_secret="secret",
            token_uri=TOKEN_URI,
        ).to_json()
    )
    auth.LoadCredentialsFile(path)
    auth.Refresh()
    assert auth.credentials.token == "fresh"
    assert len(token_endpoint) == 1


@pytest.mark.parametrize(
    ("settings", "field"),
    [
        ({"get_refresh_token": "false"}, "get_refresh_token"),
        ({"service_config": "key.json"}, "service_config"),
        ({"service_config": []}, "service_config"),
        (
            {"service_config": {"client_json_file_path": 123}},
            "client_json_file_path",
        ),
        ({"service_config": {"client_json_dict": "key"}}, "client_json_dict"),
        ({"client_config": "invalid"}, "client_config"),
        ({"client_config": {"client_id": 123}}, "client_id"),
        ({"save_credentials_file": 123}, "save_credentials_file"),
        ({"save_credentials_dict": "invalid"}, "save_credentials_dict"),
        ({"save_credentials_key": 123}, "save_credentials_key"),
    ],
)
def test_optional_settings_reject_wrong_types(settings, field):
    with pytest.raises(InvalidConfigError, match=field):
        GoogleAuth(settings=settings)


def test_optional_settings_preserve_none():
    service_config = dict.fromkeys(
        ["client_user_email", "client_json", "client_json_file_path"]
    )
    auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": service_config.copy(),
            "get_refresh_token": None,
        }
    )
    assert auth.settings["service_config"] == service_config
    assert auth.settings["get_refresh_token"] is None


@pytest.mark.parametrize(
    ("settings", "field"),
    [
        ({"client_config_backend": "unknown"}, "client_config_backend"),
        ({"client_config_backend": ""}, "client_config_backend"),
        ({"save_credentials_backend": "unknown"}, "save_credentials_backend"),
        (
            {"save_credentials": True, "save_credentials_backend": "unknown"},
            "save_credentials_backend",
        ),
    ],
)
def test_settings_reject_unknown_backends(settings, field):
    with pytest.raises(InvalidConfigError, match=f"Unknown {field}"):
        GoogleAuth(settings=settings)


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"save_credentials_backend": "file"},
        {"save_credentials_backend": "file", "save_credentials": True},
    ],
)
def test_empty_credentials_filename_is_invalid(extra):
    with pytest.raises(
        InvalidConfigError, match="save_credentials_file cannot be empty"
    ):
        GoogleAuth(settings={"save_credentials_file": "", **extra})


@pytest.mark.parametrize(
    ("settings", "missing"),
    [
        (
            {"client_config_backend": "settings", "client_config": {}},
            "client_id",
        ),
        ({"save_credentials": True}, "save_credentials_backend"),
        ({"save_credentials_backend": "file"}, "save_credentials_file"),
        (
            {
                "save_credentials_backend": "dictionary",
                "save_credentials_key": "user",
            },
            "save_credentials_dict",
        ),
        (
            {
                "save_credentials_backend": "dictionary",
                "save_credentials_dict": {},
            },
            "save_credentials_key",
        ),
    ],
)
def test_selected_backend_requires_its_settings(settings, missing):
    with pytest.raises(
        InvalidConfigError, match=f"Missing required setting {missing}"
    ):
        GoogleAuth(settings=settings)


@pytest.mark.parametrize(
    "settings", [[], "", 0, False, ["a"], "settings.yaml", 42]
)
def test_non_dict_settings_raise_invalid_config(settings):
    with pytest.raises(InvalidConfigError, match="mapping"):
        GoogleAuth(settings=settings)
    with pytest.raises(InvalidConfigError, match="mapping"):
        ValidateSettings(settings)


def test_validate_settings_rejects_none():
    with pytest.raises(InvalidConfigError, match="mapping"):
        ValidateSettings(None)


def test_validate_settings_reads_each_supplied_key_once():
    class CountingDict(dict):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.reads = []

        def get(self, key, default=None):
            self.reads.append(key)
            return super().get(key, default)

    client = CountingDict(client_id="id", client_secret="secret")
    cache = {}
    settings = CountingDict(
        client_config_backend="settings",
        client_config=client,
        save_credentials=True,
        save_credentials_backend="dictionary",
        save_credentials_dict=cache,
        save_credentials_key="user",
        get_refresh_token=True,
    )
    ValidateSettings(settings)
    assert settings["save_credentials_dict"] is cache
    for mapping in (settings, client):
        assert set(mapping) <= set(mapping.reads)
        assert len(mapping.reads) == len(set(mapping.reads))
    assert settings["oauth_scope"] == [DRIVE_SCOPE]
    assert client["token_uri"] == TOKEN_URI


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


@pytest.mark.parametrize(
    "tag", [0xA0000003, 0xA000000C], ids=["junction", "symlink"]
)
def test_credentials_reject_windows_links(tmp_path, mocker, tag):
    path = tmp_path / "user.json"
    path.write_text('{"token": "original"}')
    store = CredentialStore(path)
    info = SimpleNamespace(st_mode=path.stat().st_mode, st_reparse_tag=tag)
    mocker.patch.object(Path, "lstat", return_value=info)
    with pytest.raises(InvalidCredentialsError, match="symbolic link"):
        store.load()
    with pytest.raises(InvalidCredentialsError, match="symbolic link"):
        store.save(Credentials("updated"))


def test_lock_acquire_reraises_unexpected_os_error(tmp_path, mocker):
    path = tmp_path / "user.json"
    path.write_text('{"token": "provisioned"}')
    store = CredentialStore(path)
    mocker.patch.object(
        store.lock, "acquire", side_effect=OSError(errno.EIO, "io failure")
    )
    with pytest.raises(OSError) as caught:
        store.load()
    assert caught.value.errno == errno.EIO


@pytest.mark.parametrize(
    "change", ["replaced", "missing", "junction", "compressed"]
)
def test_windows_checks_the_opened_credentials_file(tmp_path, mocker, change):
    path = tmp_path / "user.json"
    path.write_text('{"token": "original"}')
    store = CredentialStore(path)
    before = path.lstat()
    if change == "replaced":
        other = tmp_path / "other.json"
        other.touch()
        after = other.lstat()
    elif change == "missing":
        after = FileNotFoundError(path)
    else:
        # Compressed files are safe to read. Junctions redirect the path.
        after = SimpleNamespace(
            st_mode=before.st_mode,
            st_ino=before.st_ino,
            st_dev=before.st_dev,
            st_reparse_tag=0xA0000003 if change == "junction" else 0x80000017,
        )
    mocker.patch("pydrive2._credentials.sys", platform="win32")
    mocker.patch.object(Path, "lstat", side_effect=[before, after])
    if change == "compressed":
        assert store.load().token == "original"
    else:
        reason = (
            "symbolic link"
            if change == "junction"
            else "changed while opening"
        )
        with pytest.raises(InvalidCredentialsError, match=reason):
            store.load()


def test_command_line_auth_does_not_launch_the_browser(mocker):
    auth = GoogleAuth(settings=dict(CLIENT_SETTINGS))
    auth.GetFlow()
    run_local = mocker.patch.object(
        auth.flow, "run_local_server", return_value=Credentials("cli-token")
    )
    auth.CommandLineAuth()
    assert run_local.call_args.kwargs["open_browser"] is False
    assert auth.credentials.token == "cli-token"


def test_access_denied_raises_authentication_rejected_and_fs_safe_reason(
    tmp_path, mocker
):
    auth = GoogleAuth(settings=dict(CLIENT_SETTINGS))
    mocker.patch(
        "google_auth_oauthlib.flow.InstalledAppFlow.run_local_server",
        side_effect=oauth2.AccessDeniedError(
            description="sensitive-oauth-detail"
        ),
    )
    with pytest.raises(AuthenticationRejected) as direct:
        auth.LocalWebserverAuth(launch_browser=False)
    assert str(direct.value) == "User rejected authentication"

    with pytest.raises(GDriveAuthError) as wrapped:
        GDriveFileSystem(
            "root",
            client_id="id",
            client_secret="secret",
            client_json_file_path=str(tmp_path / "user.json"),
            skip_instance_cache=True,
        )
    assert (
        str(wrapped.value)
        == "Failed to authenticate GDrive: the sign-in was rejected"
    )
    assert isinstance(wrapped.value.__cause__, AuthenticationRejected)


def test_local_webserver_auth_port_exhaustion_and_unexpected_os_error(mocker):
    auth = GoogleAuth(settings=dict(CLIENT_SETTINGS))
    auth.GetFlow()
    run_local = mocker.patch.object(
        auth.flow,
        "run_local_server",
        side_effect=[
            OSError(errno.EADDRINUSE, "in use"),
            OSError(errno.EACCES, "permission denied"),
        ],
    )
    with pytest.raises(
        AuthenticationError,
        match="Could not bind to any configured OAuth callback port",
    ):
        auth.LocalWebserverAuth(
            port_numbers=[8080, 8090], launch_browser=False
        )
    assert [c.kwargs["port"] for c in run_local.call_args_list] == [8080, 8090]

    run_local.reset_mock()
    run_local.side_effect = [OSError(errno.ENETUNREACH, "network unreachable")]
    with pytest.raises(OSError) as caught:
        auth.LocalWebserverAuth(
            port_numbers=[8080, 8090], launch_browser=False
        )
    assert caught.value.errno == errno.ENETUNREACH
    assert [c.kwargs["port"] for c in run_local.call_args_list] == [8080]


def test_get_flow_rewrites_legacy_oob_redirect_uri():
    auth = GoogleAuth(
        settings={
            "client_config_backend": "settings",
            "client_config": {
                "client_id": "id",
                "client_secret": "secret",
                "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
            },
        }
    )
    auth.GetFlow()
    assert auth.flow.redirect_uri == "http://localhost"
    query = parse_qs(urlparse(auth.GetAuthUrl()).query)
    assert query["redirect_uri"] == ["http://localhost"]


def test_refresh_without_credentials_or_refresh_token_raises():
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(RefreshError, match="No credential to refresh"):
        auth.Refresh()

    auth.credentials = Credentials("access-only")
    with pytest.raises(RefreshError, match="No refresh_token found"):
        auth.Refresh()


@pytest.mark.parametrize(
    "credentials",
    [None, Credentials("expired", expiry=datetime(2001, 1, 1))],
    ids=["missing", "expired"],
)
def test_authorize_rejects_missing_or_expired_credentials(credentials):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = credentials
    with pytest.raises(
        AuthenticationError, match="No valid credentials provided to authorize"
    ):
        auth.Authorize()


def test_pkcs12_requires_the_service_account_email():
    auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": {"client_pkcs12_file_path": "key.p12"},
        }
    )
    with pytest.raises(
        InvalidConfigError, match="Missing client_service_email"
    ):
        auth.ServiceAuth()


def test_pkcs12_without_private_key(tmp_path, mocker):
    path = tmp_path / "cert-only.p12"
    path.touch()
    mocker.patch.object(
        pkcs12, "load_key_and_certificates", return_value=(None, None, [])
    )
    auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": {
                "client_pkcs12_file_path": str(path),
                "client_service_email": EMAIL,
            },
        }
    )
    with pytest.raises(
        InvalidCredentialsError, match="No private key in PKCS12 file"
    ):
        auth.ServiceAuth()


@pytest.mark.parametrize("backend", ["file", "dictionary"])
@pytest.mark.parametrize(
    ("credentials", "message"),
    [
        pytest.param(
            Credentials("tok", refresh_token="r", client_secret="secret"),
            "client ID and client secret",
            id="missing-client-id",
        ),
        pytest.param(
            Credentials("tok", refresh_token="r", client_id="id"),
            "client ID and client secret",
            id="missing-client-secret",
        ),
        pytest.param(
            Credentials(None),
            "No user token to save",
            id="missing-token",
        ),
    ],
)
def test_credential_store_save_rejects_incomplete_credentials(
    tmp_path, backend, credentials, message
):
    saved: dict[str, str] = {}
    path = tmp_path / "user.json"
    store = CredentialStore(path if backend == "file" else (saved, "user"))
    with pytest.raises(InvalidCredentialsError, match=message):
        store.save(credentials)
    assert not path.exists()
    assert not saved


def test_refresh_after_chdir_updates_explicit_relative_credentials_file(
    tmp_path, monkeypatch, token_endpoint
):
    start, elsewhere = tmp_path / "start", tmp_path / "elsewhere"
    start.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(start)

    setup = GoogleAuth(settings_file=None)
    setup.credentials = Credentials(
        None,
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    setup.SaveCredentialsFile("creds.json")

    auth = GoogleAuth(settings_file=None)
    auth.LoadCredentialsFile("creds.json")
    monkeypatch.chdir(elsewhere)
    auth.Refresh()

    assert auth.credentials.valid
    assert len(token_endpoint) == 1
    assert json.loads((start / "creds.json").read_text())["token"] == "fresh"
    assert list(elsewhere.iterdir()) == []


def test_concurrent_service_auth_authorizes_and_refreshes_once(
    service_info, mocker, token_endpoint
):
    auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": {"client_json_dict": service_info},
        }
    )
    orig_from_info = service_account.Credentials.from_service_account_info
    created = 0
    both_building = Barrier(2)

    def build_credentials(*args, **kwargs):
        nonlocal created
        created += 1
        with suppress(BrokenBarrierError):
            both_building.wait(timeout=0.1)
        return orig_from_info(*args, **kwargs)

    mocker.patch.object(
        service_account.Credentials,
        "from_service_account_info",
        side_effect=build_credentials,
    )
    authorize = mocker.spy(auth, "Authorize")

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(auth.ServiceAuth) for _ in range(2)]
        for call in calls:
            call.result()

    assert created == 1
    assert authorize.call_count == 1
    assert len(token_endpoint) == 1
    assert auth.auth_method == "service"
    _assert_authorized(auth)


@pytest.mark.parametrize(
    "service_config",
    [{}, {"client_json": "{not-json"}],
)
def test_failed_service_auth_does_not_set_auth_method(service_config):
    auth = GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": service_config,
        }
    )
    with pytest.raises(InvalidConfigError):
        auth.ServiceAuth()
    assert auth.auth_method is None


def test_concurrent_local_webserver_auth_loads_cache_once(mocker):
    saved = {}
    setup = dictionary_cache_auth(saved)
    setup.credentials = Credentials("cached", expiry=datetime(2099, 1, 1))
    setup.SaveCredentials()

    auth = dictionary_cache_auth(saved)
    auth.credentials = None
    orig_load = auth._load_credentials
    both_loading = Barrier(2)

    def load_credentials(store):
        with suppress(BrokenBarrierError):
            both_loading.wait(timeout=0.1)
        orig_load(store)

    load = mocker.patch.object(
        auth, "_load_credentials", side_effect=load_credentials
    )
    authorize = mocker.spy(auth, "Authorize")
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(auth.LocalWebserverAuth) for _ in range(2)]
        for call in calls:
            call.result()

    assert load.call_count == 1
    assert authorize.call_count == 1
    assert auth.credentials.valid
    _assert_authorized(auth)


def test_concurrent_local_webserver_auth_runs_interactive_login_once(mocker):
    auth = GoogleAuth(settings=dict(CLIENT_SETTINGS))
    runs = 0
    both_signing_in = Barrier(2)

    def run_local_server(*args, **kwargs):
        nonlocal runs
        runs += 1
        with suppress(BrokenBarrierError):
            both_signing_in.wait(timeout=0.1)
        return Credentials("signed-in", expiry=datetime(2099, 1, 1))

    mocker.patch(
        "google_auth_oauthlib.flow.InstalledAppFlow.run_local_server",
        side_effect=run_local_server,
    )
    get_flow = mocker.spy(auth, "GetFlow")
    authorize = mocker.spy(auth, "Authorize")

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [
            pool.submit(auth.LocalWebserverAuth, launch_browser=False)
            for _ in range(2)
        ]
        for call in calls:
            call.result()

    assert runs == 1
    assert get_flow.call_count == 1
    assert authorize.call_count == 1
    assert auth.credentials.token == "signed-in"
    _assert_authorized(auth)


def test_load_auth_refreshes_when_token_expires_before_authorize(
    mocker, token_endpoint
):
    class _ExpiringCredentials(Credentials):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._checks = 0

        @property
        def valid(self):
            self._checks += 1
            if self._checks == 1:
                return True
            return super().valid

    auth = GoogleAuth(settings_file=None)
    auth.credentials = _ExpiringCredentials(
        None,
        refresh_token="refresh",
        client_id="id",
        client_secret="secret",
        token_uri=TOKEN_URI,
    )
    mocker.patch("googleapiclient.http.HttpRequest.execute", return_value={})

    GoogleDrive(auth).GetAbout()

    assert len(token_endpoint) == 1
    assert auth.credentials.token == "fresh"
    assert auth.credentials.valid
    _assert_authorized(auth)


def test_loading_an_unreadable_credentials_file_raises_permission_error(
    tmp_path, monkeypatch
):
    path = tmp_path / "credentials.json"
    path.write_text('{"token": "cached"}')

    def deny_open(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr("pydrive2._credentials.open", deny_open, raising=False)
    auth = GoogleAuth(settings_file=None)
    with pytest.raises(PermissionError) as error:
        auth.LoadCredentialsFile(path)
    assert not isinstance(error.value, InvalidCredentialsError)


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


@pytest.mark.parametrize("kind", ["user", "service"])
@pytest.mark.parametrize("trigger", ["expired", "401"])
@pytest.mark.parametrize("pair", ["metadata", "download", "mixed"])
def test_concurrent_requests_share_one_refresh(
    service_info, monkeypatch, kind, trigger, pair
):
    auth = GoogleAuth(settings_file=None)
    expiry = datetime(2000 if trigger == "expired" else 2099, 1, 1)
    auth.credentials = _make_refresh_credentials(kind, service_info, expiry)
    started = Barrier(2)
    rejected = Barrier(2)
    exchanges = []

    def respond(url, headers, body):
        if url == TOKEN_URI:
            if kind == "user":
                # A second exchange with the original token would be rejected.
                data = body.decode() if isinstance(body, bytes) else body
                submitted = parse_qs(data)["refresh_token"]
                if exchanges and submitted == ["refresh"]:
                    return 400, b'{"error":"invalid_grant"}'
                assert submitted == ["refresh"]
            exchanges.append(url)
            return 200, json.dumps(
                {
                    "access_token": "fresh",
                    "refresh_token": "rotated",
                    "expires_in": 3600,
                }
            ).encode()
        if headers["authorization"] == "Bearer old":
            assert trigger == "401"
            # Both requests must reach Drive before either gets its 401.
            rejected.wait(timeout=5)
            return 401, b"unauthorized"
        assert headers["authorization"] == "Bearer fresh"
        return 200, b"ok"

    def metadata(self, uri, method="GET", body=None, headers=None, **kwargs):
        status, content = respond(uri, headers, body)
        return httplib2.Response({"status": str(status)}), content

    def download(self, request, **kwargs):
        response = requests.Response()
        response.status_code, response._content = respond(
            request.url, request.headers, request.body
        )
        return response

    monkeypatch.setattr(httplib2.Http, "request", metadata)
    monkeypatch.setattr(requests.Session, "send", download)

    def run(transport):
        url = "https://example.test/file"
        if transport == "metadata":
            http = auth.Get_Http_Object()
            started.wait(timeout=5)
            data = http.request(url)[1]
            assert http.credentials is auth.credentials
            return data
        session = auth._download_session()
        started.wait(timeout=5)
        data = session.get(url).content
        assert session.credentials is auth.credentials
        return data

    transports = ("metadata", "download") if pair == "mixed" else (pair, pair)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, transports)) == [b"ok", b"ok"]
    assert len(exchanges) == 1
    if kind == "user":
        assert auth.credentials.refresh_token == "rotated"


def test_download_retry_keeps_total_deadline(monkeypatch):
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("old")
    session = auth._download_session()
    now = 0
    sent = []

    def send(self, request, **kwargs):
        nonlocal now
        now += 3
        sent.append(request.headers["authorization"])
        response = requests.Response()
        response.status_code = 401 if len(sent) == 1 else 200
        return response

    def refresh(request):
        auth.credentials.token = "fresh"

    monkeypatch.setattr(
        "google.auth.transport.requests.time",
        SimpleNamespace(time=lambda: now),
    )
    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(auth.credentials, "refresh", refresh)
    with pytest.raises(requests.exceptions.Timeout):
        session.get("https://example.test/file", max_allowed_time=5)
    assert sent == ["Bearer old", "Bearer fresh"]
    assert session.credentials is auth.credentials
