"""The filesystem against real Drive after another client changed the folder."""

import uuid

import pytest

from pydrive2.drive import GoogleDrive
from pydrive2.fs import GDriveFileSystem
from pydrive2.test.test_util import pydrive_retry

pytestmark = pytest.mark.drive

FOLDER = "application/vnd.google-apps.folder"


def create(service_auth, parent, name, content=None):
    """Create a file, or a folder without content, as another client would."""
    metadata = {"name": name, "parents": [parent]}
    file = GoogleDrive(service_auth).CreateFile(
        metadata if content is not None else metadata | {"mimeType": FOLDER}
    )
    if content is not None:
        file.SetContentString(content)
    pydrive_retry(file.Upload)
    return file["id"]


@pytest.fixture(scope="module")
def module_folder(service_auth):
    folder_id = create(service_auth, "root", uuid.uuid4().hex)
    yield folder_id
    pydrive_retry(
        GoogleDrive(service_auth).CreateFile({"id": folder_id}).Delete
    )


@pytest.fixture
def root(service_auth, module_folder):
    """A new folder for one test, used as the filesystem root by its ID."""
    return create(service_auth, module_folder, uuid.uuid4().hex)


def filesystem(service_auth, root):
    """A new filesystem instance, with nothing cached from another one."""
    return GDriveFileSystem(root, service_auth, skip_instance_cache=True)


@pytest.fixture
def same_name_files(service_auth, root):
    """Two files named same.txt, the content of each by its Drive ID."""
    return {
        create(service_auth, root, "same.txt", content): content
        for content in ("first", "second file")
    }


def test_name_two_files_share_reads_as_the_file_with_the_lowest_id(
    service_auth, root, same_name_files
):
    lowest = same_name_files[min(same_name_files)]
    path = f"{root}/same.txt"

    fs = filesystem(service_auth, root)
    assert fs.ls(root) == [path, path]
    assert fs.cat_file(path) == lowest.encode()
    assert fs.info(path)["size"] == len(lowest)
    assert fs.find(root, detail=True)[path]["size"] == len(lowest)


def test_rm_file_of_a_name_two_files_share_leaves_the_other_file(
    service_auth, root, same_name_files
):
    other = same_name_files[max(same_name_files)]
    path = f"{root}/same.txt"

    filesystem(service_auth, root).rm_file(path)

    reader = filesystem(service_auth, root)
    assert reader.ls(root) == [path]
    assert reader.cat_file(path) == other.encode()


@pytest.mark.parametrize(
    "invalidate",
    [
        lambda fs, path: fs.invalidate_cache(path),
        lambda fs, path: fs.invalidate_cache(),
    ],
    ids=["the-folder", "everything"],
)
def test_folder_replaced_by_another_client_is_found_after_invalidate_cache(
    service_auth, root, invalidate
):
    fs = filesystem(service_auth, root)
    fs.makedirs(f"{root}/data")
    fs.pipe_file(f"{root}/data/old.txt", b"old")
    assert fs.ls(f"{root}/data") == [f"{root}/data/old.txt"]

    listing = GoogleDrive(service_auth).ListFile({"q": f"'{root}' in parents"})
    (old_folder,) = pydrive_retry(listing.GetList)
    pydrive_retry(old_folder.Trash)
    new_folder = create(service_auth, root, "data")
    create(service_auth, new_folder, "new.txt", "new")

    invalidate(fs, f"{root}/data")
    assert fs.ls(f"{root}/data") == [f"{root}/data/new.txt"]
    assert fs.cat_file(f"{root}/data/new.txt") == b"new"


def test_folder_renamed_by_another_client_is_missing_after_invalidate_cache(
    service_auth, root
):
    fs = filesystem(service_auth, root)
    fs.makedirs(f"{root}/before")
    fs.pipe_file(f"{root}/before/file.txt", b"data")
    assert fs.ls(f"{root}/before") == [f"{root}/before/file.txt"]

    listing = GoogleDrive(service_auth).ListFile({"q": f"'{root}' in parents"})
    (folder,) = pydrive_retry(listing.GetList)
    folder["name"] = "after"
    pydrive_retry(folder.Upload)

    fs.invalidate_cache(f"{root}/before")
    assert not fs.exists(f"{root}/before")
    assert not fs.exists(f"{root}/before/file.txt")
    assert fs.ls(root) == [f"{root}/after/"]
    assert fs.cat_file(f"{root}/after/file.txt") == b"data"
