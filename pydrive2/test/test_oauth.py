import json
import os
import re
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12
from google.oauth2.credentials import Credentials

from pydrive2.auth import AuthenticationError, GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.test.test_util import (
    GDRIVE_USER_CREDENTIALS_DATA,
    auth_test_settings,
    pydrive_retry,
)


@pytest.mark.manual
def test_01_LocalWebserverAuthWithClientConfigFromFile(tmp_path, monkeypatch):
    # Remove the refresh token even when pytest retains its temporary files.
    with TemporaryDirectory(dir=tmp_path) as directory:
        settings = auth_test_settings(
            "test_oauth_test_01.yaml", Path(directory)
        )
        settings["get_refresh_token"] = True
        auth = GoogleAuth(settings=settings)
        auth.LocalWebserverAuth()
        assert not auth.access_token_expired
        cache = settings["save_credentials_file"]
        CheckCredentialsFile(cache)

        # Simulate returning after the saved access token expired.
        auth.credentials.expiry = datetime(2000, 1, 1)
        auth.SaveCredentials()
        monkeypatch.setenv("GDRIVE_NON_INTERACTIVE", "1")
        resumed = GoogleAuth(settings_file=None)
        resumed.LoadCredentialsFile(cache)
        assert resumed.access_token_expired
        about = pydrive_retry(GoogleDrive(resumed).GetAbout, fields="kind")
        assert about == {"kind": "drive#about"}
        CheckCredentialsFile(cache)


@pytest.mark.manual
def test_02_LocalWebserverAuthWithClientConfigFromSettings(tmp_path):
    # Test if authentication works with config read from settings
    ga = GoogleAuth(
        settings=auth_test_settings("test_oauth_test_02.yaml", tmp_path)
    )
    ga.LocalWebserverAuth()
    assert not ga.access_token_expired
    # Test if correct credentials file is created
    CheckCredentialsFile(ga.settings["save_credentials_file"])


@pytest.mark.manual
def test_03_LocalWebServerAuthWithNoCredentialsSaving(tmp_path):
    ga = GoogleAuth(
        settings=auth_test_settings("test_oauth_test_03.yaml", tmp_path)
    )
    assert not ga.settings["save_credentials"]
    ga.LocalWebserverAuth()
    assert not ga.access_token_expired


@pytest.mark.manual
def test_04_CommandLineAuthWithClientConfigFromFile(tmp_path):
    # Test if authentication works with config read from file
    ga = GoogleAuth(
        settings=auth_test_settings("test_oauth_test_04.yaml", tmp_path)
    )
    ga.CommandLineAuth()
    assert not ga.access_token_expired
    # Test if correct credentials file is created
    CheckCredentialsFile(ga.settings["save_credentials_file"])


@pytest.mark.manual
def test_05_ConfigFromSettingsWithoutOauthScope(tmp_path):
    # Test if authentication works without oauth_scope
    ga = GoogleAuth(
        settings=auth_test_settings("test_oauth_test_05.yaml", tmp_path)
    )
    ga.LocalWebserverAuth()
    assert not ga.access_token_expired


def test_09_SaveLoadCredentialsUsesDefaultStorage(mocker, tmp_path):
    # Regression for #163: use the same storage lock for loads and saves.
    auth = GoogleAuth(
        settings={
            "client_config_backend": "file",
            "save_credentials": True,
            "save_credentials_backend": "file",
            "save_credentials_file": str(tmp_path / "user.json"),
        }
    )
    auth.credentials = Credentials(
        "token", client_id="id", client_secret="secret"
    )
    storage = auth._configured_store
    save = mocker.spy(storage, "save")
    load = mocker.spy(storage, "load")
    auth.SaveCredentials()
    auth.LoadCredentials()
    assert auth.credentials.token == "token"
    save.assert_called_once()
    load.assert_called_once_with()


def key_info():
    return json.loads(os.environ[GDRIVE_USER_CREDENTIALS_DATA])


def pkcs12_settings(tmp_path):
    """Wrap the CI private key in a password-protected PKCS12 file."""
    info = key_info()
    key = serialization.load_pem_private_key(
        info["private_key"].encode(), password=None
    )
    path = tmp_path / "key.p12"
    path.write_bytes(
        pkcs12.serialize_key_and_certificates(
            None,
            key,
            None,
            None,
            serialization.BestAvailableEncryption(b"notasecret"),
        )
    )
    return {
        "client_pkcs12_file_path": str(path),
        "client_service_email": info["client_email"],
    }


def service_login(service_config):
    return GoogleAuth(
        settings={
            "client_config_backend": "service",
            "service_config": service_config,
        }
    )


@pytest.mark.drive
@pytest.mark.parametrize(
    "login",
    [
        pytest.param(
            lambda tmp_path: GoogleAuth(
                settings=auth_test_settings(
                    "test_oauth_test_08.yaml", tmp_path
                )
            ),
            id="json-file-from-settings-file",
        ),
        pytest.param(
            lambda tmp_path: service_login(
                {"client_json": json.dumps(key_info())}
            ),
            id="json-string",
        ),
        pytest.param(
            lambda tmp_path: service_login({"client_json_dict": key_info()}),
            id="json-dict",
        ),
        pytest.param(
            lambda tmp_path: service_login(pkcs12_settings(tmp_path)),
            id="pkcs12-file",
        ),
    ],
)
def test_service_auth_with_each_key_form_signs_in_and_reads_drive(
    tmp_path, login
):
    auth = login(tmp_path)
    assert not auth.settings["save_credentials"]
    auth.ServiceAuth()
    about = pydrive_retry(GoogleDrive(auth).GetAbout, fields="user")
    assert about["user"]["emailAddress"] == key_info()["client_email"]


def test_13_LocalWebServerAuthNonInterativeRaises(monkeypatch):
    settings = {
        "client_config_backend": "file",
        "client_config_file": "client_secrets.json",
        "oauth_scope": ["https://www.googleapis.com/auth/drive"],
    }
    ga = GoogleAuth(settings=settings)

    monkeypatch.setenv("GDRIVE_NON_INTERACTIVE", "true")
    # Test that exception is raised on trying to do browser auth if
    # we are running in a non interactive environment.
    with pytest.raises(
        AuthenticationError,
        match=re.escape(
            "Non interactive mode (GDRIVE_NON_INTERACTIVE env) is enabled"
        ),
    ):
        ga.LocalWebserverAuth()


def CheckCredentialsFile(credentials):
    ga = GoogleAuth(settings_file=None)
    ga.LoadCredentialsFile(credentials)
    assert not ga.access_token_expired
