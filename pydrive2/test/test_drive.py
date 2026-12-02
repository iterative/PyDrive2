"""Tests basic operations on meta-data information of the linked Google
Drive account.
"""

from concurrent.futures import ThreadPoolExecutor

import pytest

from pydrive2.drive import GoogleDrive
from pydrive2.files import ApiRequestError
from pydrive2.test.test_util import pydrive_retry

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


def test_get_about_from_threads_sharing_a_drive_returns_the_same_user(
    service_auth,
):
    drive = GoogleDrive(service_auth)
    expected = pydrive_retry(drive.GetAbout, fields="user")["user"]

    def get_user(_):
        return pydrive_retry(drive.GetAbout, fields="user")["user"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        users = list(pool.map(get_user, range(32)))
    assert users == [expected] * 32
