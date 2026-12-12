"""Tests operations of files.GoogleDriveFileList class.
Equivalent to Files.list in Google Drive API.
"""

import json

import pytest

from pydrive2.drive import GoogleDrive
from pydrive2.test import test_util
from pydrive2.test.test_util import pydrive_retry

pytestmark = pytest.mark.drive


def ids_once_listed(drive, title, expected):
    """Search by name until every expected ID shows, then return all IDs."""
    query = f"name = '{title}' and trashed = false"

    def search():
        ids = [file["id"] for file in drive.ListFile({"q": query}).GetList()]
        missing = set(expected).difference(ids)
        if missing:
            # A successful upload can take time to appear in name searches.
            raise test_util.PyDriveRetriableError(
                f"Drive does not list {len(missing)} of {len(expected)} items"
            )
        return ids

    return pydrive_retry(search)


@pytest.fixture(scope="module")
def title():
    return test_util.CreateRandomFileName()


@pytest.fixture(scope="module")
def file_list(service_auth, new_file, title):
    drive = GoogleDrive(service_auth)
    files = []
    for _ in range(10):
        file = new_file({"name": title})
        pydrive_retry(file.Upload)
        files.append(file)
    ids_once_listed(drive, title, [file["id"] for file in files])
    return files


def test_get_list_returns_all_matching_files_each_time_it_is_called(
    service_auth, title, file_list
):
    drive = GoogleDrive(service_auth)
    uploaded = sorted(file["id"] for file in file_list)
    listing = drive.ListFile({"q": f"name = '{title}' and trashed = false"})
    first = sorted(file["id"] for file in pydrive_retry(listing.GetList))
    second = sorted(file["id"] for file in pydrive_retry(listing.GetList))
    assert first == uploaded
    assert second == uploaded


def test_get_list_from_a_given_page_returns_the_same_files_each_time(
    service_auth, title, file_list
):
    drive = GoogleDrive(service_auth)
    query = f"name = '{title}' and trashed = false"
    pages = drive.ListFile({"q": query, "pageSize": 4})
    first_page = [file["id"] for file in pydrive_retry(pages.GetList)]
    rest = drive.ListFile({"q": query, "pageToken": pages["pageToken"]})
    first = sorted(file["id"] for file in pydrive_retry(rest.GetList))
    second = sorted(file["id"] for file in pydrive_retry(rest.GetList))
    assert sorted(first_page + first) == sorted(f["id"] for f in file_list)
    assert second == first


def test_iteration_with_a_field_mask_returns_files_across_pages(
    service_auth, title, file_list
):
    drive = GoogleDrive(service_auth)
    listing = drive.ListFile(
        {
            "q": f"name = '{title}' and trashed = false",
            "fields": "files(id,name)",
            "pageSize": 3,
        }
    )
    pages = list(iter(lambda: pydrive_retry(next, listing, None), None))
    files = [file for page in pages for file in page]
    assert len(pages) > 1
    assert sorted(file["id"] for file in files) == sorted(
        file["id"] for file in file_list
    )
    assert all(set(file) == {"id", "name"} for file in files)


def test_get_list_with_page_size_returns_successive_pages(
    service_auth, title, file_list
):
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


def test_get_list_returns_a_folder_with_the_files(
    service_auth, new_file, title, file_list
):
    drive = GoogleDrive(service_auth)
    folder1 = new_file(
        {
            "mimeType": "application/vnd.google-apps.folder",
            "name": title,
        }
    )
    pydrive_retry(folder1.Upload)
    try:
        expected = [file["id"] for file in file_list] + [folder1["id"]]
        listed = ids_once_listed(drive, title, expected)
        assert sorted(listed) == sorted(expected)
    finally:
        # The other tests here expect only the files under this name.
        pydrive_retry(folder1.Delete)


@pytest.mark.parametrize(
    "fields,edit",
    [
        (None, {"description": "after"}),
        ("files(id,name)", {"name": "renamed"}),
    ],
    ids=["default", "id-name"],
)
def test_upload_after_editing_a_listed_file_sends_only_the_edited_field(
    service_auth, new_file, monkeypatch, fields, edit
):
    drive = GoogleDrive(service_auth)
    name = test_util.CreateRandomFileName()
    created = new_file({"name": name, "description": "before"})
    pydrive_retry(created.Upload)
    ids_once_listed(drive, name, [created["id"]])
    params = {"q": f"name = '{name}' and trashed = false"}
    if fields is not None:
        params["fields"] = fields
    (listed,) = pydrive_retry(drive.ListFile(params).GetList)
    listed.update(edit)
    http = service_auth.thread_local.http
    send = http.request
    bodies = []

    def record(uri, method="GET", body=None, headers=None, **kwargs):
        if method == "PATCH":
            bodies.append(json.loads(body))
        return send(uri, method, body=body, headers=headers, **kwargs)

    monkeypatch.setattr(http, "request", record)
    pydrive_retry(listed.Upload)
    monkeypatch.undo()
    assert bodies[-1] == edit
    fetched = drive.CreateFile({"id": created["id"]})
    pydrive_retry(fetched.FetchMetadata)
    expected = {"name": name, "description": "before"} | edit
    assert {key: fetched[key] for key in expected} == expected
