"""Tests operations of files.GoogleDriveFileList class.
Equivalent to Files.list in Google Drive API.
"""

import pytest

from pydrive2.drive import GoogleDrive
from pydrive2.test import test_util
from pydrive2.test.test_util import pydrive_list_item, pydrive_retry

pytestmark = pytest.mark.drive


@pytest.fixture(scope="module")
def title():
    return test_util.CreateRandomFileName()


@pytest.fixture(scope="module")
def file_list(service_auth, title):
    drive = GoogleDrive(service_auth)
    files = []
    try:
        for _ in range(10):
            file = drive.CreateFile({"name": title})
            pydrive_retry(file.Upload)
            files.append(file)
        yield files
    finally:
        for file in files:
            pydrive_retry(file.Delete)


def test_01_Files_List_GetList(service_auth, title, file_list):
    drive = GoogleDrive(service_auth)
    query = f"name = '{title}' and trashed = false"
    files = pydrive_retry(lambda: drive.ListFile({"q": query}).GetList())
    for file1 in file_list:
        found = False
        for file2 in files:
            if file1["id"] == file2["id"]:
                found = True
        assert found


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
