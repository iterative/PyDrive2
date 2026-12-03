"""The filesystem against real Drive, mounted on a folder ID as DVC uses it."""

import errno
import functools
import hashlib
import os
import unicodedata
import uuid

import fsspec
import pytest
from googleapiclient.http import MediaIoBaseUpload

import pydrive2.files
from pydrive2.drive import GoogleDrive
from pydrive2.fs import GDriveFileSystem
from pydrive2.test.test_util import pydrive_retry

pytestmark = pytest.mark.drive

FOLDER = "application/vnd.google-apps.folder"


def create_folder(service_auth, name, parent=None):
    folder = GoogleDrive(service_auth).CreateFile(
        {"name": name, "mimeType": FOLDER}
        | ({"parents": [parent]} if parent else {})
    )
    pydrive_retry(folder.Upload)
    return folder["id"]


@pytest.fixture(scope="module")
def module_folder(service_auth):
    folder_id = create_folder(service_auth, uuid.uuid4().hex)
    yield folder_id
    pydrive_retry(
        GoogleDrive(service_auth).CreateFile({"id": folder_id}).Delete
    )


@pytest.fixture
def root(service_auth, module_folder):
    """A new folder for one test, used as the filesystem root by its ID."""
    return create_folder(service_auth, uuid.uuid4().hex, module_folder)


def filesystem(service_auth, root, **options):
    """A new filesystem instance, with nothing cached from another one."""
    return GDriveFileSystem(
        root, service_auth, skip_instance_cache=True, **options
    )


def content_on_drive(service_auth, file_id):
    file = GoogleDrive(service_auth).CreateFile({"id": file_id})
    return b"".join(pydrive_retry(file.GetContentIOBuffer))


def ids_in(service_auth, folder_id):
    query = f"'{folder_id}' in parents"
    listing = GoogleDrive(service_auth).ListFile({"q": query})
    return {
        item["name"]: item["id"] for item in pydrive_retry(listing.GetList)
    }


def test_names_that_differ_only_in_case_are_two_files(service_auth, root):
    fs = filesystem(service_auth, root)
    fs.pipe_file(f"{root}/Report.txt", b"upper")
    fs.pipe_file(f"{root}/report.txt", b"lower")

    reader = filesystem(service_auth, root)
    assert sorted(reader.ls(root)) == [
        f"{root}/Report.txt",
        f"{root}/report.txt",
    ]
    assert reader.cat_file(f"{root}/Report.txt") == b"upper"
    assert reader.cat_file(f"{root}/report.txt") == b"lower"
    reader.rm_file(f"{root}/Report.txt")
    after = filesystem(service_auth, root)
    assert after.ls(root) == [f"{root}/report.txt"]
    assert after.cat_file(f"{root}/report.txt") == b"lower"


NAMES = [
    "it's.txt",
    "back\\slash.txt",
    "two  spaces.txt",
    unicodedata.normalize("NFC", "café.txt"),
    # macOS hands put() its file names in this form.
    unicodedata.normalize("NFD", "naïve.txt"),
    "日本語.txt",
]


@pytest.mark.parametrize("name", NAMES, ids=ascii)
def test_name_with_quotes_slashes_spaces_or_accents_round_trips(
    service_auth, root, name
):
    data = name.encode()
    filesystem(service_auth, root).pipe_file(f"{root}/{name}", data)

    reader = filesystem(service_auth, root)
    assert reader.ls(root) == [f"{root}/{name}"]
    assert reader.cat_file(f"{root}/{name}") == data


def test_checksum_and_size_are_those_of_the_bytes(service_auth, root):
    data = os.urandom(1000)
    path = f"{root}/data.bin"
    filesystem(service_auth, root).pipe_file(path, data)

    reader = filesystem(service_auth, root)
    expected = {"size": len(data), "checksum": hashlib.md5(data).hexdigest()}
    info = reader.info(path)
    (listed,) = reader.ls(root, detail=True)
    found = reader.find(root, detail=True)[path]
    for entry in (info, listed, found):
        assert {key: entry[key] for key in expected} == expected


def test_files_and_folders_under_a_folder_id_root(service_auth, root):
    fs = filesystem(service_auth, root)
    fs.makedirs(f"{root}/a/b")
    fs.pipe_file(f"{root}/a/b/x.txt", b"line one\nline two\n")
    url = f"gdrive://{root}/a/b/x.txt"
    with fsspec.open(url, "rt", google_auth=service_auth) as stream:
        assert stream.readline() == "line one\n"
    fs.cp_file(f"{root}/a/b/x.txt", f"{root}/a/y.txt")
    fs.mv(f"{root}/a/y.txt", f"{root}/z.txt")

    reader = filesystem(service_auth, root)
    # Drive lists in its own order.
    assert sorted(reader.ls(root)) == [f"{root}/a/", f"{root}/z.txt"]
    assert reader.find(root) == [f"{root}/a/b/x.txt", f"{root}/z.txt"]
    assert {path: files for path, _, files in reader.walk(root)} == {
        root: ["z.txt"],
        f"{root}/a": [],
        f"{root}/a/b": ["x.txt"],
    }
    assert reader.info(f"{root}/a")["type"] == "directory"
    assert reader.cat_file(f"{root}/z.txt") == b"line one\nline two\n"

    reader.rm_file(f"{root}/a/b/x.txt")
    reader.rmdir(f"{root}/a/b")
    assert filesystem(service_auth, root).find(root, withdirs=True) == [
        root,
        f"{root}/a",
        f"{root}/z.txt",
    ]


def test_rmdir_for_good_refuses_a_folder_whose_files_are_in_the_trash(
    service_auth, root
):
    fs = filesystem(service_auth, root)
    fs.pipe_file(f"{root}/d/x.txt", b"x")
    fs.rm_file(f"{root}/d/x.txt")  # to the trash
    folder_id = ids_in(service_auth, root)["d"]
    file_id = ids_in(service_auth, folder_id)["x.txt"]

    for_good = filesystem(service_auth, root, trash_only=False)
    with pytest.raises(OSError) as error:
        for_good.rmdir(f"{root}/d")
    assert error.value.errno == errno.ENOTEMPTY
    # The trashed file can still be restored.
    assert content_on_drive(service_auth, file_id) == b"x"

    filesystem(service_auth, root).rmdir(f"{root}/d")
    assert not filesystem(service_auth, root).exists(f"{root}/d")


@pytest.fixture
def small_upload_chunks(monkeypatch):
    """Send resumable uploads in 256 KiB parts, as large files go."""
    monkeypatch.setattr(
        pydrive2.files,
        "MediaIoBaseUpload",
        functools.partial(MediaIoBaseUpload, chunksize=256 * 1024),
    )


def test_put_file_in_several_parts_stores_every_byte(
    service_auth, root, small_upload_chunks, tmp_path
):
    data = os.urandom(2 * 1024 * 1024)
    source = tmp_path / "source"
    source.write_bytes(data)
    progress = fsspec.Callback()
    fs = filesystem(service_auth, root)

    fs.put_file(str(source), f"{root}/big.bin", callback=progress)

    assert (progress.size, progress.value) == (len(data), len(data))
    assert filesystem(service_auth, root).cat_file(f"{root}/big.bin") == data


def test_update_of_a_large_file_in_several_parts_replaces_every_byte(
    service_auth, root, small_upload_chunks, tmp_path
):
    drive = GoogleDrive(service_auth)
    file = drive.CreateFile({"name": "big.bin", "parents": [root]})
    file.SetContentString("small")
    pydrive_retry(file.Upload)
    data = os.urandom(2 * 1024 * 1024)
    source = tmp_path / "source"
    source.write_bytes(data)

    update = drive.CreateFile({"id": file["id"]})
    update.SetContentFile(str(source))
    pydrive_retry(update.Upload)

    assert content_on_drive(service_auth, file["id"]) == data


def test_write_larger_than_the_memory_buffer_stores_every_byte(
    service_auth, root, monkeypatch
):
    fs = filesystem(service_auth, root)
    # Beyond this size the writer buffers in a temporary file.
    monkeypatch.setattr(fs, "blocksize", 1024 * 1024)
    data = os.urandom(3 * 1024 * 1024)
    with fs.open(f"{root}/spilled.bin", "wb") as stream:
        for start in range(0, len(data), 100_000):
            stream.write(data[start : start + 100_000])

    assert (
        filesystem(service_auth, root).cat_file(f"{root}/spilled.bin") == data
    )


def test_moving_a_folder_moves_what_is_in_it(service_auth, root):
    fs = filesystem(service_auth, root)
    fs.pipe_file(f"{root}/old/sub/x.txt", b"x")
    fs.makedirs(f"{root}/other")

    fs.mv(f"{root}/old", f"{root}/other/new")

    reader = filesystem(service_auth, root)
    assert reader.find(root) == [f"{root}/other/new/sub/x.txt"]
    assert reader.cat_file(f"{root}/other/new/sub/x.txt") == b"x"


def test_moving_a_file_onto_a_folder_puts_it_in_the_folder(service_auth, root):
    fs = filesystem(service_auth, root)
    fs.pipe_file(f"{root}/x.txt", b"x")
    fs.makedirs(f"{root}/dir")

    fs.mv(f"{root}/x.txt", f"{root}/dir")

    assert filesystem(service_auth, root).find(root) == [f"{root}/dir/x.txt"]


def test_moving_a_folder_into_itself_raises_and_changes_nothing(
    service_auth, root
):
    fs = filesystem(service_auth, root)
    fs.pipe_file(f"{root}/d/sub/x.txt", b"x")

    with pytest.raises(OSError):
        fs.mv(f"{root}/d", f"{root}/d/sub/inner")

    assert filesystem(service_auth, root).find(root) == [f"{root}/d/sub/x.txt"]
