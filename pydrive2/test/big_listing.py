"""A permanent folder in the CI Drive account with listings too big for one request.

The live tests only read it. Build it once, with ``GDRIVE_USER_CREDENTIALS_DATA``
set, by running ``python -m pydrive2.test.big_listing``. Running it again keeps a
complete folder and replaces an incomplete one.
"""

import json
import tempfile
import time
from pathlib import Path

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.fs import GDriveFileSystem
from pydrive2.test.test_util import auth_test_settings, pydrive_retry

PARENT_NAME = "pydrive2-ci-fixtures"
NAME = "big-v1"
PATH = f"root/{PARENT_NAME}/{NAME}"

# More than the 1,000 entries a listing asks Drive for per page.
FLAT_FILES = 1001
# One more than the folders that one listing query asks about.
TREE_FOLDERS = 51
TREE_FILE = "x.txt"
MARKER = "READY.json"
SHAPE = {"flat": FLAT_FILES, "tree": TREE_FOLDERS}

REBUILD = (
    "Rebuild it with `python -m pydrive2.test.big_listing`, "
    "as pydrive2/test/README.rst describes."
)

# Writes per second, so that the build leaves quota for other CI runs.
WRITE_RATE = 2

_FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"


def flat_name(number):
    return f"f{number:04d}.txt"


def flat_content(number):
    return f"{number}\n".encode()


def tree_folder(number):
    return f"sub_{number:02d}"


def tree_content(number):
    """The folder's own name, so a file listed under another folder shows."""
    return tree_folder(number).encode()


def _children(drive, parent_id, name):
    query = (
        f"'{parent_id}' in parents and name='{name}' and trashed=false"
        f" and mimeType='{_FOLDER_MIME_TYPE}'"
    )
    return pydrive_retry(drive.ListFile({"q": query}).GetList)


def _folder_ids(drive):
    parents = _children(drive, "root", PARENT_NAME)
    return [
        item["id"]
        for parent in parents
        for item in _children(drive, parent["id"], NAME)
    ]


def ready_folder_id(auth):
    """The fixture folder's ID if its marker says it is complete, else None."""
    drive = GoogleDrive(auth)
    found = _folder_ids(drive)
    if len(found) != 1:
        return None
    (folder_id,) = found
    fs = GDriveFileSystem(folder_id, auth, skip_instance_cache=True)
    try:
        marker = json.loads(fs.cat_file(f"{folder_id}/{MARKER}"))
    except (FileNotFoundError, ValueError):
        return None
    return folder_id if marker == SHAPE else None


class _Throttle:
    def __init__(self, rate):
        self.interval = 1 / rate
        self.next = time.monotonic()

    def wait(self, writes=1):
        now = time.monotonic()
        time.sleep(max(0, self.next - now))
        self.next = max(now, self.next) + writes * self.interval


def build(auth):
    """Make the fixture folder complete and return its ID."""
    folder_id = ready_folder_id(auth)
    if folder_id is not None:
        return folder_id

    drive = GoogleDrive(auth)
    # An incomplete earlier build goes, so the path names one folder.
    for stale_id in _folder_ids(drive):
        pydrive_retry(drive.CreateFile({"id": stale_id}).Delete)
    parents = _children(drive, "root", PARENT_NAME)
    if parents:
        parent_id = parents[0]["id"]
    else:
        parent = drive.CreateFile(
            {"name": PARENT_NAME, "mimeType": _FOLDER_MIME_TYPE}
        )
        pydrive_retry(parent.Upload)
        parent_id = parent["id"]
    folder = drive.CreateFile(
        {"name": NAME, "mimeType": _FOLDER_MIME_TYPE, "parents": [parent_id]}
    )
    pydrive_retry(folder.Upload)
    folder_id = folder["id"]

    fs = GDriveFileSystem(
        folder_id, auth, trash_only=False, skip_instance_cache=True
    )
    throttle = _Throttle(WRITE_RATE)
    for number in range(FLAT_FILES):
        throttle.wait()
        fs.pipe_file(
            f"{folder_id}/flat/{flat_name(number)}", flat_content(number)
        )
    for number in range(TREE_FOLDERS):
        # The first file in a folder also creates the folder.
        throttle.wait(writes=2)
        path = f"{folder_id}/tree/{tree_folder(number)}/{TREE_FILE}"
        fs.pipe_file(path, tree_content(number))

    _wait_until_listed(auth, folder_id)
    fs.pipe_file(f"{folder_id}/{MARKER}", json.dumps(SHAPE).encode())
    return folder_id


def _wait_until_listed(auth, folder_id, timeout=600):
    # Drive's search can take a while to list files that were just created.
    deadline = time.monotonic() + timeout
    while True:
        fs = GDriveFileSystem(folder_id, auth, skip_instance_cache=True)
        try:
            flat_count = len(fs.ls(f"{folder_id}/flat"))
        except FileNotFoundError:
            flat_count = 0
        try:
            tree_dirs = fs.ls(f"{folder_id}/tree")
        except FileNotFoundError:
            tree_dirs = []
        tree_files = sum(len(fs.ls(subdir)) for subdir in set(tree_dirs))
        if (flat_count, len(tree_dirs), tree_files) == (
            FLAT_FILES,
            TREE_FOLDERS,
            TREE_FOLDERS,
        ):
            return
        duplicated = (
            flat_count > FLAT_FILES
            or len(tree_dirs) > TREE_FOLDERS
            or tree_files > TREE_FOLDERS
        )
        if duplicated or time.monotonic() > deadline:
            raise RuntimeError(
                f"Listed {flat_count} flat files, "
                f"{len(tree_dirs)} tree folders, and {tree_files} tree files"
            )
        time.sleep(15)


def main():
    with tempfile.TemporaryDirectory() as settings_dir:
        auth = GoogleAuth(
            settings=auth_test_settings("default.yaml", Path(settings_dir))
        )
        auth.ServiceAuth()
        started = time.monotonic()
        folder_id = build(auth)
        minutes = (time.monotonic() - started) / 60
    print(f"Big-listing fixture ready: {PATH} is folder {folder_id}")
    print(f"The build took {minutes:.1f} minutes")


if __name__ == "__main__":
    main()
