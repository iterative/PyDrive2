"""The filesystem against real Drive, on the app data folder."""

import hashlib
import os
import uuid

import pytest

from pydrive2.fs import GDriveFileSystem
from pydrive2.test.test_util import GDRIVE_USER_CREDENTIALS_DATA

pytestmark = pytest.mark.drive


def filesystem(**options):
    """A new filesystem on the app data folder, with nothing cached."""
    return GDriveFileSystem(
        "appDataFolder",
        use_service_account=True,
        client_json=os.environ[GDRIVE_USER_CREDENTIALS_DATA],
        skip_instance_cache=True,
        **options,
    )


@pytest.fixture
def folder():
    path = f"appDataFolder/{uuid.uuid4().hex}"
    filesystem().makedirs(path)
    yield path
    # Drive cannot trash files in the app data folder.
    filesystem(trash_only=False).rm(path, recursive=True)


def test_files_written_to_app_data_read_back_from_a_new_filesystem(folder):
    data = os.urandom(1000)
    fs = filesystem()
    fs.makedirs(f"{folder}/sub")
    fs.pipe_file(f"{folder}/sub/a.bin", data)
    fs.cp_file(f"{folder}/sub/a.bin", f"{folder}/b.bin")
    fs.mv(f"{folder}/b.bin", f"{folder}/sub/c.bin")

    reader = filesystem()
    assert f"{folder}/" in reader.ls("appDataFolder")
    assert reader.ls(folder) == [f"{folder}/sub/"]
    files = [f"{folder}/sub/a.bin", f"{folder}/sub/c.bin"]
    assert sorted(reader.ls(f"{folder}/sub")) == files
    expected = {"size": len(data), "checksum": hashlib.md5(data).hexdigest()}
    found = reader.find(folder, detail=True)
    assert sorted(found) == files
    for entry in [*found.values(), reader.info(files[1])]:
        assert {key: entry[key] for key in expected} == expected
    assert reader.cat_file(files[1]) == data


def test_rm_file_and_rmdir_without_trash_remove_from_app_data(folder):
    fs = filesystem(trash_only=False)
    fs.makedirs(f"{folder}/empty")
    fs.pipe_file(f"{folder}/file.txt", b"data")

    fs.rm_file(f"{folder}/file.txt")
    fs.rmdir(f"{folder}/empty")

    assert filesystem().ls(folder) == []
