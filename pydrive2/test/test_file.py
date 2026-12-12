import filecmp
import hashlib
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import count
from pathlib import Path
from time import time

import pytest
import timeout_decorator
from googleapiclient import errors

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import (
    SHORTCUT_MIME_TYPE,
    ApiRequestError,
    FileNotDownloadableError,
)
from pydrive2.test import test_util
from pydrive2.test.test_util import (
    auth_test_settings,
    create_file,
    delete_file,
    pydrive_retry,
    upload_in_parts,
)

pytestmark = pytest.mark.drive


FILE_UPLOAD_COUNT = 10


@pytest.fixture
def temp_file(tmp_path):
    numbers = count()

    def make(prefix="", content=""):
        filename = os.path.join(tmp_path, f"{prefix}{next(numbers)}")
        if content:
            create_file(filename, content)
        return filename

    return make


def test_Files_Insert(service_auth, new_file, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
    filename = temp_file("firsttestfile")
    file1["name"] = filename
    pydrive_retry(file1.Upload)  # Files.create

    assert file1.metadata["name"] == filename
    file2 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    assert file2["name"] == filename


def test_Files_Insert_Unicode(service_auth, new_file, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
    filename = temp_file("첫번째 파일")
    file1["name"] = filename
    pydrive_retry(file1.Upload)  # Files.create

    assert file1.metadata["name"] == filename
    file2 = drive.CreateFile({"id": file1["id"]})  # Download file from id.
    assert file2["name"] == filename


def test_Files_Insert_Content_String(service_auth, new_file, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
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


def test_Files_Insert_Content_Unicode_String(
    service_auth, new_file, temp_file
):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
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


def test_Files_Insert_Content_File(service_auth, new_file, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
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


def test_Files_Patch(service_auth, new_file, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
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


def test_Files_Patch_By_Id(service_auth, new_file, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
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


@pytest.fixture
def uploaded_file(new_file):
    file = new_file({"name": test_util.CreateRandomFileName()})
    pydrive_retry(file.Upload)
    return file


def stored(service_auth, file_id, fields):
    """What Drive holds for a file now."""
    file = GoogleDrive(service_auth).CreateFile({"id": file_id})
    pydrive_retry(file.FetchMetadata, fields=fields)
    return {field: file.get(field) for field in fields.split(",")}


def test_upload_stores_the_parent_properties_and_modified_time(
    service_auth, new_file, run_folder
):
    metadata = {
        "name": "report",
        "parents": [run_folder["id"]],
        "properties": {"stage": "draft"},
        "appProperties": {"private": "value"},
        "modifiedTime": "2001-02-03T04:05:06.000Z",
    }
    file = new_file(metadata)
    pydrive_retry(file.Upload)
    assert stored(service_auth, file["id"], ",".join(metadata)) == metadata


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
def new_folder(new_file):
    folder = new_file(
        {
            "name": test_util.CreateRandomFileName(),
            "mimeType": "application/vnd.google-apps.folder",
        }
    )
    pydrive_retry(folder.Upload)
    return folder


def test_move_after_a_partial_read_puts_the_file_in_the_new_folder(
    service_auth, new_folder, uploaded_file
):
    uploaded_file["parents"] = [new_folder["id"]]
    pydrive_retry(uploaded_file.FetchMetadata, fields="mimeType")
    pydrive_retry(uploaded_file.Upload)

    assert stored(service_auth, uploaded_file["id"], "parents") == {
        "parents": [new_folder["id"]]
    }


def test_move_back_after_drive_returned_only_the_id_of_the_first_move(
    service_auth, new_folder, uploaded_file
):
    file_id = uploaded_file["id"]
    (original,) = uploaded_file["parents"]
    destination = new_folder["id"]
    pydrive_retry(
        uploaded_file.Upload,
        {"addParents": destination, "removeParents": original, "fields": "id"},
    )
    assert stored(service_auth, file_id, "parents") == {
        "parents": [destination]
    }

    # The first response omitted parents. Reusing the old parent would make
    # moving back to it look like a no-op.
    uploaded_file["parents"] = [original]
    pydrive_retry(uploaded_file.Upload)
    assert stored(service_auth, file_id, "parents") == {"parents": [original]}


@pytest.mark.parametrize(
    ("field", "created", "edited"),
    [
        ("appProperties", {"stage": "draft"}, {"stage": "done"}),
        ("properties", {"owner": "ml"}, {"owner": "ops"}),
    ],
    ids=["appProperties", "properties"],
)
def test_upload_after_an_in_place_edit_of_a_nested_field_stores_the_edit(
    service_auth, new_file, field, created, edited
):
    file = new_file({"name": test_util.CreateRandomFileName(), field: created})
    pydrive_retry(file.Upload)

    read = GoogleDrive(service_auth).CreateFile({"id": file["id"]})
    pydrive_retry(read.FetchMetadata, fields=field)
    (key,) = edited
    read[field][key] = edited[key]
    pydrive_retry(read.Upload)

    assert stored(service_auth, file["id"], field) == {field: edited}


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
    service_auth, new_file, uploaded_file
):
    other = new_file({"name": "other file"})
    pydrive_retry(other.Upload)
    file_id, name = uploaded_file["id"], uploaded_file["name"]

    uploaded_file["id"] = other["id"]
    uploaded_file["name"] = "renamed before the read"
    with pytest.raises(ValueError, match="'id' was changed"):
        uploaded_file.FetchMetadata(fields="mimeType")
    with pytest.raises(ValueError, match="'id' was changed"):
        uploaded_file.Upload()

    assert stored(service_auth, file_id, "name") == {"name": name}
    assert stored(service_auth, other["id"], "name") == {"name": "other file"}


def test_Files_Patch_Skipping_Content(new_file, temp_file):
    file1 = new_file()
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


def test_Files_Update_String(new_file, temp_file):
    file1 = new_file()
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


def test_Files_Update_File(new_file, temp_file):
    file1 = new_file()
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


def test_Files_Update_File_Keeps_Filename(service_auth, new_file, temp_file):
    # Tests https://github.com/iterative/PyDrive2/issues/272
    drive = GoogleDrive(service_auth)
    file1 = new_file()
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


def test_Files_Update_By_Id(service_auth, new_file, temp_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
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


def test_Files_Download_Service(new_file, tmp_path, temp_file):
    """
    Tests that a fresh GoogleDrive object can correctly authenticate
    and download from a file ID.
    """
    file1 = new_file()
    filename = temp_file("prepatchtestfile")
    content = "hello world!"

    file1["name"] = filename
    file1.SetContentString(content)
    pydrive_retry(file1.Upload)  # Files.create
    assert file1.metadata["name"] == filename
    fileOut1 = temp_file()
    pydrive_retry(file1.GetContentFile, fileOut1)

    # fresh download-only instance
    auth = GoogleAuth(settings=auth_test_settings("default.yaml", tmp_path))
    auth.ServiceAuth()
    drive2 = GoogleDrive(auth)
    file2 = drive2.CreateFile({"id": file1["id"]})
    fileOut2 = temp_file()
    pydrive_retry(file2.GetContentFile, fileOut2)
    assert filecmp.cmp(fileOut1, fileOut2)


def test_Files_Get_Content_Buffer(new_file, temp_file):
    file1 = new_file()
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


# A file shared by link before 2021. Drive serves it only with its key to
# an account that has not opened it recently.
LINK_SHARED_FILE = {"id": "0BxphPoRgwhnodHNjS3JESnFNS1E"}
RESOURCE_KEY = "0-vjzOveuin3fnf4LUlfsD3A"


def test_link_shared_file_with_its_resource_key_is_served(service_auth):
    file = GoogleDrive(service_auth).CreateFile(
        dict(LINK_SHARED_FILE, resourceKey=RESOURCE_KEY)
    )
    pydrive_retry(file.FetchMetadata, fields="id")
    # The first kilobyte is enough to show that Drive serves the content.
    stream = pydrive_retry(file.GetContentIOBuffer, chunksize=1024)
    chunk = stream.read()
    assert len(chunk) == 1024
    assert chunk.startswith(b"PK\x03\x04")


def test_Upload_Download_Empty_File(new_file, tmp_path, temp_file):
    filename = os.path.join(tmp_path, str(time()))
    create_file(filename, "")

    file1 = new_file()
    file1.SetContentFile(filename)
    pydrive_retry(file1.Upload)

    fileOut1 = temp_file()
    pydrive_retry(file1.GetContentFile, fileOut1)
    assert os.path.getsize(fileOut1) == 0


def test_Upload_Download_Empty_String(service_auth, new_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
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


# Tests for Trash/UnTrash/Delete.
# ===============================


def test_Files_Trash_File(service_auth, uploaded_file):
    drive = GoogleDrive(service_auth)
    assert not uploaded_file.metadata["trashed"]

    # Download to verify non-trashed state on GDrive.
    file2 = drive.CreateFile({"id": uploaded_file["id"]})
    pydrive_retry(file2.FetchMetadata)
    assert not file2.metadata["trashed"]

    pydrive_retry(uploaded_file.Trash)
    assert uploaded_file.metadata["trashed"]

    pydrive_retry(file2.FetchMetadata)
    assert file2.metadata["trashed"]


def test_Files_Trash_File_Just_ID(service_auth, uploaded_file):
    drive = GoogleDrive(service_auth)
    assert not uploaded_file.metadata["trashed"]

    # Trash file by ID.
    file2 = drive.CreateFile({"id": uploaded_file["id"]})
    pydrive_retry(file2.Trash)

    # Verify trashed by downloading metadata.
    pydrive_retry(uploaded_file.FetchMetadata)
    assert uploaded_file.metadata["trashed"]


def test_Files_UnTrash_File(service_auth, uploaded_file):
    drive = GoogleDrive(service_auth)
    pydrive_retry(uploaded_file.Trash)
    assert uploaded_file.metadata["trashed"]

    # Verify that file is trashed by downloading metadata.
    file2 = drive.CreateFile({"id": uploaded_file["id"]})
    pydrive_retry(file2.FetchMetadata)
    assert file2.metadata["trashed"]

    # Un-trash the file, and assert local metadata is updated correctly.
    pydrive_retry(uploaded_file.UnTrash)
    assert not uploaded_file.metadata["trashed"]

    # Re-fetch the metadata, and assert file un-trashed on GDrive.
    pydrive_retry(file2.FetchMetadata)
    assert not file2.metadata["trashed"]


def test_Files_UnTrash_File_Just_ID(service_auth, uploaded_file):
    drive = GoogleDrive(service_auth)
    pydrive_retry(uploaded_file.Trash)
    assert uploaded_file.metadata["trashed"]

    file2 = drive.CreateFile({"id": uploaded_file["id"]})
    pydrive_retry(file2.UnTrash)  # UnTrash without fetching metadata.

    pydrive_retry(uploaded_file.FetchMetadata)
    assert not uploaded_file.metadata["trashed"]


def test_Files_Delete_File(service_auth, new_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
    pydrive_retry(file1.Upload)
    file2 = drive.CreateFile({"id": file1["id"]})

    pydrive_retry(file1.Delete)

    with pytest.raises(ApiRequestError):
        pydrive_retry(file2.FetchMetadata)


def test_Files_Delete_File_Just_ID(service_auth, new_file):
    drive = GoogleDrive(service_auth)
    file1 = new_file()
    pydrive_retry(file1.Upload)
    file2 = drive.CreateFile({"id": file1["id"]})

    pydrive_retry(file2.Delete)

    with pytest.raises(ApiRequestError):
        pydrive_retry(file1.FetchMetadata)


# Tests for Permissions.
# ======================


def test_Files_FetchMetadata_Fields(uploaded_file):
    assert "permissions" not in uploaded_file

    pydrive_retry(uploaded_file.FetchMetadata, "permissions")
    assert "permissions" in uploaded_file


def test_Files_FetchAllMetadata_Fields(uploaded_file):
    pydrive_retry(uploaded_file.FetchMetadata, fetch_all=True)
    assert "hasThumbnail" in uploaded_file
    assert "thumbnailVersion" in uploaded_file
    assert "permissions" in uploaded_file


def test_Files_Insert_Permission(service_auth, uploaded_file):
    drive = GoogleDrive(service_auth)

    # Verify only one permission before inserting permission.
    permissions = pydrive_retry(uploaded_file.GetPermissions)
    assert len(permissions) == 1
    assert len(uploaded_file["permissions"]) == 1

    # Insert the permission.
    permission = pydrive_retry(
        uploaded_file.InsertPermission,
        {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
    )
    assert permission
    assert len(uploaded_file["permissions"]) == 2
    assert "anyone" in [p["type"] for p in uploaded_file["permissions"]]

    permissions = pydrive_retry(uploaded_file.GetPermissions)
    assert len(uploaded_file["permissions"]) == 2
    assert "anyone" in [p["type"] for p in uploaded_file["permissions"]]
    assert "anyone" in [p["type"] for p in permissions]

    # Verify remote changes made.
    file2 = drive.CreateFile({"id": uploaded_file["id"]})
    permissions = pydrive_retry(file2.GetPermissions)
    assert len(permissions) == 2
    assert "anyone" in [p["type"] for p in permissions]


def test_Files_Get_Permissions(uploaded_file):
    assert "permissions" not in uploaded_file

    permissions = pydrive_retry(uploaded_file.GetPermissions)
    assert permissions is not None
    assert "permissions" in uploaded_file


def test_Files_Delete_Permission(service_auth, uploaded_file):
    drive = GoogleDrive(service_auth)
    pydrive_retry(
        uploaded_file.InsertPermission,
        {"type": "anyone", "role": "reader", "allowFileDiscovery": False},
    )
    permissions = pydrive_retry(uploaded_file.GetPermissions)
    assert len(permissions) == 2
    assert len(uploaded_file["permissions"]) == 2

    public_id = next(p["id"] for p in permissions if p["type"] == "anyone")
    pydrive_retry(uploaded_file.DeletePermission, public_id)
    assert len(uploaded_file["permissions"]) == 1

    # Verify remote changes made.
    file2 = drive.CreateFile({"id": uploaded_file["id"]})
    permissions = pydrive_retry(file2.GetPermissions)
    assert len(permissions) == 1


def test_Files_Delete_Permission_Invalid(uploaded_file):
    with pytest.raises(ApiRequestError):
        pydrive_retry(uploaded_file.DeletePermission, "invalid id")


def test_revisions_match_the_two_uploaded_versions(new_file):
    file = new_file({"name": "versions.txt"})
    versions = {}
    for text in ("first", "second"):
        file.SetContentString(text)
        pydrive_retry(file.Upload, {"fields": "headRevisionId"})
        versions[file["headRevisionId"]] = hashlib.md5(
            text.encode()
        ).hexdigest()

    assert "revisions" not in file
    revisions = pydrive_retry(file.GetRevisions)
    assert file["revisions"] == revisions
    # Drive can commit an upload before a lost response triggers a retry.
    # Check both acknowledged revisions without assuming they are the only two.
    checksums = {rev["id"]: rev["md5Checksum"] for rev in revisions}
    assert len(versions) == 2
    assert versions.items() <= checksums.items()


def test_ApiRequestError_HttpError_Propagation(new_file):
    file = new_file()
    pydrive_retry(file.Upload)
    with pytest.raises(ApiRequestError) as raised:
        pydrive_retry(file.DeletePermission, "invalid id")
    exc = raised.value
    assert exc.args and isinstance(exc.args[0], errors.HttpError)
    assert exc.error is not None
    # Validating for HttpError 404 "Permission not found: invalid id"
    assert exc.error["code"] == 404


def test_GFile_Conversion_Lossless_String(new_file, temp_file):
    file1 = new_file()

    # Upload a string, and convert into Google Doc format.
    test_string = "Generic, non-exhaustive ASCII test string."
    file1.SetContentString(test_string)
    file1["mimeType"] = "application/vnd.google-apps.document"
    pydrive_retry(file1.Upload, media_mime_type="text/plain")

    # A plain-text Google Docs export includes a UTF-8 BOM.
    downloaded_string = pydrive_retry(
        file1.GetContentString, mimetype="text/plain", remove_bom=True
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
def uploaded_document(new_file, temp_file):
    content = "Generic, non-exhaustive\n ASCII test string."
    file = new_file({"mimeType": "application/vnd.google-apps.document"})
    file.SetContentFile(temp_file("source", content))
    pydrive_retry(file.Upload, media_mime_type="text/plain")
    return file, test_util.StripNewlines(content)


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


@pytest.fixture
def uploaded_sheet(new_file):
    file = new_file({"mimeType": "application/vnd.google-apps.spreadsheet"})
    file.SetContentString("a,b\n1,2\n")
    pydrive_retry(file.Upload, media_mime_type="text/csv")
    return file


def test_content_string_by_id_of_a_sheet_as_text_raises_file_not_downloadable(
    service_auth, uploaded_sheet
):
    file = GoogleDrive(service_auth).CreateFile({"id": uploaded_sheet["id"]})
    with pytest.raises(FileNotDownloadableError, match="text/csv"):
        pydrive_retry(file.GetContentString)


def test_content_string_by_id_of_a_sheet_as_csv_is_its_table(
    service_auth, uploaded_sheet
):
    file = GoogleDrive(service_auth).CreateFile({"id": uploaded_sheet["id"]})
    content = pydrive_retry(file.GetContentString, mimetype="text/csv")
    assert content.splitlines() == ["a,b", "1,2"]


def test_updating_a_doc_by_id_discards_the_source_and_reads_the_export(
    service_auth, uploaded_document
):
    document, _ = uploaded_document
    file = GoogleDrive(service_auth).CreateFile({"id": document["id"]})
    file.SetContentString("replacement")
    pydrive_retry(file.Upload, {"fields": "id"}, media_mime_type="text/plain")
    assert file.content is None
    assert file["mimeType"] == "application/vnd.google-apps.document"
    exported = pydrive_retry(file.GetContentString, remove_bom=True)
    assert test_util.StripNewlines(exported) == "replacement"


def test_small_email_round_trips_without_reencoding(
    service_auth, new_file, tmp_path
):
    message = (
        "Subject: café\r\nContent-Transfer-Encoding: 8bit\r\n\r\ncafé\r\n"
    ).encode()
    source = tmp_path / "mail.eml"
    source.write_bytes(message)
    file = new_file()
    file.SetContentFile(source)
    assert file["mimeType"] == "message/rfc822"
    pydrive_retry(file.Upload)

    reader = GoogleDrive(service_auth).CreateFile({"id": file["id"]})
    assert b"".join(pydrive_retry(reader.GetContentIOBuffer)) == message


def test_reading_a_shortcut_by_id_raises_file_not_downloadable(
    service_auth, new_file, uploaded_document
):
    document, _ = uploaded_document
    drive = GoogleDrive(service_auth)
    shortcut = new_file(
        {
            "mimeType": SHORTCUT_MIME_TYPE,
            "shortcutDetails": {"targetId": document["id"]},
        }
    )
    pydrive_retry(shortcut.Upload)
    check_unreadable_by_id(drive, shortcut["id"])


def test_reading_a_folder_by_id_raises_file_not_downloadable(
    service_auth, run_folder
):
    check_unreadable_by_id(GoogleDrive(service_auth), run_folder["id"])


def check_unreadable_by_id(drive, file_id):
    for method in ("GetContentString", "GetContentIOBuffer"):
        file = drive.CreateFile({"id": file_id})
        with pytest.raises(
            FileNotDownloadableError, match="Folders and shortcuts"
        ):
            pydrive_retry(getattr(file, method))


def test_content_file_by_id_of_a_google_doc_exports_pdf(
    service_auth, uploaded_document, tmp_path
):
    document, _ = uploaded_document
    file = GoogleDrive(service_auth).CreateFile({"id": document["id"]})
    path = tmp_path / "doc.pdf"
    pydrive_retry(file.GetContentFile, str(path), mimetype="application/pdf")
    assert path.read_bytes().startswith(b"%PDF")


# Setup for concurrent upload testing.
# =====================================


def _parallel_uploader(
    service_auth, temp_file, new_file, num_of_uploads, num_of_workers
):
    """
    :returns: dict[str, str] mapping uploaded file IDs to expected contents
    """
    drive = GoogleDrive(service_auth)
    first_content = "some string"
    second_content = "another string"
    first_file = temp_file("first_file", first_content)
    second_file = temp_file("second_file", second_content)

    # Create list of gdrive_files.
    upload_files = []
    remote_name = test_util.CreateRandomFileName()
    for i in range(num_of_uploads):
        file_name, content = (
            (first_file, first_content)
            if i % 2 == 0
            else (second_file, second_content)
        )
        up_file = new_file()
        up_file["name"] = remote_name
        up_file.SetContentFile(file_name)
        upload_files.append((up_file, content))

    # Ensure there are no files with the random file name.
    files = pydrive_retry(
        lambda: drive.ListFile(
            param={"q": f"name = '{remote_name}' and trashed = false"}
        ).GetList()
    )
    assert len(files) == 0

    with ThreadPoolExecutor(max_workers=num_of_workers) as pool:
        futures = [
            pool.submit(pydrive_retry, file.Upload) for file, _ in upload_files
        ]
        for future in as_completed(futures):
            future.result()

    expected_contents = {file["id"]: content for file, content in upload_files}
    file_ids = list(expected_contents)
    assert len(file_ids) == num_of_uploads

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
    return expected_contents


def _parallel_downloader(
    service_auth, temp_file, expected_contents, num_of_workers
):
    drive = GoogleDrive(service_auth)

    # Create list of gdrive_files.
    download_files = []
    for file_id, expected in expected_contents.items():
        file1 = drive.CreateFile({"id": file_id})
        file1["name"] = temp_file()
        download_files.append((file1, expected))

    # Ensure files don't exist yet.
    for file_obj, _ in download_files:
        assert not delete_file(file_obj["name"])

    with ThreadPoolExecutor(max_workers=num_of_workers) as pool:
        futures = [
            pool.submit(
                pydrive_retry, file_obj.GetContentFile, file_obj["name"]
            )
            for file_obj, _ in download_files
        ]
        for future in as_completed(futures):
            future.result()

    # Ensure all files were downloaded with their uploaded payloads.
    for file_obj, expected in download_files:
        with open(file_obj["name"], encoding="utf-8") as downloaded:
            assert downloaded.read() == expected
        assert delete_file(file_obj["name"])


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="timeout_decorator doesn't support Windows",
)
@timeout_decorator.timeout(320)
def test_Parallel_Insert_File_Passed_HTTP(service_auth, temp_file, new_file):
    files = _parallel_uploader(
        service_auth, temp_file, new_file, FILE_UPLOAD_COUNT, 10
    )
    _parallel_downloader(service_auth, temp_file, files, 10)


# Tests for Copy file.
# ====================


def test_CopyFileSameFolder(new_file, temp_file):
    content = "hello world!"

    # create a temp file and set it's content to a known string
    file1 = new_file()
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


def test_copy_into_another_folder_keeps_content_under_the_new_name(
    service_auth, new_file, new_folder
):
    source = new_file({"name": "source"})
    source.SetContentString("hello world!")
    pydrive_retry(source.Upload)

    copy = pydrive_retry(
        source.Copy, target_folder=new_folder, new_name="second"
    )
    assert copy.uploaded and copy["id"] != source["id"]
    assert stored(service_auth, copy["id"], "name,parents") == {
        "name": "second",
        "parents": [new_folder["id"]],
    }
    assert pydrive_retry(copy.GetContentString) == "hello world!"


def test_update_of_a_large_file_in_several_parts_replaces_every_byte(
    service_auth, uploaded_file, monkeypatch, tmp_path
):
    part = 256 * 1024
    uploads = upload_in_parts(monkeypatch, part)
    data = os.urandom(1024 * 1024 + 1)
    source = tmp_path / "source"
    source.write_bytes(data)

    drive = GoogleDrive(service_auth)
    update = drive.CreateFile({"id": uploaded_file["id"]})
    update.SetContentFile(str(source))
    pydrive_retry(update.Upload)

    assert {(u.resumable(), u.chunksize()) for u in uploads} == {(True, part)}
    reader = drive.CreateFile({"id": uploaded_file["id"]})
    assert b"".join(pydrive_retry(reader.GetContentIOBuffer)) == data
