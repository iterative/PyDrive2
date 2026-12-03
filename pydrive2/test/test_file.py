import filecmp
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import count
from pathlib import Path
from time import time
from unittest.mock import MagicMock

import httplib2
import pytest
import timeout_decorator
from googleapiclient import errors

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import ApiRequestError
from pydrive2.test import test_util
from pydrive2.test.test_util import (
    create_file,
    delete_file,
    pydrive_retry,
    settings_file_path,
    setup_credentials,
)

pytestmark = pytest.mark.drive


def auth_with_resource_key_mock() -> GoogleAuth:
    """
    Create GoogleAuth with mocked inner httplib2.Http simulating need
    for resourceKey header.
    """
    http_mock = MagicMock()

    def resource_key_request(
        uri,
        method="GET",
        body=None,
        headers=None,
        redirections=1,
        connection_type=None,
    ):
        """httplib2.Http.request mock."""
        # If "media" is not requested, it means we expect metadata
        fetch_meta_data = "alt=media" not in uri
        if (
            headers
            and "X-Goog-Drive-Resource-Keys" in headers
            and headers["X-Goog-Drive-Resource-Keys"]
            == "0BxphPoRgwhnodHNjS3JESnFNS1E/0-vjzOveuin3fnf4LUlfsD3A"
        ):
            if fetch_meta_data:
                # Fake meta data query response
                content = json.dumps({"name": "N48E012.zip"}).encode()
            else:
                # Fake file content query response
                content = b"some content"
            return (
                httplib2.Response(
                    {"status": "200", "content-length": str(len(content))}
                ),
                content,
            )
        # Simulate 404 response for file not found; body must be valid error JSON
        return (
            httplib2.Response({"status": "404"}),
            json.dumps({"error": {"code": 404}}).encode(),
        )

    http_mock.request.side_effect = resource_key_request
    setup_credentials()
    ga = GoogleAuth(
        settings_file_path(
            "default.yaml", os.path.join(os.path.dirname(__file__), "")
        )
    )
    ga.thread_local.http = http_mock
    ga.ServiceAuth()
    return ga


FILE_UPLOAD_COUNT = 10


def delete_uploaded_files(drive, ids):
    for element in ids:
        tmp_file = drive.CreateFile({"id": element})
        pydrive_retry(tmp_file.Delete)


@pytest.fixture
def temp_file(tmp_path):
    numbers = count()

    def make(prefix="", content=""):
        filename = os.path.join(tmp_path, f"{prefix}{next(numbers)}")
        if content:
            create_file(filename, content)
        return filename

    return make


def test_Files_Insert(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("firsttestfile")
    file1["name"] = filename
    pydrive_retry(file1.Upload)  # Files.create

    assert file1.metadata["name"] == filename
    file2 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    assert file2["name"] == filename

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Insert_Unicode(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("첫번째 파일")
    file1["name"] = filename
    pydrive_retry(file1.Upload)  # Files.create

    assert file1.metadata["name"] == filename
    file2 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    assert file2["name"] == filename

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Insert_Content_String(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("secondtestfile")
    content = "hello world!"
    file1["name"] = filename
    file1.SetContentString(content)
    pydrive_retry(file1.Upload)  # Files.create

    assert file1.GetContentString() == content

    pydrive_retry(
        file1.FetchContent
    )  # Force download and double check content
    assert file1.metadata["name"] == filename
    assert file1.GetContentString() == content

    file2 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    pydrive_retry(file2.FetchContent)
    assert file2.GetContentString() == content
    assert file2.metadata["name"] == filename

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Insert_Content_Unicode_String(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("두번째 파일")
    content = "안녕 세상아!"
    file1["name"] = filename
    file1.SetContentString(content)
    pydrive_retry(file1.Upload)  # Files.create

    assert file1.GetContentString() == content
    assert file1.metadata["name"] == filename
    pydrive_retry(
        file1.FetchContent
    )  # Force download and double check content.
    assert file1.GetContentString() == content

    file2 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    pydrive_retry(file2.FetchContent)
    assert file2.GetContentString() == content
    assert file2.metadata["name"] == filename

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Insert_Content_File(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    contentFile = temp_file("actual_content", "some string")
    file1.SetContentFile(contentFile)
    pydrive_retry(file1.Upload)  # Files.create

    assert file1.metadata["name"] == os.path.basename(contentFile)
    pydrive_retry(
        file1.FetchContent
    )  # Force download and double check content.
    fileOut = temp_file()
    pydrive_retry(file1.GetContentFile, fileOut)
    assert filecmp.cmp(contentFile, fileOut)

    file2 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    fileOut = temp_file()
    pydrive_retry(file2.GetContentFile, fileOut)
    assert filecmp.cmp(contentFile, fileOut)

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Patch(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("prepatchtestfile")
    newfilename = temp_file("patchtestfile")
    file1["name"] = filename
    pydrive_retry(file1.Upload)  # Files.create

    assert file1.metadata["name"] == filename
    file1["name"] = newfilename
    pydrive_retry(file1.Upload)  # Files.update

    assert file1.metadata["name"] == newfilename
    file2 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    pydrive_retry(file2.FetchMetadata)
    assert file2.metadata["name"] == newfilename

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Patch_By_Id(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("prepatchtestfile")
    newfilename = temp_file("patchtestfile")
    file1["name"] = filename
    pydrive_retry(file1.Upload)  # Files.create

    file2 = drive.CreateFile({"id": file1["id"]})  # Patch file no download.
    file2["name"] = newfilename
    pydrive_retry(file2.Upload)  # Files.update

    file3 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    pydrive_retry(file3.FetchMetadata)
    assert file3.metadata["name"] == newfilename

    delete_uploaded_files(drive, [file1["id"]])


@pytest.fixture
def uploaded_file(service_auth, request):
    drive = GoogleDrive(service_auth)
    file = drive.CreateFile({"name": test_util.CreateRandomFileName()})
    pydrive_retry(file.Upload)
    # A test may change the object, so delete by the ID Drive gave.
    created = drive.CreateFile({"id": file["id"]})
    request.addfinalizer(lambda: pydrive_retry(created.Delete))
    return file


def stored(service_auth, file_id, fields):
    """What Drive holds for a file now."""
    file = GoogleDrive(service_auth).CreateFile({"id": file_id})
    pydrive_retry(file.FetchMetadata, fields=fields)
    return {field: file.get(field) for field in fields.split(",")}


def test_upload_after_a_metadata_read_sends_the_edits_made_before_it(
    service_auth, uploaded_file
):
    edits = {
        "name": "renamed before the read",
        "description": "set before the read",
        "starred": True,
    }
    file = GoogleDrive(service_auth).CreateFile(
        {"id": uploaded_file["id"], **edits}
    )
    # Reading a key the object does not have fetches the file's metadata.
    assert pydrive_retry(file.__getitem__, "mimeType")
    pydrive_retry(file.Upload)
    assert (
        stored(service_auth, file["id"], "name,description,starred") == edits
    )


def test_upload_after_a_partial_read_sends_only_the_edit(
    service_auth, uploaded_file
):
    drive = GoogleDrive(service_auth)
    uploaded_file["description"] = "set before the read"
    # Someone else renames the file, which this object does not learn.
    elsewhere = drive.CreateFile(
        {"id": uploaded_file["id"], "name": "renamed elsewhere"}
    )
    pydrive_retry(elsewhere.Upload)

    pydrive_retry(uploaded_file.FetchMetadata, fields="permissions")
    pydrive_retry(uploaded_file.Upload)

    assert stored(service_auth, uploaded_file["id"], "name,description") == {
        "name": "renamed elsewhere",
        "description": "set before the read",
    }


def test_upload_after_an_edit_is_undone_across_a_read_changes_nothing(
    service_auth, uploaded_file
):
    drive = GoogleDrive(service_auth)
    name = uploaded_file["name"]
    uploaded_file["name"] = "renamed before the read"
    elsewhere = drive.CreateFile(
        {"id": uploaded_file["id"], "name": "renamed elsewhere"}
    )
    pydrive_retry(elsewhere.Upload)

    pydrive_retry(uploaded_file.FetchMetadata, fields="mimeType")
    uploaded_file["name"] = name
    pydrive_retry(uploaded_file.Upload)

    assert stored(service_auth, uploaded_file["id"], "name") == {
        "name": "renamed elsewhere"
    }


@pytest.fixture
def new_folder(service_auth, request):
    folder = GoogleDrive(service_auth).CreateFile(
        {
            "name": test_util.CreateRandomFileName(),
            "mimeType": "application/vnd.google-apps.folder",
        }
    )
    pydrive_retry(folder.Upload)
    request.addfinalizer(lambda: pydrive_retry(folder.Delete))
    return folder


# new_folder comes first, so that the file in it is deleted before it.
def test_move_after_a_partial_read_puts_the_file_in_the_new_folder(
    service_auth, new_folder, uploaded_file
):
    uploaded_file["parents"] = [new_folder["id"]]
    pydrive_retry(uploaded_file.FetchMetadata, fields="mimeType")
    pydrive_retry(uploaded_file.Upload)

    assert stored(service_auth, uploaded_file["id"], "parents") == {
        "parents": [new_folder["id"]]
    }


@pytest.mark.parametrize(
    ("field", "created", "edited"),
    [
        ("appProperties", {"stage": "draft"}, {"stage": "done"}),
        ("properties", {"owner": "ml"}, {"owner": "ops"}),
    ],
    ids=["appProperties", "properties"],
)
def test_upload_after_an_in_place_edit_of_a_nested_field_stores_the_edit(
    service_auth, request, field, created, edited
):
    drive = GoogleDrive(service_auth)
    file = drive.CreateFile(
        {"name": test_util.CreateRandomFileName(), field: created}
    )
    pydrive_retry(file.Upload)
    request.addfinalizer(lambda: pydrive_retry(file.Delete))

    read = drive.CreateFile({"id": file["id"]})
    pydrive_retry(read.FetchMetadata, fields=field)
    (key,) = edited
    read[field][key] = edited[key]
    pydrive_retry(read.Upload)

    assert stored(service_auth, file["id"], field) == {field: edited}


# new_folder comes first, so that the file in it is deleted before it.
def test_upload_after_an_in_place_edit_of_parents_moves_the_file(
    service_auth, new_folder, uploaded_file
):
    read = GoogleDrive(service_auth).CreateFile({"id": uploaded_file["id"]})
    pydrive_retry(read.FetchMetadata, fields="parents")
    read["parents"][0] = new_folder["id"]
    pydrive_retry(read.Upload)

    assert stored(service_auth, uploaded_file["id"], "parents") == {
        "parents": [new_folder["id"]]
    }


# new_folder comes first, so that the file in it is deleted before it.
def test_upload_after_an_in_place_edit_of_parents_of_a_listed_file_moves_it(
    service_auth, new_folder, uploaded_file
):
    query = f"name = '{uploaded_file['name']}'"
    listing = GoogleDrive(service_auth).ListFile({"q": query})
    (listed,) = pydrive_retry(listing.GetList)
    listed["parents"][0] = new_folder["id"]
    pydrive_retry(listed.Upload)

    assert stored(service_auth, uploaded_file["id"], "parents") == {
        "parents": [new_folder["id"]]
    }


def test_upload_after_appending_a_second_parent_in_place_raises(
    service_auth, uploaded_file
):
    read = GoogleDrive(service_auth).CreateFile({"id": uploaded_file["id"]})
    pydrive_retry(read.FetchMetadata, fields="parents")
    read["parents"].append("another-folder")
    with pytest.raises(ValueError, match="only one parent"):
        read.Upload()


def test_upload_after_an_in_place_edit_of_content_restrictions_unlocks_it(
    service_auth, uploaded_file
):
    uploaded_file["contentRestrictions"] = [{"readOnly": True}]
    pydrive_retry(uploaded_file.Upload)

    read = GoogleDrive(service_auth).CreateFile({"id": uploaded_file["id"]})
    pydrive_retry(read.FetchMetadata, fields="contentRestrictions(readOnly)")
    read["contentRestrictions"][0]["readOnly"] = False
    pydrive_retry(read.Upload)

    restrictions = stored(service_auth, read["id"], "contentRestrictions")
    assert not any(
        restriction.get("readOnly")
        for restriction in restrictions["contentRestrictions"] or []
    )


def test_changing_the_id_of_an_uploaded_file_raises_and_changes_neither_file(
    service_auth, uploaded_file, request
):
    other = GoogleDrive(service_auth).CreateFile({"name": "other file"})
    pydrive_retry(other.Upload)
    request.addfinalizer(lambda: pydrive_retry(other.Delete))
    file_id, name = uploaded_file["id"], uploaded_file["name"]

    uploaded_file["id"] = other["id"]
    uploaded_file["name"] = "renamed before the read"
    with pytest.raises(ValueError, match="'id' was changed"):
        uploaded_file.FetchMetadata(fields="mimeType")
    with pytest.raises(ValueError, match="'id' was changed"):
        uploaded_file.Upload()

    assert stored(service_auth, file_id, "name") == {"name": name}
    assert stored(service_auth, other["id"], "name") == {"name": "other file"}


def test_Files_Patch_Skipping_Content(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("prepatchtestfile")
    newfilename = temp_file("patchtestfile")
    content = "hello world!"

    file1["name"] = filename
    file1.SetContentString(content)
    pydrive_retry(file1.Upload)  # Files.create
    assert file1.metadata["name"] == filename

    file1["name"] = newfilename
    pydrive_retry(file1.Upload)  # Files.update
    assert file1.metadata["name"] == newfilename
    assert file1.GetContentString() == content

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Update_String(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("preupdatetestfile")
    newfilename = temp_file("updatetestfile")
    content = "hello world!"
    newcontent = "hello new world!"

    file1["name"] = filename
    file1.SetContentString(content)
    pydrive_retry(file1.Upload)  # Files.create
    assert file1.metadata["name"] == filename
    assert file1.GetContentString() == content

    pydrive_retry(
        file1.FetchContent
    )  # Force download and double check content.
    assert file1.GetContentString() == content

    file1["name"] = newfilename
    file1.SetContentString(newcontent)
    pydrive_retry(file1.Upload)  # Files.update
    assert file1.metadata["name"] == newfilename
    assert file1.GetContentString() == newcontent

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Update_File(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("preupdatetestfile")
    newfilename = temp_file("updatetestfile")
    contentFile = temp_file("actual_content", "some string")
    contentFile2 = temp_file("actual_content_2", "another string")

    file1["name"] = filename
    file1.SetContentFile(contentFile)
    pydrive_retry(file1.Upload)  # Files.create
    assert file1.metadata["name"] == filename

    pydrive_retry(
        file1.FetchContent
    )  # Force download and double check content.
    fileOut = temp_file()
    pydrive_retry(file1.GetContentFile, fileOut)
    assert filecmp.cmp(contentFile, fileOut)

    file1["name"] = newfilename
    file1.SetContentFile(contentFile2)
    pydrive_retry(file1.Upload)  # Files.update
    assert file1.metadata["name"] == newfilename

    fileOut = temp_file()
    pydrive_retry(file1.GetContentFile, fileOut)
    assert filecmp.cmp(contentFile2, fileOut)

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Update_File_Keeps_Filename(service_auth, temp_file):
    # Tests https://github.com/iterative/PyDrive2/issues/272
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("preupdatetestfile")
    contentFile = temp_file("actual_content", "some string")
    contentFile2 = temp_file("actual_content_2", "some string")

    file1["name"] = filename
    file1.SetContentFile(contentFile)
    pydrive_retry(file1.Upload)  # Files.create
    assert file1.metadata["name"] == filename

    same_file = drive.CreateFile({"id": file1["id"]})
    same_file.SetContentFile(contentFile2)
    pydrive_retry(same_file.Upload)  # Files.update
    assert same_file.metadata["name"] == filename

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Update_By_Id(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("preupdatetestfile")
    newfilename = temp_file("updatetestfile")
    content = "hello world!"
    newcontent = "hello new world!"

    file1["name"] = filename
    file1.SetContentString(content)
    pydrive_retry(file1.Upload)  # Files.create

    file2 = drive.CreateFile({"id": file1["id"]})
    file2["name"] = newfilename
    file2.SetContentString(newcontent)
    pydrive_retry(file2.Upload)  # Files.update

    file3 = drive.CreateFile({"id": file1["id"]})
    pydrive_retry(file3.FetchContent)
    assert file3.GetContentString() == newcontent
    assert file3["name"] == newfilename

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Download_Service(service_auth, tmp_path, temp_file):
    """
    Tests that a fresh GoogleDrive object can correctly authenticate
    and download from a file ID.
    """
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file("prepatchtestfile")
    content = "hello world!"

    file1["name"] = filename
    file1.SetContentString(content)
    pydrive_retry(file1.Upload)  # Files.create
    assert file1.metadata["name"] == filename
    fileOut1 = temp_file()
    pydrive_retry(file1.GetContentFile, fileOut1)

    # fresh download-only instance
    auth = GoogleAuth(settings_file_path("default.yaml", tmp_path))
    auth.ServiceAuth()
    drive2 = GoogleDrive(auth)
    file2 = drive2.CreateFile({"id": file1["id"]})
    fileOut2 = temp_file()
    pydrive_retry(file2.GetContentFile, fileOut2)
    assert filecmp.cmp(fileOut1, fileOut2)

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Get_Content_Buffer(service_auth, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    filename = temp_file()
    content = "hello world!\ngoodbye, cruel world!"
    file1["name"] = filename
    file1.SetContentString(content)
    pydrive_retry(file1.Upload)  # Files.create

    buffer1 = pydrive_retry(file1.GetContentIOBuffer)
    assert file1.metadata["name"] == filename
    assert len(buffer1) == len(content)
    assert b"".join(iter(buffer1)).decode("ascii") == content

    buffer2 = pydrive_retry(file1.GetContentIOBuffer, encoding="ascii")
    assert len(buffer2) == len(content)
    assert "".join(iter(buffer2)) == content

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Get_Content_Buffer_resourceKey_missing():
    """404 expected for file secured with resourceKey when not provided."""

    ga = auth_with_resource_key_mock()

    drive = GoogleDrive(ga)
    file1 = drive.CreateFile(
        {
            "id": "0BxphPoRgwhnodHNjS3JESnFNS1E",
        }
    )
    with pytest.raises(ApiRequestError, match="HttpError 404 when requesting"):
        pydrive_retry(file1.GetContentIOBuffer)


def test_Files_Get_Content_Buffer_resourceKey():
    """End to end scenario with real file."""
    ga = auth_with_resource_key_mock()
    drive = GoogleDrive(ga)
    file1 = drive.CreateFile(
        {
            "id": "0BxphPoRgwhnodHNjS3JESnFNS1E",
            "resourceKey": "0-vjzOveuin3fnf4LUlfsD3A",
        }
    )

    buffer1 = pydrive_retry(file1.GetContentIOBuffer)

    assert len(buffer1) == 12


@pytest.mark.manual
def test_Files_Get_Content_Buffer_resourceKey_missing_real(service_auth):
    """
    404 expected for file secured with resourceKey when not provided.
    End to end scenario with real public file.
    """
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile(
        {
            "id": "0BxphPoRgwhnodHNjS3JESnFNS1E",
        }
    )
    with pytest.raises(ApiRequestError, match="HttpError 404 when requesting"):
        pydrive_retry(file1.GetContentIOBuffer)


@pytest.mark.manual
def test_Files_Get_Content_Buffer_resourceKey_real(service_auth):
    """End to end scenario with real public file."""
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile(
        {
            "id": "0BxphPoRgwhnodHNjS3JESnFNS1E",
            "resourceKey": "0-vjzOveuin3fnf4LUlfsD3A",
        }
    )

    buffer1 = pydrive_retry(file1.GetContentIOBuffer)

    assert len(buffer1) == 6128902


def test_Files_Get_Content_File_resourceKey_missing(temp_file):
    """404 expected for file secured with resourceKey when not provided."""
    ga = auth_with_resource_key_mock()
    drive = GoogleDrive(ga)
    file1 = drive.CreateFile(
        {
            "id": "0BxphPoRgwhnodHNjS3JESnFNS1E",
        }
    )
    fileOut = temp_file()
    with pytest.raises(ApiRequestError, match="HttpError 404 when requesting"):
        pydrive_retry(file1.GetContentFile, fileOut)


def test_Files_Get_Content_File_resourceKey(temp_file):
    ga = auth_with_resource_key_mock()
    drive = GoogleDrive(ga)
    file1 = drive.CreateFile(
        {
            "id": "0BxphPoRgwhnodHNjS3JESnFNS1E",
            "resourceKey": "0-vjzOveuin3fnf4LUlfsD3A",
        }
    )

    fileOut = temp_file()
    pydrive_retry(file1.GetContentFile, fileOut)

    with open(fileOut, "rb") as f:
        assert len(f.read()) == 12


def test_Files_Fetch_Metadata_resourceKey_missing():
    """404 expected for file secured with resourceKey when not provided."""
    ga = auth_with_resource_key_mock()
    drive = GoogleDrive(ga)
    file1 = drive.CreateFile(
        {
            "id": "0BxphPoRgwhnodHNjS3JESnFNS1E",
        }
    )
    with pytest.raises(ApiRequestError, match="HttpError 404 when requesting"):
        pydrive_retry(file1.FetchMetadata)


def test_Files_Fetch_Metadata_resourceKey():
    ga = auth_with_resource_key_mock()
    drive = GoogleDrive(ga)
    file1 = drive.CreateFile(
        {
            "id": "0BxphPoRgwhnodHNjS3JESnFNS1E",
            "resourceKey": "0-vjzOveuin3fnf4LUlfsD3A",
        }
    )

    pydrive_retry(file1.FetchMetadata)

    assert file1.metadata["name"] == "N48E012.zip"


def test_Upload_Download_Empty_File(service_auth, tmp_path, temp_file):
    filename = os.path.join(tmp_path, str(time()))
    create_file(filename, "")

    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    file1.SetContentFile(filename)
    pydrive_retry(file1.Upload)

    fileOut1 = temp_file()
    pydrive_retry(file1.GetContentFile, fileOut1)
    assert os.path.getsize(fileOut1) == 0

    delete_uploaded_files(drive, [file1["id"]])


def test_Upload_Download_Empty_String(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    file1.SetContentString("")
    pydrive_retry(file1.Upload)

    assert pydrive_retry(file1.GetContentString) == ""

    # Force download and double check content
    pydrive_retry(file1.FetchContent)
    assert file1.GetContentString() == ""

    # Download file from id
    file2 = drive.CreateFile({"id": file1["id"]})
    pydrive_retry(file2.FetchContent)
    assert file2.GetContentString() == ""

    delete_uploaded_files(drive, [file1["id"]])


# Tests for Trash/UnTrash/Delete.
# ===============================


def test_Files_Trash_File(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)
    assert not file1.metadata["trashed"]

    # Download to verify non-trashed state on GDrive.
    file2 = drive.CreateFile({"id": file1["id"]})
    pydrive_retry(file2.FetchMetadata)
    assert not file2.metadata["trashed"]

    pydrive_retry(file1.Trash)
    assert file1.metadata["trashed"]

    pydrive_retry(file2.FetchMetadata)
    assert file2.metadata["trashed"]

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Trash_File_Just_ID(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)
    assert not file1.metadata["trashed"]

    # Trash file by ID.
    file2 = drive.CreateFile({"id": file1["id"]})
    pydrive_retry(file2.Trash)

    # Verify trashed by downloading metadata.
    pydrive_retry(file1.FetchMetadata)
    assert file1.metadata["trashed"]

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_UnTrash_File(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)
    pydrive_retry(file1.Trash)
    assert file1.metadata["trashed"]

    # Verify that file is trashed by downloading metadata.
    file2 = drive.CreateFile({"id": file1["id"]})
    pydrive_retry(file2.FetchMetadata)
    assert file2.metadata["trashed"]

    # Un-trash the file, and assert local metadata is updated correctly.
    pydrive_retry(file1.UnTrash)
    assert not file1.metadata["trashed"]

    # Re-fetch the metadata, and assert file un-trashed on GDrive.
    pydrive_retry(file2.FetchMetadata)
    assert not file2.metadata["trashed"]

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_UnTrash_File_Just_ID(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)
    pydrive_retry(file1.Trash)
    assert file1.metadata["trashed"]

    file2 = drive.CreateFile({"id": file1["id"]})
    pydrive_retry(file2.UnTrash)  # UnTrash without fetching metadata.

    pydrive_retry(file1.FetchMetadata)
    assert not file1.metadata["trashed"]

    delete_uploaded_files(drive, [file1["id"]])


def test_Files_Delete_File(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)
    file2 = drive.CreateFile({"id": file1["id"]})

    pydrive_retry(file1.Delete)

    with pytest.raises(ApiRequestError):
        pydrive_retry(file2.FetchMetadata)


def test_Files_Delete_File_Just_ID(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)
    file2 = drive.CreateFile({"id": file1["id"]})

    pydrive_retry(file2.Delete)

    with pytest.raises(ApiRequestError):
        pydrive_retry(file1.FetchMetadata)


# Tests for Permissions.
# ======================


def test_Files_FetchMetadata_Fields(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)

    assert "permissions" not in file1

    pydrive_retry(file1.FetchMetadata, "permissions")
    assert "permissions" in file1
    pydrive_retry(file1.Delete)


def test_Files_FetchAllMetadata_Fields(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)

    pydrive_retry(file1.FetchMetadata, fetch_all=True)
    assert "hasThumbnail" in file1
    assert "thumbnailVersion" in file1
    assert "permissions" in file1
    pydrive_retry(file1.Delete)


def test_Files_Insert_Permission(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)

    # Verify only one permission before inserting permission.
    permissions = pydrive_retry(file1.GetPermissions)
    assert len(permissions) == 1
    assert len(file1["permissions"]) == 1

    # Insert the permission.
    permission = pydrive_retry(
        file1.InsertPermission,
        {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
    )
    assert permission
    assert len(file1["permissions"]) == 2
    assert "anyone" in [p["type"] for p in file1["permissions"]]

    permissions = pydrive_retry(file1.GetPermissions)
    assert len(file1["permissions"]) == 2
    assert "anyone" in [p["type"] for p in file1["permissions"]]
    assert "anyone" in [p["type"] for p in permissions]

    # Verify remote changes made.
    file2 = drive.CreateFile({"id": file1["id"]})
    permissions = pydrive_retry(file2.GetPermissions)
    assert len(permissions) == 2
    assert "anyone" in [p["type"] for p in permissions]

    pydrive_retry(file1.Delete)


def test_Files_Get_Permissions(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)

    assert "permissions" not in file1

    permissions = pydrive_retry(file1.GetPermissions)
    assert permissions is not None
    assert "permissions" in file1

    pydrive_retry(file1.Delete)


def test_Files_Delete_Permission(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)
    pydrive_retry(
        file1.InsertPermission,
        {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
    )
    permissions = pydrive_retry(file1.GetPermissions)
    assert len(permissions) == 2
    assert len(file1["permissions"]) == 2

    public_id = next(p["id"] for p in permissions if p["type"] == "anyone")
    pydrive_retry(file1.DeletePermission, public_id)
    assert len(file1["permissions"]) == 1

    # Verify remote changes made.
    file2 = drive.CreateFile({"id": file1["id"]})
    permissions = pydrive_retry(file2.GetPermissions)
    assert len(permissions) == 1

    pydrive_retry(file1.Delete)


def test_Files_Delete_Permission_Invalid(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)

    with pytest.raises(ApiRequestError):
        pydrive_retry(file1.DeletePermission, "invalid id")

    pydrive_retry(file1.Delete)


def test_Files_Get_Revisions(service_auth):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()
    pydrive_retry(file1.Upload)

    assert "revisions" not in file1

    revisions = pydrive_retry(file1.GetRevisions)
    assert revisions is not None
    assert "revisions" in file1

    pydrive_retry(file1.Delete)


def test_ApiRequestError_HttpError_Propagation(service_auth):
    file = GoogleDrive(service_auth).CreateFile()
    pydrive_retry(file.Upload)
    try:
        with pytest.raises(ApiRequestError) as raised:
            pydrive_retry(file.DeletePermission, "invalid id")
    finally:
        pydrive_retry(file.Delete)
    exc = raised.value
    assert exc.args and isinstance(exc.args[0], errors.HttpError)
    assert exc.error is not None
    # Validating for HttpError 404 "Permission not found: invalid id"
    assert exc.error["code"] == 404


def test_GFile_Conversion_Lossless_String(service_auth, request, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = drive.CreateFile()

    # Upload a string, and convert into Google Doc format.
    test_string = "Generic, non-exhaustive ASCII test string."
    file1.SetContentString(test_string)
    file1["mimeType"] = "application/vnd.google-apps.document"
    pydrive_retry(file1.Upload, media_mime_type="text/plain")

    request.addfinalizer(lambda: pydrive_retry(file1.Delete))

    # A plain-text Google Docs export includes a UTF-8 BOM.
    downloaded_string = file1.GetContentString(
        mimetype="text/plain", remove_bom=True
    )
    assert test_string == downloaded_string

    # Download content into file and ensure that file content matches original
    # content string.
    downloaded_file_name = temp_file()
    pydrive_retry(
        file1.GetContentFile,
        downloaded_file_name,
        mimetype="text/plain",
        remove_bom=True,
    )
    downloaded_string = Path(downloaded_file_name).read_text()
    assert test_string == downloaded_string


# Tests for GDrive conversion.
# ============================


@pytest.fixture
def uploaded_document(service_auth, temp_file):
    content = "Generic, non-exhaustive\n ASCII test string."
    file = GoogleDrive(service_auth).CreateFile(
        {"mimeType": "application/vnd.google-apps.document"}
    )
    file.SetContentFile(temp_file("source", content))
    pydrive_retry(file.Upload, media_mime_type="text/plain")
    yield file, test_util.StripNewlines(content)
    pydrive_retry(file.Delete)


def test_GFile_Conversion_Remove_BOM(temp_file, uploaded_document):
    file1, original_file_content = uploaded_document
    downloaded_file_name = temp_file("export")
    # Download as string.
    downloaded_content_no_bom = file1.GetContentString(
        mimetype="text/plain", remove_bom=True
    )
    downloaded_content_no_bom = test_util.StripNewlines(
        downloaded_content_no_bom
    )
    assert original_file_content == downloaded_content_no_bom

    # Download as file.
    pydrive_retry(file1.GetContentFile, downloaded_file_name, remove_bom=True)
    downloaded_content = Path(downloaded_file_name).read_text()
    downloaded_content = test_util.StripNewlines(downloaded_content)
    assert original_file_content == downloaded_content


def test_Gfile_Conversion_Add_Remove_BOM(uploaded_document):
    """Switch between the exported text with and without the BOM."""
    file1, _ = uploaded_document
    content_bom = file1.GetContentString(mimetype="text/plain")
    content_no_bom = file1.GetContentString(
        mimetype="text/plain", remove_bom=True
    )
    content_bom_2 = file1.GetContentString(mimetype="text/plain")

    assert content_bom == content_bom_2
    assert content_bom == "\ufeff" + content_no_bom

    buffer_bom = pydrive_retry(
        file1.GetContentIOBuffer,
        mimetype="text/plain",
        encoding="utf-8",
    )
    buffer_bom = "".join(iter(buffer_bom))
    assert content_bom == buffer_bom

    buffer_no_bom = pydrive_retry(
        file1.GetContentIOBuffer,
        mimetype="text/plain",
        remove_bom=True,
        encoding="utf-8",
    )
    buffer_no_bom = "".join(iter(buffer_no_bom))
    assert content_no_bom == buffer_no_bom


# Setup for concurrent upload testing.
# =====================================


def _parallel_uploader(
    service_auth, temp_file, num_of_uploads, num_of_workers
):
    """
    :returns: list[str] of file IDs
    """
    drive = GoogleDrive(service_auth)
    thread_pool = ThreadPoolExecutor(max_workers=num_of_workers)
    first_file = temp_file("first_file", "some string")
    second_file = temp_file("second_file", "another string")

    # Create list of gdrive_files.
    upload_files = []
    remote_name = test_util.CreateRandomFileName()
    for i in range(num_of_uploads):
        file_name = first_file if i % 2 == 0 else second_file
        up_file = drive.CreateFile()
        up_file["name"] = remote_name
        up_file.SetContentFile(file_name)
        upload_files.append(up_file)

    # Ensure there are no files with the random file name.
    files = pydrive_retry(
        lambda: drive.ListFile(
            param={"q": f"name = '{remote_name}' and trashed = false"}
        ).GetList()
    )
    assert len(files) == 0

    # Submit upload jobs to ThreadPoolExecutor.
    futures = []
    for up_file in upload_files:
        futures.append(thread_pool.submit(pydrive_retry, up_file.Upload))

    # Ensure that all threads a) return, and b) encountered no exceptions.
    for future in as_completed(futures):
        assert future.exception() is None
    thread_pool.shutdown()

    file_ids = [file["id"] for file in upload_files]
    assert len(set(file_ids)) == num_of_uploads

    def check_uploaded_files():
        # A successful upload can take time to appear in title searches.
        files = drive.ListFile(
            param={"q": f"name = '{remote_name}' and trashed = false"}
        ).GetList()
        if len(files) < num_of_uploads:
            raise test_util.PyDriveRetriableError(
                f"Drive lists {len(files)} of {num_of_uploads} uploads"
            )
        assert sorted([file["id"] for file in files]) == sorted(file_ids)

    pydrive_retry(check_uploaded_files)
    return file_ids


def _parallel_downloader(service_auth, temp_file, file_ids, num_of_workers):
    drive = GoogleDrive(service_auth)
    thread_pool = ThreadPoolExecutor(max_workers=num_of_workers)

    # Create list of gdrive_files.
    download_files = []
    for file_id in file_ids:
        file1 = drive.CreateFile({"id": file_id})
        file1["name"] = temp_file()
        download_files.append(file1)

    # Ensure files don't exist yet.
    for file_obj in download_files:
        assert not delete_file(file_obj["name"])

    # Submit upload jobs to ThreadPoolExecutor.
    futures = []
    for file_obj in download_files:
        futures.append(
            thread_pool.submit(
                pydrive_retry, file_obj.GetContentFile, file_obj["name"]
            )
        )

    # Ensure that all threads a) return, and b) encountered no exceptions.
    for future in as_completed(futures):
        assert future.exception() is None
    thread_pool.shutdown()

    # Ensure all files were downloaded.
    for file_obj in download_files:
        assert delete_file(file_obj["name"])

    # Remove uploaded files.
    delete_uploaded_files(drive, file_ids)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="timeout_decorator doesn't support Windows",
)
@timeout_decorator.timeout(320)
def test_Parallel_Insert_File_Passed_HTTP(service_auth, temp_file):
    files = _parallel_uploader(service_auth, temp_file, FILE_UPLOAD_COUNT, 10)
    _parallel_downloader(service_auth, temp_file, files, 10)


# Tests for Copy file.
# ====================


def test_CopyFileSameFolder(service_auth, temp_file):
    drive = GoogleDrive(service_auth)

    content = "hello world!"

    # create a temp file and set it's content to a known string
    file1 = drive.CreateFile()
    filename = temp_file("copytestfile", content=content)
    file1["name"] = filename
    file1.SetContentFile(filename)
    pydrive_retry(file1.Upload)

    # copy the file
    file2 = pydrive_retry(file1.Copy, new_name="copytestfile_copy")

    assert file2 is not None

    pydrive_retry(file2.FetchContent)
    # assert that the content of the copied file is the same as the original (file1)
    assert file2.GetContentString() == content

    delete_uploaded_files(drive, [file1["id"], file2["id"]])


def test_CopyFileDifferentFolder(service_auth, temp_file):
    drive = GoogleDrive(service_auth)

    content = "hello world!"

    # create a temp file and set it's content to a known string
    file1 = drive.CreateFile()
    filename = temp_file("copytestfile", content=content)
    file1["name"] = filename
    file1.SetContentFile(filename)
    pydrive_retry(file1.Upload)

    # create a temp directory
    temp_dir = pydrive_retry(
        drive.CreateFile,
        {
            "name": "temp_dir",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [file1["parents"][0]],
        },
    )
    pydrive_retry(temp_dir.Upload)

    # copy the file into the new folder
    file2 = pydrive_retry(
        file1.Copy, target_folder=temp_dir, new_name="copytestfile_copy"
    )

    assert file2 is not None

    pydrive_retry(file2.FetchContent)
    # assert that the content of the copied file is the same as the original (file1)
    assert file2.GetContentString() == content

    files = pydrive_retry(
        lambda: drive.ListFile(
            {"q": f"'{temp_dir['id']}' in parents"}
        ).GetList()
    )
    assert "copytestfile_copy" in [f["name"] for f in files]

    delete_uploaded_files(drive, [file1["id"], file2["id"], temp_dir["id"]])
