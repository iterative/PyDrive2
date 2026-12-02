"""Tests operations of files.GoogleDriveFileList class.
Equivalent to Files.list in Google Drive API.
"""

from functools import partial

import pytest

from pydrive2.drive import GoogleDrive
from pydrive2.test import test_util
from pydrive2.test.test_util import pydrive_list_item, pydrive_retry

pytestmark = pytest.mark.drive


@pytest.fixture(scope="module")
def title():
    return test_util.CreateRandomFileName()


@pytest.fixture(scope="module")
def file_list(request, service_auth, title):
    drive = GoogleDrive(service_auth)
    files = []
    for _ in range(10):
        file = drive.CreateFile({"name": title})
        pydrive_retry(file.Upload)
        request.addfinalizer(partial(pydrive_retry, file.Delete))
        files.append(file)
    return files


def test_01_Files_List_GetList(service_auth, title, file_list):
    drive = GoogleDrive(service_auth)
    query = f"name = '{title}' and trashed = false"
    uploaded = {file["id"] for file in file_list}

    def list_uploaded_files():
        files = drive.ListFile({"q": query}).GetList()
        listed = uploaded.intersection(file["id"] for file in files)
        if listed != uploaded:
            # A successful upload can take time to appear in name searches.
            raise test_util.PyDriveRetriableError(
                f"Drive lists {len(listed)} of {len(uploaded)} uploads"
            )
        return listed

    assert pydrive_retry(list_uploaded_files) == uploaded


def test_02_Files_List_ForLoop(service_auth, title, file_list):
    drive = GoogleDrive(service_auth)
    query = f"name = '{title}' and trashed = false"
    files = list(pydrive_list_item(drive, query, 2))
    for file1 in file_list:
        found = False
        for file2 in files:
            if file1["id"] == file2["id"]:
                found = True
        assert found


def test_03_Files_List_GetList_Iterate(service_auth, title, file_list):
    drive = GoogleDrive(service_auth)
    flist = drive.ListFile(
        {
            "q": f"name = '{title}' and trashed = false",
            "pageSize": 2,
        }
    )
    files = []
    while True:
        try:
            x = pydrive_retry(flist.GetList)
            assert len(x) <= 2
            files.extend(x)
        except StopIteration:
            break
    for file1 in file_list:
        found = False
        for file2 in files:
            if file1["id"] == file2["id"]:
                found = True
        assert found


def test_File_List_Folders(service_auth, title, file_list):
    drive = GoogleDrive(service_auth)
    folder1 = drive.CreateFile(
        {
            "mimeType": "application/vnd.google-apps.folder",
            "name": title,
        }
    )
    pydrive_retry(folder1.Upload)
    try:
        query = f"name = '{title}' and trashed = false"
        assert sorted(
            file["id"] for file in pydrive_list_item(drive, query)
        ) == sorted([file["id"] for file in file_list] + [folder1["id"]])
    finally:
        pydrive_retry(folder1.Delete)
