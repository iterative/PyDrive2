"""Tests basic operations on meta-data information of the linked Google
Drive account.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from googleapiclient.errors import HttpError

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import FOLDER_MIME_TYPE, ApiRequestError
from pydrive2.test.test_util import (
    RUN_FOLDER_PREFIX,
    PyDriveRetriableError,
    auth_test_settings,
    pydrive_retry,
    remove_old_run_folders,
)

pytestmark = pytest.mark.drive


def test_get_about_returns_only_the_requested_fields(service_auth):
    drive = GoogleDrive(service_auth)
    about = pydrive_retry(drive.GetAbout)
    assert about["kind"] == "drive#about"
    assert pydrive_retry(drive.GetAbout, fields=None)["user"] == about["user"]
    projected = pydrive_retry(drive.GetAbout, fields="user/displayName")
    assert projected == {"user": {"displayName": about["user"]["displayName"]}}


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
    auth = GoogleAuth(settings=auth_test_settings("default.yaml", tmp_path))
    auth.ServiceAuth()
    return auth


def test_request_after_the_token_expired_refreshes_it_and_succeeds(
    own_service_login,
):
    own_service_login.credentials.expiry = datetime(2000, 1, 1)
    about = pydrive_retry(
        GoogleDrive(own_service_login).GetAbout, fields="user"
    )
    assert about["user"]
    assert not own_service_login.credentials.expired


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


def test_sweep_after_a_two_day_old_run_folder_deletes_it_and_keeps_this_one(
    service_auth, run_folder
):
    drive = GoogleDrive(service_auth)
    two_days_ago = datetime.now(UTC) - timedelta(days=2)
    old = drive.CreateFile(
        {
            "name": RUN_FOLDER_PREFIX + uuid.uuid4().hex,
            "mimeType": FOLDER_MIME_TYPE,
            "createdTime": f"{two_days_ago:%Y-%m-%dT%H:%M:%S}Z",
        }
    )
    pydrive_retry(old.Upload)
    # Drive answers the upload with the createdTime it stored.
    assert old["createdTime"].startswith(f"{two_days_ago:%Y-%m-%d}")

    def sweep_until_gone():
        remove_old_run_folders(drive)
        try:
            drive.CreateFile({"id": old["id"]}).FetchMetadata(fields="id")
        except ApiRequestError as error:
            if error.error["code"] == 404:
                return
            raise
        # A new folder can take time to appear in searches.
        raise PyDriveRetriableError("the sweep has not found the old folder")

    pydrive_retry(sweep_until_gone)
    kept = drive.CreateFile({"id": run_folder["id"]})
    pydrive_retry(kept.FetchMetadata, fields="trashed")
    assert not kept["trashed"]
