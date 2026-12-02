"""Tests basic operations on meta-data information of the linked Google
Drive account.
"""

import pytest

from pydrive2.drive import GoogleDrive
from pydrive2.test.test_util import pydrive_retry

pytestmark = pytest.mark.drive


def test_01_About_Request(service_auth):
    drive = GoogleDrive(service_auth)

    about_object = pydrive_retry(drive.GetAbout)
    assert about_object is not None
