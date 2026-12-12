"""The filesystem against real Drive, mounted on a folder ID as DVC uses it."""

import errno
import hashlib
import os
import unicodedata
import uuid

import fsspec
import pytest

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import FOLDER_MIME_TYPE
from pydrive2.fs import GDriveFileSystem
from pydrive2.test.test_util import (
    SHARED_DRIVE_FOLDER_PREFIX,
    auth_test_settings,
    pydrive_retry,
    remove_old_shared_drive_folders,
    upload_in_parts,
)

pytestmark = pytest.mark.drive

PART = 256 * 1024


def create_folder(service_auth, name, parent):
    folder = GoogleDrive(service_auth).CreateFile(
        {"name": name, "mimeType": FOLDER_MIME_TYPE, "parents": [parent]}
    )
    pydrive_retry(folder.Upload)
    return folder["id"]


@pytest.fixture(scope="module")
def module_folder(service_auth, run_folder):
    return create_folder(service_auth, uuid.uuid4().hex, run_folder["id"])


@pytest.fixture
def root(service_auth, module_folder):
    """A new folder for one test, used as the filesystem root by its ID."""
    return create_folder(service_auth, uuid.uuid4().hex, module_folder)


def filesystem(service_auth, root, **options):
    """A new filesystem instance, with nothing cached from another one."""
    return GDriveFileSystem(
        root, service_auth, skip_instance_cache=True, **options
    )


def ids_in(service_auth, folder_id):
    query = f"'{folder_id}' in parents"
    listing = GoogleDrive(service_auth).ListFile({"q": query})
    return {
        item["name"]: item["id"] for item in pydrive_retry(listing.GetList)
    }


def test_same_named_folder_mounts_isolate_reads_and_removal(
    service_auth, root
):
    first = create_folder(service_auth, "dup", root)
    second = create_folder(service_auth, "dup", root)
    fs = filesystem(service_auth, first)
    fs.pipe_file(f"{first}/file", b"first")
    filesystem(service_auth, second).pipe_file(f"{second}/file", b"second")

    assert fs.cat_file(f"{first}/file") == b"first"
    fs.rm_file(f"{first}/file")

    assert filesystem(service_auth, first).ls(first) == []
    other = filesystem(service_auth, second)
    assert other.cat_file(f"{second}/file") == b"second"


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
    unicodedata.normalize("NFD", "café.txt"),
    "日本語.txt",
]


def test_names_with_quotes_slashes_spaces_or_accents_round_trip(
    service_auth, root
):
    fs = filesystem(service_auth, root)
    for name in NAMES:
        fs.pipe_file(f"{root}/{name}", name.encode())

    reader = filesystem(service_auth, root)
    assert sorted(reader.ls(root)) == sorted(
        f"{root}/{name}" for name in NAMES
    )
    read = {name: reader.cat_file(f"{root}/{name}") for name in NAMES}
    assert read == {name: name.encode() for name in NAMES}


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


def test_url_and_listing_of_a_folder_id_root_show_what_was_written(
    service_auth, root
):
    fs = filesystem(service_auth, root)
    fs.makedirs(f"{root}/a")
    fs.pipe_file(f"{root}/a/x.txt", b"line one\nline two\n")

    url = f"gdrive://{root}/a/x.txt"
    with fsspec.open(url, "rt", google_auth=service_auth) as stream:
        assert stream.readline() == "line one\n"
    reader = filesystem(service_auth, root)
    assert reader.info(root)["type"] == "directory"
    assert reader.ls(root) == [f"{root}/a/"]
    assert reader.find(root, withdirs=True) == [
        root,
        f"{root}/a",
        f"{root}/a/x.txt",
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
    restored = GoogleDrive(service_auth).CreateFile({"id": file_id})
    pydrive_retry(restored.UnTrash)
    pydrive_retry(restored.FetchMetadata, fields="trashed,parents")
    assert (restored["trashed"], restored["parents"]) == (False, [folder_id])

    for_good.rm_file(f"{root}/d/x.txt")
    for_good.rmdir(f"{root}/d")
    assert not filesystem(service_auth, root).exists(f"{root}/d")


@pytest.fixture(scope="module")
def large_payload():
    """Over the one-request upload limit and over a 1 MiB write buffer."""
    return os.urandom(1024 * 1024 + 1)


def test_put_file_in_several_parts_stores_every_byte(
    service_auth, root, large_payload, monkeypatch, tmp_path
):
    uploads = upload_in_parts(monkeypatch, PART)
    source = tmp_path / "source"
    source.write_bytes(large_payload)
    progress = fsspec.Callback()
    fs = filesystem(service_auth, root)

    fs.put_file(str(source), f"{root}/big.bin", callback=progress)

    assert {(u.resumable(), u.chunksize()) for u in uploads} == {(True, PART)}
    size = len(large_payload)
    assert (progress.size, progress.value) == (size, size)
    reader = filesystem(service_auth, root)
    assert reader.cat_file(f"{root}/big.bin") == large_payload


def test_write_larger_than_the_memory_buffer_stores_every_byte(
    service_auth, root, large_payload
):
    fs = filesystem(service_auth, root)
    # The writer keeps up to blocksize bytes in memory, the rest on disk.
    fs.blocksize = 1024 * 1024
    with fs.open(f"{root}/spilled.bin", "wb") as stream:
        for start in range(0, len(large_payload), 100_000):
            stream.write(large_payload[start : start + 100_000])

    reader = filesystem(service_auth, root)
    assert reader.cat_file(f"{root}/spilled.bin") == large_payload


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


@pytest.fixture(
    params=["service", pytest.param("browser", marks=pytest.mark.manual)]
)
def shared_drive_folder(request, tmp_path):
    """Give each run its own folder on the designated shared drive."""
    parent_id = os.getenv("GDRIVE_SHARED_DRIVE_ID", "").strip()
    if not parent_id:
        pytest.skip("Set GDRIVE_SHARED_DRIVE_ID to run shared-drive writes")

    if request.param == "service":
        auth = request.getfixturevalue("service_auth")
    else:
        settings = auth_test_settings("test_oauth_test_03.yaml", tmp_path)
        settings.update(save_credentials=False, get_refresh_token=False)
        auth = GoogleAuth(settings=settings)
        auth.LocalWebserverAuth()

    drive = GoogleDrive(auth)
    parent = drive.CreateFile({"id": parent_id})
    pydrive_retry(
        parent.FetchMetadata,
        fields="id,driveId,mimeType,trashed,capabilities("
        "canAddChildren,canMoveChildrenWithinDrive,canTrashChildren)",
    )
    if (
        parent["mimeType"] != FOLDER_MIME_TYPE
        or parent["trashed"]
        or not parent.get("driveId")
    ):
        pytest.fail("Choose a shared drive or a folder in one")
    for permission in (
        "canAddChildren",
        "canMoveChildrenWithinDrive",
        "canTrashChildren",
    ):
        if not parent["capabilities"].get(permission):
            pytest.fail(f"Shared-drive test account lacks {permission}")

    if os.environ.get("GITHUB_ACTIONS") == "true":
        remove_old_shared_drive_folders(drive, parent["id"], parent["driveId"])

    name = f"{SHARED_DRIVE_FOLDER_PREFIX}{uuid.uuid4().hex}"
    folder = filesystem(auth, parent_id)._gdrive_create_dir(parent_id, name)
    assert folder["id"] not in (parent["id"], parent["driveId"])
    try:
        yield auth, folder["id"]
    finally:
        pydrive_retry(folder.Trash)


def test_shared_drive_writes(shared_drive_folder):
    auth, root = shared_drive_folder
    fs = filesystem(auth, root, trash_only=True)
    source = f"{root}/original.txt"
    copy = f"{root}/copy.txt"
    moved = f"{root}/dest/moved.txt"

    # Check each write through a new filesystem with an empty cache.
    fs.pipe_file(source, b"first")
    reader = filesystem(auth, root)
    original_id = reader._get_item_id(source)
    assert reader.cat_file(source) == b"first"

    fs.pipe_file(source, b"second")
    reader = filesystem(auth, root)
    assert reader.ls(root) == [source]
    assert reader._get_item_id(source) == original_id
    assert reader.cat_file(source) == b"second"

    fs.cp_file(source, copy)
    reader = filesystem(auth, root)
    copy_id = reader._get_item_id(copy)
    assert copy_id != original_id
    assert reader.cat_file(copy) == b"second"

    fs.makedirs(f"{root}/dest")
    fs.mv(copy, moved)
    reader = filesystem(auth, root)
    assert not reader.exists(copy)
    assert reader._get_item_id(moved) == copy_id
    assert reader.cat_file(moved) == b"second"

    fs.rm_file(moved)
    trashed = GoogleDrive(auth).CreateFile({"id": copy_id})
    pydrive_retry(trashed.FetchMetadata, fields="trashed")
    assert trashed["trashed"]
    reader = filesystem(auth, root)
    assert reader.find(root) == [source]
    assert reader.cat_file(source) == b"second"
