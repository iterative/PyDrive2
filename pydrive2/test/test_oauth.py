import json
import os
import re

import pytest
from google.oauth2.credentials import Credentials

from pydrive2.auth import AuthenticationError, GoogleAuth
from pydrive2.test.test_util import (
    GDRIVE_USER_CREDENTIALS_DATA,
    auth_test_settings,
)


@pytest.mark.manual
def test_01_LocalWebserverAuthWithClientConfigFromFile(tmp_path):
    # Test if authentication works with config read from file
    ga = GoogleAuth(
        settings=auth_test_settings("test_oauth_test_01.yaml", tmp_path)
    )
    ga.LocalWebserverAuth()
    assert not ga.access_token_expired
    # Test if correct credentials file is created
    CheckCredentialsFile(ga.settings["save_credentials_file"])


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


@pytest.mark.drive
def test_08_ServiceAuthFromJsonFileNoCredentialsSaving(tmp_path):
    # Test that no credentials are saved and API is still functional
    # We are testing that there are no exceptions at least
    ga = GoogleAuth(
        settings=auth_test_settings("test_oauth_test_08.yaml", tmp_path)
    )
    assert not ga.settings["save_credentials"]
    ga.ServiceAuth()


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


@pytest.mark.drive
def test_11_ServiceAuthFromJsonNoCredentialsSaving():
    client_json = os.environ[GDRIVE_USER_CREDENTIALS_DATA]
    settings = {
        "client_config_backend": "service",
        "service_config": {
            "client_json": client_json,
        },
        "oauth_scope": ["https://www.googleapis.com/auth/drive"],
    }
    # Test that no credentials are saved and API is still functional
    # We are testing that there are no exceptions at least
    ga = GoogleAuth(settings=settings)
    assert not ga.settings["save_credentials"]
    ga.ServiceAuth()


@pytest.mark.drive
def test_12_ServiceAuthFromJsonDictNoCredentialsSaving():
    client_json_dict = json.loads(os.environ[GDRIVE_USER_CREDENTIALS_DATA])
    settings = {
        "client_config_backend": "service",
        "service_config": {
            "client_json_dict": client_json_dict,
        },
        "oauth_scope": ["https://www.googleapis.com/auth/drive"],
    }
    # Test that no credentials are saved and API is still functional
    # We are testing that there are no exceptions at least
    ga = GoogleAuth(settings=settings)
    assert not ga.settings["save_credentials"]
    ga.ServiceAuth()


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
