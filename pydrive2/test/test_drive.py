"""Tests basic operations on meta-data information of the linked Google
Drive account.
"""

from datetime import datetime

import pytest
from googleapiclient.errors import HttpError

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import ApiRequestError
from pydrive2.test.test_util import (
    pydrive_retry,
    settings_file_path,
    setup_credentials,
)

pytestmark = pytest.mark.drive


def test_01_About_Request(service_auth):
    drive = GoogleDrive(service_auth)

    about_object = pydrive_retry(drive.GetAbout)
    assert about_object is not None


def test_get_about_with_a_field_drive_rejects_raises_api_request_error(
    service_auth,
):
    drive = GoogleDrive(service_auth)
    with pytest.raises(ApiRequestError) as error:
        drive.GetAbout(fields="noSuchField")
    assert error.value.error["code"] == 400
    assert isinstance(error.value.__cause__, HttpError)


@pytest.fixture
def own_service_login(tmp_path):
    """A service account login of its own, as a long job would hold."""
    setup_credentials()
    auth = GoogleAuth(settings_file_path("default.yaml", tmp_path))
    auth.ServiceAuth()
    return auth


def test_request_after_the_token_expired_refreshes_it_and_succeeds(
    own_service_login,
):
    old_token = own_service_login.credentials.token
    own_service_login.credentials.expiry = datetime(2000, 1, 1)
    about = pydrive_retry(
        GoogleDrive(own_service_login).GetAbout, fields="user"
    )
    assert about["user"]
    assert own_service_login.credentials.token != old_token


def test_request_with_a_token_drive_rejects_refreshes_it_and_succeeds(
    own_service_login,
):
    own_service_login.credentials.token = "revoked-token"
    own_service_login.credentials.expiry = datetime(2100, 1, 1)
    about = pydrive_retry(
        GoogleDrive(own_service_login).GetAbout, fields="user"
    )
    assert about["user"]
    assert own_service_login.credentials.token != "revoked-token"
