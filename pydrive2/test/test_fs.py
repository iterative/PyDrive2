import errno
import gzip
import hashlib
import json
import os
import posixpath
import secrets
import time
import tracemalloc
import uuid
from concurrent import futures
from contextlib import closing
from io import BytesIO, StringIO
from urllib.parse import parse_qsl, urlsplit
from zipfile import ZipFile

import fsspec
import pytest
from fsspec.implementations.local import make_path_posix
from google.auth.transport.requests import AuthorizedSession
from googleapiclient.http import HttpRequest
from urllib3.exceptions import ProtocolError

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import (
    FOLDER_MIME_TYPE,
    SHORTCUT_MIME_TYPE,
    ApiRequestError,
    FileNotDownloadableError,
)
from pydrive2.fs import GDriveFileSystem
from pydrive2.test import big_listing
from pydrive2.test.test_util import (
    GDRIVE_USER_CREDENTIALS_DATA,
    auth_test_settings,
    new_app_data_test_name,
    pydrive_retry,
    remove_old_app_data_items,
)

pytestmark = pytest.mark.drive


@pytest.fixture(scope="module")
def base_folder(service_auth, run_folder):
    return create_on_drive(service_auth, run_folder["id"], uuid.uuid4().hex)


@pytest.fixture(scope="module")
def base_remote_dir(base_folder, run_folder):
    """Mount the same test folder by its Drive ID or by its My Drive path."""
    mount = os.getenv("PYDRIVE2_TEST_FS_MOUNT", "path")
    if mount == "id":
        return base_folder["id"]
    if mount == "path":
        return f"root/{run_folder['name']}/{base_folder['name']}"
    raise ValueError("PYDRIVE2_TEST_FS_MOUNT must be 'path' or 'id'")


@pytest.fixture
def remote_dir(base_remote_dir):
    return base_remote_dir + "/" + str(uuid.uuid4())


@pytest.fixture(scope="module")
def fs_factory(base_remote_dir, service_auth, base_folder):
    GDriveFileSystem.cachable = False

    def _create_fs():
        return GDriveFileSystem(base_remote_dir, service_auth), base_folder

    yield _create_fs

    GDriveFileSystem.cachable = True


@pytest.fixture
def fs(fs_factory):
    return fs_factory()[0]


@pytest.mark.manual
def test_fs_oauth():
    GDriveFileSystem(
        "root",
        client_id="47794215776-cd9ssb6a4vv5otkq6n0iadpgc4efgjb1.apps.googleusercontent.com",
        client_secret="i2gerGA7uBjZbR08HqSOSt9Z",
    )


def test_fs_service_json_file(base_remote_dir, tmp_path):
    creds = auth_test_settings("default.yaml", tmp_path)["service_config"][
        "client_json_file_path"
    ]
    fs = GDriveFileSystem(
        base_remote_dir,
        use_service_account=True,
        client_json_file_path=creds,
    )
    assert fs.info(base_remote_dir)["type"] == "directory"


def test_fs_service_json(base_remote_dir):
    creds = os.environ[GDRIVE_USER_CREDENTIALS_DATA]
    fs = GDriveFileSystem(
        base_remote_dir,
        use_service_account=True,
        client_json=creds,
    )
    assert fs.info(base_remote_dir)["type"] == "directory"


def test_info(fs, remote_dir):
    fs.touch(remote_dir + "/info/a.txt")
    fs.touch(remote_dir + "/info/b.txt")
    details = fs.info(remote_dir + "/info/a.txt")
    assert details["type"] == "file"
    assert details["name"] == remote_dir + "/info/a.txt"
    assert details["size"] == 0
    assert (
        details["checksum"] == fs.info(remote_dir + "/info/b.txt")["checksum"]
    )

    details = fs.info(remote_dir + "/info")
    assert details["type"] == "directory"
    assert details["name"] == remote_dir + "/info/"
    assert "checksum" not in details

    details = fs.info(remote_dir + "/info/")
    assert details["type"] == "directory"
    assert details["name"] == remote_dir + "/info/"


@pytest.fixture
def drive_calls(monkeypatch):
    """The Drive API methods called from now on, once each was answered."""
    calls = []
    execute = HttpRequest.execute

    def record(request, *args, **kwargs):
        result = execute(request, *args, **kwargs)
        calls.append(request.methodId)
        return result

    monkeypatch.setattr(HttpRequest, "execute", record)
    return calls


def assert_only_path_lookups(fs, calls):
    # A cold folder-ID mount first checks which Drive to list.
    if fs.root != "root":
        assert calls[:1] == ["drive.files.get"]
        calls = calls[1:]
    assert set(calls) == {"drive.files.list"}


WRITTEN_ITEMS = [
    pytest.param(
        lambda fs, path: fs.touch(path), ["drive.files.list"], id="file"
    ),
    pytest.param(lambda fs, path: fs.makedirs(path), [], id="folder"),
]


@pytest.mark.parametrize("stat", ["info", "size", "isfile", "isdir"])
@pytest.mark.parametrize(("write", "expected_calls"), WRITTEN_ITEMS)
def test_stat_after_a_write_sends_at_most_the_name_lookup(
    fs, remote_dir, drive_calls, stat, write, expected_calls
):
    path = remote_dir + "/item"
    write(fs, path)
    drive_calls.clear()
    getattr(fs, stat)(path)
    assert drive_calls == expected_calls


def metadata_entry(drive, item_id, path):
    """Read reference metadata directly by ID."""
    item = drive.CreateFile({"id": item_id})
    pydrive_retry(item.FetchMetadata, fields="mimeType,size,md5Checksum")
    size = item.get("size")
    return {
        "name": path,
        "type": "file",
        "size": None if size is None else int(size),
        "checksum": item.get("md5Checksum"),
    }


def test_info_for_a_binary_file_document_and_shortcut_matches_drive(
    fs, service_auth, remote_dir, remote_dir_id
):
    drive = GoogleDrive(service_auth)
    plain = create_on_drive(service_auth, remote_dir_id, "plain.txt", "text")
    doc = drive.CreateFile(
        {
            "name": "doc",
            "parents": [remote_dir_id],
            "mimeType": "application/vnd.google-apps.document",
        }
    )
    pydrive_retry(doc.Upload)
    link = create_shortcut(drive, remote_dir_id, "link", doc["id"])
    for item in (plain, doc, link):
        path = f"{remote_dir}/{item['name']}"
        assert fs.info(path) == metadata_entry(drive, item["id"], path)


def test_move(fs, remote_dir):
    fs.touch(remote_dir + "/a.txt")
    initial_info = fs.info(remote_dir + "/a.txt")

    fs.move(remote_dir + "/a.txt", remote_dir + "/b.txt")
    secondary_info = fs.info(remote_dir + "/b.txt")

    assert not fs.exists(remote_dir + "/a.txt")
    assert fs.exists(remote_dir + "/b.txt")

    initial_info.pop("name")
    secondary_info.pop("name")
    assert initial_info == secondary_info


def test_create_empty_directory(fs, fs_factory, remote_dir):
    path = remote_dir + "/empty/sub"
    fs.makedirs(path)
    other, _ = fs_factory()
    assert other.info(path)["type"] == "directory"
    assert other.ls(path) == []


def test_copy_file_to_new_directory(fs, remote_dir):
    source = remote_dir + "/source"
    target = remote_dir + "/nested/copy"
    fs.pipe_file(source, b"payload")
    fs.cp_file(source, target)
    assert fs.cat_file(target) == b"payload"
    assert fs.cat_file(source) == b"payload"


def test_recursive_copy_copies_nested_files_and_empty_folders(fs, remote_dir):
    source = remote_dir + "/source"
    target = remote_dir + "/target"
    fs.pipe_file(source + "/a.txt", b"a")
    fs.pipe_file(source + "/nested/b.txt", b"b")
    fs.makedirs(source + "/empty")

    fs.copy(source, target, recursive=True)

    assert fs.cat_file(target + "/a.txt") == b"a"
    assert fs.cat_file(target + "/nested/b.txt") == b"b"
    assert fs.isdir(target + "/empty")


def test_invalidating_parent_reloads_replaced_mount(fs, remote_dir):
    mount = remote_dir + "/mount"
    fs.touch(mount + "/before")
    reader = GDriveFileSystem(
        mount, google_auth=fs.client.auth, skip_instance_cache=True
    )
    assert reader.ls(mount) == [mount + "/before"]

    fs.mv(mount, remote_dir + "/original")
    fs.touch(mount + "/after")
    reader.invalidate_cache(remote_dir)
    assert reader.ls(mount) == [mount + "/after"]


def test_folder_id_mount_keeps_the_original_when_its_name_is_reused(
    fs, fs_factory, remote_dir, remote_dir_id, service_auth
):
    by_id = GDriveFileSystem(remote_dir_id, service_auth)
    path = f"{remote_dir_id}/file"
    by_id.pipe_file(path, b"original")

    fs.mv(remote_dir, remote_dir + "-moved")
    fs.pipe_file(remote_dir + "/file", b"replacement")
    by_id.invalidate_cache()

    assert by_id.cat_file(path) == b"original"
    by_id.pipe_file(path, b"updated")
    reader, _ = fs_factory()
    assert reader.cat_file(remote_dir + "-moved/file") == b"updated"
    assert reader.cat_file(remote_dir + "/file") == b"replacement"


def create_on_drive(service_auth, parent_id, name, content=None, **extra):
    """Create a file, or a folder without content, as another client would."""
    file = GoogleDrive(service_auth).CreateFile(
        {"name": name, "parents": [parent_id], **extra}
        | ({"mimeType": FOLDER_MIME_TYPE} if content is None else {})
    )
    if content is not None:
        file.SetContentString(content)
    pydrive_retry(file.Upload)
    return file


def create_shortcut(drive, parent_id, name, target_id):
    link = drive.CreateFile(
        {
            "name": name,
            "parents": [parent_id],
            "mimeType": SHORTCUT_MIME_TYPE,
            "shortcutDetails": {"targetId": target_id},
        }
    )
    pydrive_retry(link.Upload)
    return link


@pytest.fixture
def remote_dir_id(service_auth, fs_factory, remote_dir):
    """Create remote_dir through the core API and return its Drive ID."""
    base_id = fs_factory()[1]["id"]
    name = posixpath.basename(remote_dir)
    return create_on_drive(service_auth, base_id, name)["id"]


def test_folder_renamed_by_another_client_is_missing_after_invalidate_cache(
    service_auth, fs, remote_dir, remote_dir_id
):
    folder = create_on_drive(service_auth, remote_dir_id, "before")
    create_on_drive(service_auth, folder["id"], "file.txt", "data")
    assert fs.ls(f"{remote_dir}/before") == [f"{remote_dir}/before/file.txt"]

    folder["name"] = "after"
    pydrive_retry(folder.Upload)

    fs.invalidate_cache(f"{remote_dir}/before")
    assert not fs.exists(f"{remote_dir}/before")
    assert not fs.exists(f"{remote_dir}/before/file.txt")
    assert fs.ls(remote_dir) == [f"{remote_dir}/after/"]
    assert fs.cat_file(f"{remote_dir}/after/file.txt") == b"data"


def test_rmdir_only_removes_empty_folders(fs, fs_factory, remote_dir):
    path = remote_dir + "/empty"
    fs.makedirs(path)
    with pytest.raises(OSError) as error:
        fs.rmdir(remote_dir)
    assert error.value.errno == errno.ENOTEMPTY
    fs.rmdir(path)
    reader, _ = fs_factory()
    assert reader.exists(remote_dir)
    assert not reader.exists(path)


def test_rm(fs, remote_dir):
    fs.touch(remote_dir + "/a.txt")
    fs.rm(remote_dir + "/a.txt")
    assert not fs.exists(remote_dir + "/a.txt")

    fs.mkdir(remote_dir + "/dir")
    fs.touch(remote_dir + "/dir/a")
    fs.touch(remote_dir + "/dir/b")
    fs.mkdir(remote_dir + "/dir/c/")
    fs.touch(remote_dir + "/dir/c/a")
    fs.rm(remote_dir + "/dir", recursive=True)
    assert not fs.exists(remote_dir + "/dir/c/a")


@pytest.fixture(scope="session")
def app_data_auth(tmp_path_factory):
    settings = auth_test_settings(
        "default.yaml", tmp_path_factory.mktemp("app_data_settings")
    )
    settings["oauth_scope"] = [
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/drive.appdata",
    ]
    auth = GoogleAuth(settings=settings)
    auth.ServiceAuth()
    if os.environ.get("GITHUB_ACTIONS") == "true":
        remove_old_app_data_items(GoogleDrive(auth))
    return auth


def app_data_fs(auth, **options):
    """A new filesystem on the app data folder, with nothing cached."""
    return GDriveFileSystem(
        "appDataFolder", auth, skip_instance_cache=True, **options
    )


@pytest.fixture
def app_data_dir(app_data_auth, request):
    """A new folder in the app data folder, removed for good afterwards."""
    folder = GoogleDrive(app_data_auth).CreateFile(
        {
            "name": new_app_data_test_name(),
            "parents": ["appDataFolder"],
            "mimeType": FOLDER_MIME_TYPE,
        }
    )
    pydrive_retry(folder.Upload)
    request.addfinalizer(lambda: pydrive_retry(folder.Delete))
    return f"appDataFolder/{folder['name']}"


def test_files_written_to_app_data_read_back_from_a_new_filesystem(
    app_data_auth, app_data_dir
):
    data = os.urandom(1000)
    fs = app_data_fs(app_data_auth)
    fs.makedirs(f"{app_data_dir}/sub")
    fs.pipe_file(f"{app_data_dir}/sub/a.bin", data)
    fs.cp_file(f"{app_data_dir}/sub/a.bin", f"{app_data_dir}/b.bin")
    fs.mv(f"{app_data_dir}/b.bin", f"{app_data_dir}/sub/c.bin")

    reader = app_data_fs(app_data_auth)
    assert f"{app_data_dir}/" in reader.ls("appDataFolder")
    assert reader.ls(app_data_dir) == [f"{app_data_dir}/sub/"]
    files = [f"{app_data_dir}/sub/a.bin", f"{app_data_dir}/sub/c.bin"]
    assert sorted(reader.ls(f"{app_data_dir}/sub")) == files
    expected = {"size": len(data), "checksum": hashlib.md5(data).hexdigest()}
    found = reader.find(app_data_dir, detail=True)
    assert sorted(found) == files
    for entry in [*found.values(), reader.info(files[1])]:
        assert {key: entry[key] for key in expected} == expected
    assert reader.cat_file(files[1]) == data


def test_move_from_app_data_subfolder_to_its_root(app_data_auth, app_data_dir):
    fs = app_data_fs(app_data_auth)
    source = f"{app_data_dir}/source"
    destination = f"appDataFolder/{new_app_data_test_name()}"
    file = fs.upload_fobj(BytesIO(b"content"), source)
    try:
        fs.mv(source, destination)
        other = app_data_fs(app_data_auth)
        assert other.cat_file(destination) == b"content"
        assert not other.exists(source)
    finally:
        pydrive_retry(file.Delete)


def test_default_rm_file_in_app_data_preserves_the_file(
    app_data_auth, app_data_dir, capsys
):
    fs = app_data_fs(app_data_auth)
    path = f"{app_data_dir}/state.bin"
    data = b"app-data state"
    file = fs.upload_fobj(BytesIO(data), path)
    by_id = GoogleDrive(app_data_auth).CreateFile({"id": file["id"]})
    pydrive_retry(by_id.FetchMetadata, fields="spaces,trashed")
    assert "appDataFolder" in by_id["spaces"]
    assert by_id["trashed"] is False

    try:
        fs.rm_file(path)
    except ApiRequestError as exc:
        if (
            exc.error["code"] != 403
            or exc.GetField("reason") != "notSupportedForAppDataFolderFiles"
        ):
            raise
        outcome = "Drive refused trash (notSupportedForAppDataFolderFiles)"
    else:
        pydrive_retry(by_id.FetchMetadata, fields="trashed")
        assert by_id["trashed"] is True
        pydrive_retry(file.UnTrash)
        outcome = "trash and restore succeeded"

    pydrive_retry(by_id.FetchMetadata, fields="trashed")
    assert by_id["trashed"] is False
    assert app_data_fs(app_data_auth).cat_file(path) == data
    with capsys.disabled():
        print(f"\nappDataFolder rm_file: {outcome}")


def test_rmdir_for_good_in_app_data_refuses_a_folder_until_it_is_empty(
    app_data_auth, app_data_dir
):
    fs = app_data_fs(app_data_auth, trash_only=False)
    path = f"{app_data_dir}/dir"
    fs.makedirs(path)
    fs.pipe_file(f"{path}/file.txt", b"data")

    with pytest.raises(OSError) as error:
        fs.rmdir(path)
    assert error.value.errno == errno.ENOTEMPTY
    assert app_data_fs(app_data_auth).cat_file(f"{path}/file.txt") == b"data"

    folder_id = fs._get_item_id(path)
    fs.rm_file(f"{path}/file.txt")
    fs.rmdir(path)
    removed = GoogleDrive(app_data_auth).CreateFile({"id": folder_id})
    with pytest.raises(ApiRequestError) as missing:
        pydrive_retry(removed.FetchMetadata, fields="trashed")
    assert missing.value.error["code"] == 404
    assert app_data_fs(app_data_auth).ls(app_data_dir) == []


def test_ls(fs, remote_dir):
    fs.makedirs(remote_dir + "/dir")
    assert fs.ls(remote_dir + "/dir/") == []

    files = set()
    for no in range(8):
        file = remote_dir + f"/dir/test_{no}"
        fs.touch(file)
        files.add(file)

    assert set(fs.ls(remote_dir + "/dir/")) == files

    dirs = fs.ls(remote_dir + "/dir/", detail=True)
    expected = [fs.info(file) for file in files]

    def by_name(details):
        return details["name"]

    dirs.sort(key=by_name)
    expected.sort(key=by_name)

    assert dirs == expected


def test_basic_ops_caching(fs, remote_dir, monkeypatch):
    queries = []
    execute = HttpRequest.execute

    def record_listing(request, *args, **kwargs):
        result = execute(request, *args, **kwargs)
        if request.methodId == "drive.files.list":
            params = dict(parse_qsl(urlsplit(request.uri).query))
            # Each successful first page starts one logical listing.
            if "pageToken" not in params:
                queries.append(params.get("q"))
        return result

    monkeypatch.setattr(HttpRequest, "execute", record_listing)
    leaf = remote_dir + "/a/b/c"
    path = leaf + "/test.txt"
    fs.touch(path)
    # One listing per folder below root.
    assert len(queries) == leaf.count("/")

    for operation, target, expected in (
        (fs.exists, path, True),
        (fs.ls, remote_dir, [remote_dir + "/a/"]),
        (fs.ls, leaf, [path]),
        (fs.find, leaf, [path]),
        (fs.find, remote_dir, [path]),
    ):
        queries.clear()
        assert operation(target) == expected
        assert len(queries) == 1, (operation.__name__, target, queries)


def test_ops_work_with_duplicate_names(fs_factory, remote_dir):
    fs, base_item = fs_factory()

    remote_dir_item = fs._gdrive_create_dir(
        base_item["id"], remote_dir.split("/")[-1]
    )
    dir_name = str(uuid.uuid4())
    dir1 = fs._gdrive_create_dir(remote_dir_item["id"], dir_name)
    dir2 = fs._gdrive_create_dir(remote_dir_item["id"], dir_name)

    # Two directories were created with the same name
    assert dir1["id"] != dir2["id"]

    dir_path = remote_dir + "/" + dir_name + "/"

    # ls returns both of them, even though the names are the same
    test_fs = fs
    result = test_fs.ls(remote_dir)
    assert len(result) == 2
    assert set(result) == {dir_path}

    # ls returns both of them, even though the names are the same
    test_fs, _ = fs_factory()
    result = test_fs.ls(remote_dir)
    assert len(result) == 2
    assert set(result) == {dir_path}

    for test_fs in [fs, fs_factory()[0]]:
        # find by default doesn't return dirs at all
        result = test_fs.find(remote_dir)
        assert len(result) == 0

    fs._gdrive_upload_fobj("a.txt", dir1["id"], StringIO(""))
    fs._gdrive_upload_fobj("b.txt", dir2["id"], StringIO(""))

    for test_fs in [fs, fs_factory()[0]]:
        # now we should have both files
        result = test_fs.find(remote_dir)
        assert len(result) == 2
        assert set(result) == {dir_path + file for file in ["a.txt", "b.txt"]}


@pytest.fixture
def same_name_files(service_auth, remote_dir_id):
    """Two files named same.txt from another client, content by Drive ID."""
    texts = ["first", "second file"]
    ids = [
        create_on_drive(service_auth, remote_dir_id, "same.txt", text)["id"]
        for text in texts
    ]
    return dict(zip(ids, texts))


def test_name_two_files_share_reads_as_the_file_with_the_lowest_id(
    fs_factory, remote_dir, same_name_files
):
    lowest = same_name_files[min(same_name_files)]
    path = f"{remote_dir}/same.txt"

    fs, _ = fs_factory()
    assert fs.ls(remote_dir) == [path, path]
    assert fs.cat_file(path) == lowest.encode()
    assert fs.info(path)["size"] == len(lowest)
    assert fs.find(remote_dir) == [path]
    assert fs.find(remote_dir, detail=True)[path]["size"] == len(lowest)


def test_rm_file_of_a_name_two_files_share_leaves_the_other_file(
    fs_factory, remote_dir, same_name_files
):
    other = same_name_files[max(same_name_files)]
    path = f"{remote_dir}/same.txt"

    fs_factory()[0].rm_file(path)

    reader, _ = fs_factory()
    assert reader.ls(remote_dir) == [path]
    assert reader.cat_file(path) == other.encode()


def test_ls_missing_path(fs, remote_dir):
    for path in (remote_dir, remote_dir + "/"):
        with pytest.raises(FileNotFoundError):
            fs.ls(path)


def test_ls_returns_the_file_itself_by_name_and_by_id(
    fs, service_auth, remote_dir, drive_calls
):
    path = remote_dir + "/note"
    file = fs.upload_fobj(BytesIO(b"hello"), path)
    file_id = file["id"]
    by_id = GDriveFileSystem(file_id, service_auth)
    for reader, key, method in (
        (fs, path, "drive.files.list"),
        (by_id, file_id, "drive.files.get"),
    ):
        expected = metadata_entry(fs.client, file_id, key)
        drive_calls.clear()
        assert reader.ls(key) == [key]
        assert reader.ls(key, detail=True) == [expected]
        assert drive_calls == [method, method]


def test_find(fs, fs_factory, remote_dir):
    fs.mkdir(remote_dir + "/dir")

    files = [
        "a",
        "b",
        "c/a",
        "c/b",
        "c/d/a",
        "c/d/b",
        "c/d/c",
        "c/d/f/a",
        "c/d/f/b",
    ]
    files = [remote_dir + "/dir/" + file for file in files]
    dirnames = {posixpath.dirname(file) for file in files}

    for dirname in dirnames:
        fs.makedirs(dirname, exist_ok=True)

    for file in files:
        fs.touch(file)

    for test_fs in [fs, fs_factory()[0]]:
        # Test for https://github.com/iterative/PyDrive2/issues/229
        # It must go first, so that we test with a cache miss as well
        assert set(test_fs.find(remote_dir + "/dir/c/d/")) == {
            file for file in files if file.startswith(remote_dir + "/dir/c/d/")
        }

        start = remote_dir + "/dir/c"
        children = {start + suffix for suffix in ("/a", "/b", "/d")}
        found = test_fs.find(start, maxdepth=1, withdirs=True, detail=True)
        assert set(found) == children | {start}
        assert found[start + "/d"]["type"] == "directory"
        assert all(name == entry["name"] for name, entry in found.items())
        assert set(test_fs.glob(start + "/*")) == children
        assert set(
            test_fs.expand_path(start, recursive=True, maxdepth=1)
        ) == set(found)

        # General find test
        assert set(test_fs.find(remote_dir)) == set(files)

        find_results = test_fs.find(remote_dir, detail=True)
        info_results = [test_fs.info(file) for file in files]
        info_results = {content["name"]: content for content in info_results}
        assert find_results == info_results


def test_exceptions(fs, tmpdir, remote_dir):
    with pytest.raises(FileNotFoundError), fs.open(remote_dir + "/a.txt"):
        ...

    with pytest.raises(FileNotFoundError):
        fs.copy(remote_dir + "/u.txt", remote_dir + "/y.txt")

    with pytest.raises(FileNotFoundError):
        fs.get_file(remote_dir + "/c.txt", tmpdir / "c.txt")


def test_open_rw(fs, remote_dir):
    data = b"dvc.org"

    with fs.open(remote_dir + "/a.txt", "wb") as stream:
        stream.write(data[:3])
        stream.flush()
        stream.write(data[3:])

    with fs.open(remote_dir + "/a.txt") as stream:
        assert stream.read() == data


def test_fsspec_urls(fs, remote_dir):
    options = {"google_auth": fs.client.auth}
    named_url = f"gdrive://{remote_dir}/report.txt"
    with fsspec.open(named_url, "wt", **options) as stream:
        stream.write("hello")
    file_id = fs._get_item_id(remote_dir + "/report.txt")
    file_url = f"gdrive://{file_id}"
    with fsspec.open(file_url, "rt", **options) as stream:
        assert stream.read() == "hello"

    by_id, path = fsspec.core.url_to_fs(file_url, **options)
    assert by_id.exists(path)
    by_id.rm(path)
    assert not by_id.exists(path)
    assert not fs.exists(remote_dir + "/report.txt")


def test_concurrent_operations(fs, fs_factory, remote_dir):
    # Include an extra dir name to force upload operations creating it
    # this way we can also test that only a single directory is created
    # enven if multiple threads are uploading files into the same dir
    dir_name = secrets.token_hex(16)

    def create_random_file():
        name = secrets.token_hex(16)
        with fs.open(remote_dir + f"/{dir_name}/" + name, "w") as stream:
            stream.write(name)
        return name

    def read_random_file(name):
        with fs.open(remote_dir + f"/{dir_name}/" + name, "r") as stream:
            return stream.read()

    with futures.ThreadPoolExecutor() as executor:
        write_futures, _ = futures.wait(
            [executor.submit(create_random_file) for _ in range(64)],
            return_when=futures.ALL_COMPLETED,
        )
        write_names = {future.result() for future in write_futures}

        read_futures, _ = futures.wait(
            [executor.submit(read_random_file, name) for name in write_names],
            return_when=futures.ALL_COMPLETED,
        )
        read_names = {future.result() for future in read_futures}

        assert write_names == read_names

    # Test that only a single dir is cretead
    for test_fs in [fs, fs_factory()[0]]:
        results = test_fs.ls(remote_dir)
        assert results == [remote_dir + f"/{dir_name}/"]


def test_put_file(fs, tmpdir, remote_dir):
    src_file = tmpdir / "a.txt"
    with open(src_file, "wb") as file:
        file.write(b"data")

    fs.put_file(src_file, remote_dir + "/a.txt")

    with fs.open(remote_dir + "/a.txt") as stream:
        assert stream.read() == b"data"


def test_get_file_creates_missing_local_parent_folders(
    fs, tmp_path, remote_dir
):
    source = remote_dir + "/a.txt"
    fs.pipe_file(source, b"data")
    dest = tmp_path / "new" / "nested" / "b.txt"
    fs.get_file(source, dest)
    assert dest.read_bytes() == b"data"


def test_recursive_put_uploads_nested_files_and_empty_folders(
    fs, fs_factory, tmp_path, remote_dir
):
    source = tmp_path / "source"
    target = remote_dir + "/target"
    (source / "nested").mkdir(parents=True)
    (source / "empty").mkdir()
    (source / "a.txt").write_bytes(b"a")
    (source / "nested" / "b.txt").write_bytes(b"b")

    fs.put(str(source), target, recursive=True)

    reader, _ = fs_factory()
    assert reader.cat_file(target + "/a.txt") == b"a"
    assert reader.cat_file(target + "/nested/b.txt") == b"b"
    assert reader.ls(target + "/empty") == []


def test_recursive_get_downloads_nested_files_and_empty_folders(
    fs, tmp_path, remote_dir
):
    source = remote_dir + "/source"
    target = tmp_path / "target"
    fs.pipe_file(source + "/a.txt", b"a")
    fs.pipe_file(source + "/nested/b.txt", b"b")
    fs.makedirs(source + "/empty")

    fs.get(source, str(target), recursive=True)

    assert (target / "a.txt").read_bytes() == b"a"
    assert (target / "nested" / "b.txt").read_bytes() == b"b"
    assert (target / "empty").is_dir()


def test_recursive_get_with_maxdepth_creates_missing_local_folders(
    fs, tmp_path, remote_dir
):
    source = remote_dir + "/source"
    target = tmp_path / "target"
    fs.pipe_file(source + "/a.txt", b"a")
    fs.pipe_file(source + "/nested/b.txt", b"b")

    fs.get(source, str(target), recursive=True, maxdepth=2)

    assert (target / "a.txt").read_bytes() == b"a"
    assert (target / "nested" / "b.txt").read_bytes() == b"b"


def test_get_file_by_id_reads_metadata_once_across_two_downloads(
    service_auth, tmp_path, remote_dir_id, answered_requests
):
    item = create_on_drive(service_auth, remote_dir_id, "file.txt", "data")
    by_id = GDriveFileSystem(item["id"], service_auth)
    answered_requests.clear()

    for target in (tmp_path / "first", tmp_path / "second"):
        by_id.get_file(item["id"], target)
        assert target.read_bytes() == b"data"

    assert len(answered_requests) == 3
    assert len(media_requests(answered_requests)) == 2


def test_get_file_from_a_folder_id_creates_an_empty_local_directory(
    service_auth, folder_with_a_file, tmp_path
):
    fs = GDriveFileSystem(folder_with_a_file, service_auth)
    dest = tmp_path / "folder"
    fs.get_file(folder_with_a_file, dest)
    assert list(dest.iterdir()) == []


def test_get_file_of_a_listed_folder_creates_it_without_more_requests(
    fs, service_auth, remote_dir, remote_dir_id, tmp_path, mocker
):
    create_on_drive(service_auth, remote_dir_id, "folder")
    assert fs.ls(remote_dir) == [remote_dir + "/folder/"]
    api = mocker.spy(service_auth.thread_local.http, "request")
    download = mocker.spy(service_auth._download_session(), "send")

    fs.get_file(remote_dir + "/folder", tmp_path / "folder")

    assert (tmp_path / "folder").is_dir()
    api.assert_not_called()
    download.assert_not_called()


@pytest.mark.parametrize("content", ["data", None], ids=["file", "folder"])
def test_get_file_and_ls_treat_a_trashed_id_as_missing(
    service_auth, remote_dir_id, tmp_path, content, drive_calls
):
    item = create_on_drive(service_auth, remote_dir_id, "item", content)
    pydrive_retry(item.Trash)
    fs = GDriveFileSystem(item["id"], service_auth)
    target = tmp_path / "target"
    drive_calls.clear()
    with pytest.raises(FileNotFoundError):
        fs.get_file(item["id"], target)
    assert not target.exists()
    assert drive_calls == ["drive.files.get"]
    drive_calls.clear()
    with pytest.raises(FileNotFoundError):
        fs.ls(item["id"])
    assert drive_calls == ["drive.files.get"]


def test_recursive_get_downloads_a_folder_addressed_by_its_id(
    service_auth, tmp_path, folder_with_a_file
):
    target = tmp_path / "target"
    by_id = GDriveFileSystem(folder_with_a_file, service_auth)

    by_id.get(folder_with_a_file, str(target), recursive=True)

    assert (target / "a.txt").read_bytes() == b"a"


def test_recursive_get_from_a_folder_shortcut_id_and_below_its_name(
    service_auth, fs, remote_dir, remote_dir_id, tmp_path, listed_tree
):
    link = create_shortcut(
        fs.client, remote_dir_id, "portal", fs._get_item_id(listed_tree)
    )

    by_id = GDriveFileSystem(link["id"], service_auth)
    whole = tmp_path / "whole"
    by_id.get(link["id"], str(whole), recursive=True)
    assert (whole / "a.txt").read_bytes() == b"a"
    assert (whole / "nested" / "b.txt").read_bytes() == b"b"

    part = tmp_path / "part"
    fs.get(remote_dir + "/portal/nested", str(part), recursive=True)
    assert list(part.iterdir()) == [part / "b.txt"]
    assert (part / "b.txt").read_bytes() == b"b"


def test_get_file_callback(fs, tmpdir, remote_dir):
    src_file = tmpdir / "a.txt"
    dest_file = tmpdir / "b.txt"

    with open(src_file, "wb") as file:
        file.write(b"data" * 10)

    fs.put_file(src_file, remote_dir + "/a.txt")
    callback = fsspec.Callback()
    fs.get_file(
        remote_dir + "/a.txt", dest_file, callback=callback, block_size=10
    )
    assert dest_file.read() == "data" * 10

    assert callback.size == 40
    assert callback.value == 40


@pytest.fixture
def observe_http(service_auth, monkeypatch):
    """Call an observer after Drive answers each request on this thread."""
    http = service_auth.Get_Http_Object()
    send = http.request

    def install(observe):
        def request(uri, method="GET", body=None, headers=None, **kwargs):
            response, content = send(
                uri, method, body=body, headers=headers, **kwargs
            )
            observe(
                method, uri, response.status, headers=headers, content=content
            )
            return response, content

        monkeypatch.setattr(http, "request", request)
        monkeypatch.setattr(
            service_auth.thread_local, "http", http, raising=False
        )

    with closing(http):
        yield install


def carried_out(status, content):
    if 200 <= status < 300:
        return True
    if status != 409:
        return False
    error = json.loads(content)["error"]["errors"][0]
    return error["reason"] == "fileIdInUse"


@pytest.fixture
def lose_answers(observe_http):
    """Send requests of this thread to Drive and lose their answers.

    Drive has done what a request asked by then, as when a connection
    drops while the answer is on its way. One answer is lost unless
    `times` says more.

    Only answers to requests Drive carried out are lost and counted: a
    success, or the 409 `fileIdInUse` that says an earlier try did the
    work. Any other answer, such as a rate limit under load or a 308 that
    asks for more of an upload, reaches the filesystem as it is.
    """

    def install(lost_method, path_end, times=1):
        lost = []

        def lose(method, uri, status, *, content, **_):
            if (
                method == lost_method
                and urlsplit(uri).path.endswith(path_end)
                and carried_out(status, content)
                and len(lost) < times
            ):
                lost.append(uri)
                raise ConnectionResetError("the answer was lost")

        observe_http(lose)
        return lost

    return install


def items_below(fs, path):
    """Every file and folder below a path, twice if Drive has it twice."""
    prefix = path.rstrip("/") + "/"
    found = []
    pending = [path]
    visited = {path.rstrip("/")}
    while pending:
        for entry in fs.ls(pending.pop(), detail=True):
            name = entry["name"].rstrip("/")
            found.append(name.removeprefix(prefix))
            if entry["type"] == "directory" and name not in visited:
                visited.add(name)
                pending.append(name)
    return sorted(found)


def move_to_another_folder(fs, path):
    fs.makedirs(path + "/sub")
    fs.mv(path + "/source", path + "/sub/new")


CREATE_FOLDER = pytest.param(
    "POST",
    "/drive/v3/files",
    lambda fs, path: fs.makedirs(path + "/new"),
    ["new", "source"],
    id="create folder",
)
MOVE = pytest.param(
    "PATCH", "", move_to_another_folder, ["sub", "sub/new"], id="move"
)
WRITES = [
    CREATE_FOLDER,
    pytest.param(
        "POST",
        "/upload/drive/v3/files",
        lambda fs, path: fs.pipe_file(path + "/new", b"data"),
        ["new", "source"],
        id="upload",
    ),
    pytest.param(
        "POST",
        "/copy",
        lambda fs, path: fs.cp_file(path + "/source", path + "/new"),
        ["new", "source"],
        id="copy",
    ),
    pytest.param(
        "PATCH",
        "",
        lambda fs, path: fs.mv(path + "/source", path + "/new"),
        ["new"],
        id="rename",
    ),
    MOVE,
    pytest.param(
        "PATCH",
        "",
        lambda fs, path: fs.rm_file(path + "/source"),
        [],
        id="trash",
    ),
]


@pytest.mark.parametrize(("method", "path_end", "write", "left"), WRITES)
def test_write_after_drive_did_it_and_the_answer_was_lost_leaves_one_result(
    fs, fs_factory, remote_dir, lose_answers, method, path_end, write, left
):
    fs.pipe_file(remote_dir + "/source", b"data")
    lost = lose_answers(method, path_end)
    write(fs, remote_dir)
    assert len(lost) == 1
    assert items_below(fs_factory()[0], remote_dir) == left


# One write that Drive refuses to do twice, and one that it does again.
@pytest.mark.parametrize(
    ("method", "path_end", "write", "left"), [CREATE_FOLDER, MOVE]
)
def test_write_whose_answers_keep_getting_lost_stops_with_one_result(
    fs,
    fs_factory,
    remote_dir,
    lose_answers,
    method,
    path_end,
    write,
    left,
):
    fs.pipe_file(remote_dir + "/source", b"data")
    lost = lose_answers(method, path_end, times=10)
    with pytest.raises(ConnectionResetError):
        write(fs, remote_dir)
    # One try and three repeats, and Drive did the write once.
    assert len(lost) == 4
    assert items_below(fs_factory()[0], remote_dir) == left


def test_large_upload_after_the_answer_to_its_last_part_was_lost_leaves_one_file(
    fs, fs_factory, remote_dir, lose_answers
):
    data = os.urandom(2 * 1024 * 1024)
    fs.makedirs(remote_dir)
    lost = lose_answers("PUT", "")
    fs.pipe_file(remote_dir + "/large", data)
    assert len(lost) == 1
    check = fs_factory()[0]
    assert items_below(check, remote_dir) == ["large"]
    assert check.cat_file(remote_dir + "/large") == data


def test_delete_after_drive_did_it_and_the_answer_was_lost_removes_the_file(
    base_remote_dir, service_auth, fs, fs_factory, remote_dir, lose_answers
):
    fs.pipe_file(remote_dir + "/source", b"data")
    deleting = GDriveFileSystem(
        base_remote_dir, service_auth, trash_only=False
    )
    lost = lose_answers("DELETE", "")
    deleting.rm_file(remote_dir + "/source")
    assert len(lost) == 1
    assert items_below(fs_factory()[0], remote_dir) == []


@pytest.fixture
def workspace_files(service_auth, base_folder, base_remote_dir):
    """A Doc, its -link shortcut and a -sheet spreadsheet inside the mount."""
    drive = GoogleDrive(service_auth)
    parent = base_folder["id"]
    name = uuid.uuid4().hex
    document = drive.CreateFile(
        {
            "name": name,
            "parents": [parent],
            "mimeType": "application/vnd.google-apps.document",
        }
    )
    document.SetContentString("text")
    pydrive_retry(document.Upload, media_mime_type="text/plain")
    create_shortcut(drive, parent, name + "-link", document["id"])
    sheet = drive.CreateFile(
        {
            "name": name + "-sheet",
            "parents": [parent],
            "mimeType": "application/vnd.google-apps.spreadsheet",
        }
    )
    sheet.SetContentString("a,b\n1,2\n")
    pydrive_retry(sheet.Upload, media_mime_type="text/csv")
    return f"{base_remote_dir}/{name}"


@pytest.mark.parametrize(
    ("suffix", "member"),
    [
        ("", "word/document.xml"),
        ("-link", "word/document.xml"),
        ("-sheet", "xl/workbook.xml"),
    ],
    ids=["doc", "shortcut", "sheet"],
)
def test_named_workspace_read_returns_the_office_format(
    fs, workspace_files, suffix, member
):
    data = fs.cat_file(workspace_files + suffix)
    with ZipFile(BytesIO(data)) as archive:
        assert member in archive.namelist()


def test_cat_file_of_a_cold_folder_id_raises_is_a_directory(
    service_auth, run_folder
):
    folder_id = run_folder["id"]
    fs = GDriveFileSystem(folder_id, service_auth, skip_instance_cache=True)
    with pytest.raises(IsADirectoryError):
        fs.cat_file(folder_id)


def test_du_counts_a_shortcut_as_empty(fs, remote_dir, workspace_files):
    fs.makedirs(remote_dir + "/sub")
    fs.pipe_file(remote_dir + "/plain.txt", b"plain")
    fs.cp_file(workspace_files + "-link", remote_dir + "/link")

    sizes = {remote_dir + "/link": 0, remote_dir + "/plain.txt": 5}
    assert fs.du(remote_dir, total=False) == sizes
    assert fs.du(remote_dir, total=False, withdirs=True) == {
        remote_dir + "/": 0,
        remote_dir + "/sub/": 0,
        **sizes,
    }
    assert fs.du(remote_dir) == 5
    assert fs.du(remote_dir, detail=False) == 5


@pytest.fixture
def file_and_folder_with_same_name(service_auth, remote_dir_id):
    folder = create_on_drive(service_auth, remote_dir_id, "dup")
    child = create_on_drive(service_auth, folder["id"], "inside", "child")
    file = create_on_drive(service_auth, remote_dir_id, "dup", "file")
    return file["id"], folder["id"], child["id"]


def test_du_counts_a_file_and_the_contents_of_a_same_name_folder(
    fs, remote_dir, file_and_folder_with_same_name
):
    path = remote_dir + "/dup"
    assert fs.du(path, total=False, withdirs=True) == {
        path: 4,
        path + "/": 0,
        path + "/inside": 5,
    }
    assert fs.du(path) == 9


def test_cp_file_copies_a_google_doc_which_drive_gives_its_own_id(
    fs, fs_factory, remote_dir, workspace_files
):
    fs.makedirs(remote_dir)
    fs.cp_file(workspace_files, remote_dir + "/copy")
    assert items_below(fs_factory()[0], remote_dir) == ["copy"]


def test_cp_file_of_a_shortcut_after_the_answer_was_lost_leaves_one_copy(
    fs, fs_factory, remote_dir, workspace_files, lose_answers
):
    fs.makedirs(remote_dir)
    lost = lose_answers("POST", "/copy")
    fs.cp_file(workspace_files + "-link", remote_dir + "/copy")
    assert len(lost) == 1
    assert items_below(fs_factory()[0], remote_dir) == ["copy"]


def test_removing_a_copied_shortcut_leaves_the_link_and_target_intact(
    fs, service_auth, remote_dir, remote_dir_id
):
    target = create_on_drive(service_auth, remote_dir_id, "note", "text")
    link = create_shortcut(fs.client, remote_dir_id, "link", target["id"])
    fs.cp_file(remote_dir + "/link", remote_dir + "/copy")
    (copy_id,) = ids_in(service_auth, remote_dir_id, "copy")
    copy = metadata_on_drive(service_auth, copy_id, "mimeType,shortcutDetails")
    assert copy["mimeType"] == SHORTCUT_MIME_TYPE
    assert copy["shortcutDetails"]["targetId"] == target["id"]

    fs.rm_file(remote_dir + "/copy")
    assert state_on_drive(service_auth, copy_id) == "is in the trash"
    assert state_on_drive(service_auth, link["id"]) == "is in place"
    assert state_on_drive(service_auth, target["id"]) == "is in place"
    assert fs.cat_file(remote_dir + "/link") == b"text"


def content_on_drive(service_auth, file_id):
    file = GoogleDrive(service_auth).CreateFile({"id": file_id})
    return b"".join(pydrive_retry(file.GetContentIOBuffer))


def metadata_on_drive(service_auth, file_id, fields):
    file = GoogleDrive(service_auth).CreateFile({"id": file_id})
    pydrive_retry(file.FetchMetadata, fields=fields)
    return file


def ids_in(service_auth, folder_id, name=None):
    query = f"'{folder_id}' in parents and trashed=false"
    if name is not None:
        query += f" and name='{name}'"
    listing = GoogleDrive(service_auth).ListFile({"q": query})
    return [item["id"] for item in pydrive_retry(listing.GetList)]


def pipe(fs, path, data, tmp_path):
    fs.pipe_file(path, data)


def put(fs, path, data, tmp_path):
    source = tmp_path / "source"
    source.write_bytes(data)
    fs.put_file(str(source), path)


def write_through_open(fs, path, data, tmp_path):
    with fs.open(path, "wb") as stream:
        stream.write(data)


def test_write_after_makedirs_of_the_parent_creates_the_file_in_one_request(
    fs, remote_dir, drive_calls
):
    fs.makedirs(remote_dir)
    drive_calls.clear()

    fs.pipe_file(remote_dir + "/file", b"data")

    assert drive_calls == ["drive.files.create"]


@pytest.mark.parametrize("invalidate_sibling", [False, True])
def test_write_after_a_write_to_the_path_replaces_the_file_in_one_request(
    fs, fs_factory, remote_dir, drive_calls, invalidate_sibling
):
    path = remote_dir + "/file"
    fs.pipe_file(path, b"old")
    if invalidate_sibling:
        fs.invalidate_cache(remote_dir + "/unrelated")
    drive_calls.clear()

    fs.pipe_file(path, b"new")

    assert drive_calls == ["drive.files.update"]
    other, _ = fs_factory()
    assert items_below(other, remote_dir) == ["file"]
    assert other.cat_file(path) == b"new"


@pytest.mark.parametrize("clear_all", [False, True], ids=["file", "all"])
def test_write_after_forgetting_a_file_leaves_the_original_untouched(
    fs, service_auth, remote_dir, remote_dir_id, clear_all, drive_calls
):
    path = remote_dir + "/file"
    original = fs.upload_fobj(BytesIO(b"old"), path)["id"]
    fs.invalidate_cache(None if clear_all else path)
    drive_calls.clear()

    written = fs.upload_fobj(BytesIO(b"new"), path)["id"]

    if not clear_all:
        assert "drive.files.list" not in drive_calls
    assert written != original
    assert sorted(ids_in(service_auth, remote_dir_id, "file")) == sorted(
        [written, original]
    )
    assert content_on_drive(service_auth, original) == b"old"
    assert content_on_drive(service_auth, written) == b"new"


@pytest.mark.parametrize(
    "look",
    [lambda fs, path: None, lambda fs, path: fs.ls(path)],
    ids=["unseen", "ls"],
)
def test_write_after_another_client_made_the_file_adds_a_second_file(
    service_auth, fs, remote_dir, remote_dir_id, look
):
    file_id = create_on_drive(service_auth, remote_dir_id, "file", "old")["id"]
    look(fs, remote_dir + "/file")

    fs.pipe_file(remote_dir + "/file", b"new")

    assert len(ids_in(service_auth, remote_dir_id, "file")) == 2
    assert content_on_drive(service_auth, file_id) == b"old"


@pytest.mark.parametrize(
    ("write", "size"),
    [
        (pipe, 3),
        (write_through_open, 3),
        # Larger than one request, so the upload is resumable.
        (put, 2 * 1024 * 1024),
    ],
    ids=["pipe_file", "open", "put_file-2MiB"],
)
def test_write_after_exists_found_the_file_replaces_it_and_keeps_its_type(
    service_auth, fs, remote_dir, remote_dir_id, tmp_path, write, size
):
    data = (b"0123456789abcdef" * (size // 16 + 1))[:size]
    file_id = create_on_drive(
        service_auth,
        remote_dir_id,
        "a.json",
        "{}",
        mimeType="application/json",
    )["id"]
    assert fs.exists(remote_dir + "/a.json")

    write(fs, remote_dir + "/a.json", data, tmp_path)

    assert ids_in(service_auth, remote_dir_id) == [file_id]
    assert content_on_drive(service_auth, file_id) == data
    kept = metadata_on_drive(service_auth, file_id, "mimeType")
    assert kept["mimeType"] == "application/json"


@pytest.mark.parametrize(
    "write",
    [
        lambda fs, path: fs.touch(path),
        lambda fs, path: fs.pipe_file(path, b""),
    ],
    ids=["touch", "pipe_file"],
)
def test_empty_write_after_exists_found_the_file_empties_it(
    service_auth, fs, remote_dir, remote_dir_id, write
):
    file_id = create_on_drive(service_auth, remote_dir_id, "file", "old")["id"]
    assert fs.exists(remote_dir + "/file")

    write(fs, remote_dir + "/file")

    assert ids_in(service_auth, remote_dir_id) == [file_id]
    assert content_on_drive(service_auth, file_id) == b""


def test_write_after_exists_found_two_files_replaces_the_one_reads_return(
    service_auth, fs, fs_factory, remote_dir, remote_dir_id
):
    files = {
        create_on_drive(service_auth, remote_dir_id, "file", "one")[
            "id"
        ]: b"one",
        create_on_drive(service_auth, remote_dir_id, "file", "two")[
            "id"
        ]: b"two",
    }
    read_id, other_id = sorted(files)
    assert fs.exists(remote_dir + "/file")

    fs.pipe_file(remote_dir + "/file", b"new")

    assert fs_factory()[0].cat_file(remote_dir + "/file") == b"new"
    assert content_on_drive(service_auth, read_id) == b"new"
    assert content_on_drive(service_auth, other_id) == files[other_id]


def test_write_after_exists_found_the_file_below_two_same_name_folders_replaces_it(
    service_auth, fs, remote_dir, remote_dir_id
):
    folders = sorted(
        create_on_drive(service_auth, remote_dir_id, "dup")["id"]
        for _ in range(2)
    )
    # Writes would create a new file in the folder with the lower ID.
    file_id = create_on_drive(service_auth, folders[1], "file", "old")["id"]
    assert fs.exists(remote_dir + "/dup/file")

    fs.pipe_file(remote_dir + "/dup/file", b"new")

    assert ids_in(service_auth, folders[0]) == []
    assert ids_in(service_auth, folders[1]) == [file_id]
    assert content_on_drive(service_auth, file_id) == b"new"


def test_replace_after_drive_did_it_and_the_answer_was_lost_keeps_one_file(
    service_auth, fs, remote_dir, remote_dir_id, lose_answers
):
    file_id = create_on_drive(service_auth, remote_dir_id, "file", "old")["id"]
    assert fs.exists(remote_dir + "/file")
    lost = lose_answers("PATCH", "")

    fs.pipe_file(remote_dir + "/file", b"new")

    assert len(lost) == 1
    assert ids_in(service_auth, remote_dir_id) == [file_id]
    assert content_on_drive(service_auth, file_id) == b"new"


def trash(service_auth, file_id, folder_id):
    pydrive_retry(GoogleDrive(service_auth).CreateFile({"id": file_id}).Trash)


def delete(service_auth, file_id, folder_id):
    pydrive_retry(GoogleDrive(service_auth).CreateFile({"id": file_id}).Delete)


def rename(service_auth, file_id, folder_id):
    file = GoogleDrive(service_auth).CreateFile({"id": file_id})
    file["name"] = "renamed"
    pydrive_retry(file.Upload)


def move_to_a_subfolder(service_auth, file_id, folder_id):
    file = GoogleDrive(service_auth).CreateFile({"id": file_id})
    file["parents"] = [
        create_on_drive(service_auth, folder_id, "elsewhere")["id"]
    ]
    pydrive_retry(file.Upload)


@pytest.mark.parametrize(
    "change", [trash, delete, rename, move_to_a_subfolder]
)
def test_write_after_another_client_changed_the_known_file_creates_a_new_one(
    service_auth, fs, remote_dir, remote_dir_id, change
):
    path = remote_dir + "/file"
    fs.pipe_file(path, b"old")
    [old_id] = ids_in(service_auth, remote_dir_id)
    change(service_auth, old_id, remote_dir_id)

    fs.pipe_file(path, b"new")

    [new_id] = ids_in(service_auth, remote_dir_id, "file")
    assert new_id != old_id
    assert content_on_drive(service_auth, new_id) == b"new"


def test_write_after_another_client_moved_a_known_root_file_creates_a_new_one(
    service_auth, fs, remote_dir_id, request, run_folder
):
    name = f"{run_folder['name']}-root-file"
    path = f"{fs.root}/{name}"
    request.addfinalizer(
        lambda: [
            delete(service_auth, file_id, fs.root)
            for file_id in ids_in(service_auth, fs.root, name)
        ]
    )
    fs.pipe_file(path, b"old")
    [old_id] = ids_in(service_auth, fs.root, name)
    move_to_a_subfolder(service_auth, old_id, remote_dir_id)

    fs.pipe_file(path, b"new")

    [new_id] = ids_in(service_auth, fs.root, name)
    assert new_id != old_id
    assert content_on_drive(service_auth, new_id) == b"new"


def test_write_after_rm_file_of_the_path_creates_a_file_in_one_request(
    fs, fs_factory, remote_dir, drive_calls
):
    path = remote_dir + "/file"
    fs.pipe_file(path, b"old")
    fs.rm_file(path)
    drive_calls.clear()

    fs.pipe_file(path, b"new")

    assert drive_calls == ["drive.files.create"]
    assert fs_factory()[0].cat_file(path) == b"new"


def test_write_after_rmdir_of_a_missing_folder_replaces_the_known_file(
    fs, remote_dir, drive_calls
):
    path = remote_dir + "/file"
    fs.pipe_file(path, b"old")
    with pytest.raises(FileNotFoundError):
        fs.rmdir(remote_dir + "/missing")
    drive_calls.clear()

    fs.pipe_file(path, b"new")

    assert drive_calls == ["drive.files.update"]


def test_write_after_mv_to_the_path_replaces_the_moved_file(
    fs, fs_factory, remote_dir, drive_calls
):
    fs.pipe_file(remote_dir + "/source", b"old")
    fs.mv(remote_dir + "/source", remote_dir + "/target")
    drive_calls.clear()

    fs.pipe_file(remote_dir + "/target", b"new")

    assert drive_calls == ["drive.files.update"]
    other, _ = fs_factory()
    assert items_below(other, remote_dir) == ["target"]
    assert other.cat_file(remote_dir + "/target") == b"new"


def test_cp_file_to_an_unknown_target_keeps_both_files_without_an_extra_lookup(
    fs, service_auth, remote_dir, remote_dir_id, drive_calls
):
    fs.pipe_file(remote_dir + "/source", b"new")
    old = create_on_drive(service_auth, remote_dir_id, "target", "old")
    drive_calls.clear()

    fs.cp_file(remote_dir + "/source", remote_dir + "/target")

    # Only the source needs a lookup, even if Drive has to issue more IDs
    # or the client verifies a copy after a lost response.
    assert drive_calls.count("drive.files.list") == 1
    targets = ids_in(service_auth, remote_dir_id, "target")
    targets.remove(old["id"])
    (copy_id,) = targets
    assert content_on_drive(service_auth, old["id"]) == b"old"
    assert content_on_drive(service_auth, copy_id) == b"new"


def test_cp_file_after_a_write_to_the_target_replaces_it_and_trashes_the_old_file(
    service_auth, fs, remote_dir, remote_dir_id, drive_calls
):
    fs.pipe_file(remote_dir + "/target", b"old")
    fs.pipe_file(remote_dir + "/source", b"new")
    [old_id] = ids_in(service_auth, remote_dir_id, "target")
    drive_calls.clear()

    fs.cp_file(remote_dir + "/source", remote_dir + "/target")

    # The source and the target are looked up, then copied and trashed.
    assert drive_calls == [
        "drive.files.list",
        "drive.files.list",
        "drive.files.copy",
        "drive.files.update",
    ]
    [new_id] = ids_in(service_auth, remote_dir_id, "target")
    assert new_id != old_id
    assert content_on_drive(service_auth, new_id) == b"new"
    assert state_on_drive(service_auth, old_id) == "is in the trash"


def test_cp_file_after_exists_found_the_target_deletes_it_without_trash(
    base_remote_dir, service_auth, remote_dir, remote_dir_id
):
    old_id = create_on_drive(service_auth, remote_dir_id, "target", "old")[
        "id"
    ]
    create_on_drive(service_auth, remote_dir_id, "source", "new")
    fs = GDriveFileSystem(base_remote_dir, service_auth, trash_only=False)
    assert fs.exists(remote_dir + "/target")

    fs.cp_file(remote_dir + "/source", remote_dir + "/target")

    [new_id] = ids_in(service_auth, remote_dir_id, "target")
    assert new_id != old_id
    assert content_on_drive(service_auth, new_id) == b"new"
    assert state_on_drive(service_auth, old_id) == "is gone"


@pytest.mark.parametrize(
    "destination,name",
    [("sub/target", "target"), ("sub", "source")],
    ids=["rename", "into-folder"],
)
def test_mv_after_another_client_made_the_target_replaces_it_and_keeps_the_moved_id(
    service_auth, fs, remote_dir, remote_dir_id, destination, name
):
    sub_id = create_on_drive(service_auth, remote_dir_id, "sub")["id"]
    old_id = create_on_drive(service_auth, sub_id, name, "old")["id"]
    source_id = create_on_drive(service_auth, remote_dir_id, "source", "new")[
        "id"
    ]

    fs.mv(remote_dir + "/source", f"{remote_dir}/{destination}")

    assert ids_in(service_auth, sub_id) == [source_id]
    assert metadata_on_drive(service_auth, source_id, "name")["name"] == name
    assert ids_in(service_auth, remote_dir_id, "source") == []
    assert content_on_drive(service_auth, source_id) == b"new"
    assert state_on_drive(service_auth, old_id) == "is in the trash"


def test_move_into_a_folder_refuses_to_replace_a_child_directory(
    fs, service_auth, remote_dir, remote_dir_id, drive_calls
):
    source = create_on_drive(service_auth, remote_dir_id, "item", "data")
    destination = create_on_drive(service_auth, remote_dir_id, "dest")
    child = create_on_drive(service_auth, destination["id"], "item")
    drive_calls.clear()

    with pytest.raises(IsADirectoryError) as error:
        fs.mv(remote_dir + "/item", remote_dir + "/dest")

    assert error.value.errno == errno.EISDIR
    assert error.value.filename == remote_dir + "/dest/item"
    assert_only_path_lookups(fs, drive_calls)
    assert ids_in(service_auth, remote_dir_id, "item") == [source["id"]]
    assert ids_in(service_auth, destination["id"]) == [child["id"]]


def test_mv_after_a_write_to_the_target_in_the_same_folder_deletes_the_old_file(
    base_remote_dir, service_auth, remote_dir, remote_dir_id, drive_calls
):
    fs = GDriveFileSystem(base_remote_dir, service_auth, trash_only=False)
    fs.pipe_file(remote_dir + "/target", b"old")
    fs.pipe_file(remote_dir + "/source", b"new")
    [old_id] = ids_in(service_auth, remote_dir_id, "target")
    [source_id] = ids_in(service_auth, remote_dir_id, "source")
    drive_calls.clear()

    fs.mv(remote_dir + "/source", remote_dir + "/target")

    # The target and the source are looked up, then renamed and deleted.
    assert drive_calls == [
        "drive.files.list",
        "drive.files.list",
        "drive.files.update",
        "drive.files.delete",
    ]
    assert ids_in(service_auth, remote_dir_id) == [source_id]
    assert content_on_drive(service_auth, source_id) == b"new"
    assert state_on_drive(service_auth, old_id) == "is gone"


def test_write_after_makedirs_of_the_path_raises_and_creates_no_file(
    fs, fs_factory, remote_dir
):
    fs.makedirs(remote_dir + "/dir")
    with pytest.raises(IsADirectoryError):
        fs.pipe_file(remote_dir + "/dir", b"data")
    assert fs_factory()[0].ls(remote_dir) == [remote_dir + "/dir/"]


def test_write_after_mv_of_a_folder_to_the_path_raises_and_creates_no_file(
    fs, fs_factory, remote_dir
):
    fs.makedirs(remote_dir + "/old")
    fs.mv(remote_dir + "/old", remote_dir + "/dir")
    with pytest.raises(IsADirectoryError):
        fs.pipe_file(remote_dir + "/dir", b"data")
    assert fs_factory()[0].ls(remote_dir) == [remote_dir + "/dir/"]


@pytest.mark.parametrize("suffix", ["", "-link"], ids=["doc", "shortcut"])
def test_write_copy_and_move_refuse_to_replace_a_doc_or_shortcut(
    fs, workspace_files, suffix, remote_dir, drive_calls
):
    path = workspace_files + suffix
    source = remote_dir + "/source"
    fs.pipe_file(source, b"data")
    assert fs.exists(path)
    with pytest.raises(PermissionError):
        fs.pipe_file(path, b"data")
    for operation in (fs.cp_file, fs.mv):
        drive_calls.clear()
        with pytest.raises(PermissionError) as error:
            operation(source, path)
        assert error.value.errno == errno.EPERM
        assert set(drive_calls) == {"drive.files.list"}


def make_tree(fs, path):
    fs.pipe_file(path + "/a.txt", b"a")
    fs.pipe_file(path + "/b.txt", b"b")
    fs.pipe_file(path + "/sub/c.txt", b"c")


@pytest.fixture
def tree(service_auth, fs_factory):
    """A folder with a.txt, sub/c.txt and a file in the trash.

    Returns the module folder's ID, the folder's path under that ID, and
    the IDs of everything in the folder.
    """
    _, base_item = fs_factory()
    ids = {}

    def create(name, parent, folder=False):
        item = create_on_drive(
            service_auth, parent, name, None if folder else name
        )
        ids[name] = item["id"]
        return item

    name = uuid.uuid4().hex
    top = create(name, base_item["id"], folder=True)["id"]
    create("a.txt", top)
    create("c.txt", create("sub", top, folder=True)["id"])
    pydrive_retry(create("trashed.txt", top).Trash)
    return base_item["id"], f"{base_item['id']}/{name}", ids


@pytest.mark.parametrize(
    ("trash_only", "removed_file"),
    [(True, "is in the trash"), (False, "is gone")],
    ids=["trash", "delete"],
)
def test_rm_recursive_removes_a_folder_tree_with_one_write(
    service_auth, tree, drive_calls, trash_only, removed_file
):
    root, path, ids = tree
    fs = GDriveFileSystem(root, service_auth, trash_only=trash_only)

    fs.rm(path, recursive=True)

    reads = {"drive.files.get", "drive.files.list"}
    assert [call for call in drive_calls if call not in reads] == [
        "drive.files.update" if trash_only else "drive.files.delete"
    ]
    assert len(drive_calls) <= 6
    assert not GDriveFileSystem(root, service_auth).exists(path)
    # Drive removes what is in a folder in the background.
    states = states_after_waiting(service_auth, ids.values(), removed_file)
    assert states == dict.fromkeys(ids.values(), removed_file)


def states_after_waiting(service_auth, file_ids, expected, timeout=180):
    """The state of each file once all are as expected, or at the deadline."""
    deadline = time.monotonic() + timeout
    pause = 1
    states = {}
    while True:
        for file_id in file_ids:
            if states.get(file_id) != expected:
                states[file_id] = state_on_drive(service_auth, file_id)
        if set(states.values()) == {expected}:
            return states
        if time.monotonic() > deadline:
            return states
        time.sleep(pause)
        pause = min(2 * pause, 10)


def state_on_drive(service_auth, file_id):
    item = GoogleDrive(service_auth).CreateFile({"id": file_id})
    try:
        pydrive_retry(item.FetchMetadata, fields="trashed")
    except ApiRequestError as error:
        if error.error["code"] == 404:
            return "is gone"
        raise
    return "is in the trash" if item["trashed"] else "is in place"


@pytest.mark.parametrize("trash_only", [True, False], ids=["trash", "delete"])
def test_bounded_rm_removes_shallow_siblings_and_keeps_deeper_contents(
    service_auth, remote_dir_id, same_name_files, trash_only
):
    fs = GDriveFileSystem(remote_dir_id, service_auth, trash_only=trash_only)
    # "mid" sorts between "a.txt" and "same.txt".
    create_on_drive(service_auth, remote_dir_id, "a.txt", "a")
    create_on_drive(service_auth, remote_dir_id, "empty")
    sub = create_on_drive(service_auth, remote_dir_id, "mid")
    deep = create_on_drive(service_auth, sub["id"], "deep.txt", "deep")

    deep_path = f"{remote_dir_id}/mid/deep.txt"
    assert fs.exists(deep_path)

    fs.rm(remote_dir_id, recursive=True, maxdepth=1)

    reader = GDriveFileSystem(
        remote_dir_id, service_auth, skip_instance_cache=True
    )
    assert reader.find(remote_dir_id, withdirs=True) == [
        remote_dir_id,
        f"{remote_dir_id}/mid",
        f"{remote_dir_id}/mid/deep.txt",
    ]
    removed = "is in the trash" if trash_only else "is gone"
    assert [state_on_drive(service_auth, i) for i in same_name_files] == [
        removed,
        removed,
    ]
    assert state_on_drive(service_auth, deep["id"]) == "is in place"

    assert fs.upload_fobj(BytesIO(b"updated"), deep_path)["id"] == deep["id"]

    fs.rm(remote_dir_id, recursive=True, maxdepth=2)
    assert state_on_drive(service_auth, remote_dir_id) == removed


def test_rm_recursive_of_a_path_two_folders_share_raises_and_keeps_both(
    service_auth, fs_factory
):
    _, base_item = fs_factory()
    name = uuid.uuid4().hex
    top = create_on_drive(service_auth, base_item["id"], name)["id"]
    for file_name in ("a.txt", "b.txt"):
        folder = create_on_drive(service_auth, top, "dup")
        create_on_drive(service_auth, folder["id"], file_name, file_name)
    fs = GDriveFileSystem(base_item["id"], service_auth)
    path = f"{base_item['id']}/{name}"

    with pytest.raises(FileExistsError):
        fs.rm([path + "/dup", path + "/dup/b.txt"], recursive=True)

    kept = GDriveFileSystem(base_item["id"], service_auth).find(path)
    assert kept == [path + "/dup/a.txt", path + "/dup/b.txt"]


def test_recursive_rm_refuses_a_name_shared_by_a_file_and_a_folder(
    fs,
    service_auth,
    remote_dir,
    remote_dir_id,
    file_and_folder_with_same_name,
    drive_calls,
):
    file_id, folder_id, child_id = file_and_folder_with_same_name
    drive_calls.clear()

    with pytest.raises(FileExistsError):
        fs.rm(remote_dir + "/dup", recursive=True)

    assert_only_path_lookups(fs, drive_calls)
    assert set(ids_in(service_auth, remote_dir_id)) == {file_id, folder_id}
    assert ids_in(service_auth, folder_id) == [child_id]


def test_rm_without_recursive_of_a_folder_with_files_raises_and_keeps_them(
    fs, fs_factory, remote_dir
):
    make_tree(fs, remote_dir + "/tree")
    with pytest.raises(OSError) as error:
        fs.rm(remote_dir + "/tree")
    assert error.value.errno == errno.ENOTEMPTY
    kept = fs_factory()[0].find(remote_dir + "/tree")
    assert [path.removeprefix(remote_dir) for path in kept] == [
        "/tree/a.txt",
        "/tree/b.txt",
        "/tree/sub/c.txt",
    ]


def test_rm_without_recursive_of_an_empty_folder_removes_it(
    fs, fs_factory, remote_dir
):
    fs.makedirs(remote_dir + "/empty")
    fs.rm(remote_dir + "/empty")
    assert not fs_factory()[0].exists(remote_dir + "/empty")


@pytest.mark.parametrize("recursive", [False, True])
def test_rm_of_a_path_iterator_removes_the_file(
    fs, fs_factory, remote_dir, recursive
):
    fs.touch(remote_dir + "/a.txt")
    fs.rm(iter([remote_dir + "/a.txt"]), recursive=recursive)
    assert not fs_factory()[0].exists(remote_dir + "/a.txt")


@pytest.fixture
def folder_with_a_file(service_auth, fs_factory, request):
    drive = GoogleDrive(service_auth)
    base_id = fs_factory()[1]["id"]
    folder = drive.CreateFile(
        {
            "name": uuid.uuid4().hex,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [base_id],
        }
    )
    pydrive_retry(folder.Upload)
    request.addfinalizer(lambda: pydrive_retry(folder.Delete))
    file = drive.CreateFile({"name": "a.txt", "parents": [folder["id"]]})
    file.SetContentString("a")
    pydrive_retry(file.Upload)
    return folder["id"]


def assert_missing(fs, root, drive_calls):
    child = f"{root}/a.txt"
    drive_calls.clear()
    for path in (root, child):
        with pytest.raises(FileNotFoundError):
            fs.ls(path)
        with pytest.raises(FileNotFoundError):
            fs.info(path)
        assert not fs.exists(path)
    with pytest.raises(FileNotFoundError):
        fs.cat_file(child)
    # As for any missing path, find() and walk() return nothing.
    assert fs.find(root) == []
    assert fs.find(child) == []
    assert fs.find(root, withdirs=True, detail=True) == {}
    assert fs.find(child, detail=True) == {}
    assert list(fs.walk(root)) == []
    with pytest.raises(FileNotFoundError):
        fs.pipe_file(f"{root}/c.txt", b"c")
    with pytest.raises(FileNotFoundError):
        fs.rm_file(root)
    # Drive can still list children and accept writes in a trashed folder.
    # Every operation above must stop at the metadata check.
    assert set(drive_calls) == {"drive.files.get"}


def test_folder_id_root_trashed_by_another_client_is_missing_with_or_without_cache(
    service_auth, folder_with_a_file, drive_calls
):
    root = folder_with_a_file
    cached = GDriveFileSystem(root, service_auth, skip_instance_cache=True)
    assert cached.ls(root) == [f"{root}/a.txt"]
    # After a write the filesystem holds IDs that Drive generated for later ones.
    cached.pipe_file(f"{root}/b.txt", b"b")

    pydrive_retry(GoogleDrive(service_auth).CreateFile({"id": root}).Trash)

    # The filesystem learns of changes by other clients when told to.
    cached.invalidate_cache()
    assert_missing(cached, root, drive_calls)
    new = GDriveFileSystem(root, service_auth, skip_instance_cache=True)
    assert_missing(new, root, drive_calls)


@pytest.fixture
def google_files(fs, remote_dir, remote_dir_id):
    """A folder of Google files, a plain file and shortcuts."""
    fs.pipe_file(remote_dir + "/data.txt", b"data")

    def create(name, kind, **metadata):
        item = fs.client.CreateFile(
            {
                "name": name,
                "mimeType": f"application/vnd.google-apps.{kind}",
                "parents": [remote_dir_id],
                **metadata,
            }
        )
        pydrive_retry(item.Upload)
        return item

    document = create("doc", "document")
    create("sheet", "spreadsheet")
    create("slides", "presentation")
    create("drawing", "drawing")
    create("form", "form")
    create(
        "doc-link", "shortcut", shortcutDetails={"targetId": document["id"]}
    )
    # The shortcut points at the folder it is in.
    create(
        "folder-link", "shortcut", shortcutDetails={"targetId": remote_dir_id}
    )
    return remote_dir


def test_recursive_get_after_google_files_writes_office_files_and_skips_the_rest(
    fs, tmp_path, google_files, caplog
):
    archive = f"{google_files}/archive"
    fs.makedirs(archive)
    fs.pipe_file(f"{archive}/note.txt", b"archive")
    create_shortcut(
        fs.client,
        fs._get_item_id(google_files),
        "old-reports",
        fs._get_item_id(archive),
    )
    target = tmp_path / "target"
    fs.get(google_files, str(target), recursive=True)
    office = ["doc-link.docx", "doc.docx", "sheet.xlsx", "slides.pptx"]
    assert sorted(os.listdir(target)) == sorted(
        [*office, "data.txt", "drawing.svg", "archive", "old-reports"]
    )
    for directory in ("archive", "old-reports"):
        assert (target / directory / "note.txt").read_bytes() == b"archive"
    assert {name: (target / name).read_bytes()[:2] for name in office} == (
        dict.fromkeys(office, b"PK")
    )
    assert b"<svg" in (target / "drawing.svg").read_bytes()
    assert (target / "data.txt").read_bytes() == b"data"
    skipped = [m for m in caplog.messages if m.startswith("Skipping ")]
    assert (
        f"Skipping {google_files}/folder-link: folder shortcut points to an ancestor"
        in skipped
    )
    assert sorted(m.split(":")[0] for m in skipped) == [
        f"Skipping {google_files}/folder-link",
        f"Skipping {google_files}/form",
    ]


def test_google_doc_opens_as_docx_by_path_and_by_id(
    fs, workspace_files, service_auth
):
    path = workspace_files
    assert fs.cat_file(path)[:2] == b"PK"
    for name in (path, path + "-link"):
        item_id = fs._get_item_id(name)
        mounted = GDriveFileSystem(item_id, service_auth)
        with mounted.open(item_id) as stream:
            assert stream.read(2) == b"PK"


def test_get_keeps_the_first_file_when_a_doc_and_a_binary_share_a_local_name(
    fs, remote_dir, remote_dir_id, tmp_path, caplog, answered_requests
):
    doc = fs.client.CreateFile(
        {
            "name": "report",
            "mimeType": "application/vnd.google-apps.document",
            "parents": [remote_dir_id],
        }
    )
    pydrive_retry(doc.Upload)
    path = remote_dir + "/report"
    fs.pipe_file(path + ".docx", b"stored")
    answered_requests.clear()

    fs.get([path, path + ".docx"], f"{tmp_path}/")

    saved = tmp_path / "report.docx"
    assert list(tmp_path.iterdir()) == [saved]
    with ZipFile(saved) as archive:
        assert "word/document.xml" in archive.namelist()
    (download,) = media_requests(answered_requests)
    assert urlsplit(download).path.endswith(f"/{doc['id']}/export")
    skipped = [m for m in caplog.messages if m.startswith("Skipping ")]
    assert skipped == [
        f"Skipping {path}.docx: another item was saved as {make_path_posix(str(saved))}"
    ]


@pytest.mark.parametrize("name", ["form", "folder-link"])
def test_cat_file_after_an_item_with_no_download_raises(
    fs, google_files, name
):
    with pytest.raises(FileNotDownloadableError):
        fs.cat_file(f"{google_files}/{name}")


@pytest.fixture
def downloads(observe_http):
    """The range asked for and the bytes received in each download."""
    seen = []

    def record(_method, uri, status, *, headers, content):
        if 200 <= status < 300 and "alt=media" in uri:
            asked = {k.lower(): v for k, v in (headers or {}).items()}
            seen.append((asked.get("range"), len(content)))

    observe_http(record)
    return seen


@pytest.fixture(scope="module")
def two_mib_file(fs_factory, base_remote_dir):
    """A file that the read tests share and do not change."""
    data = os.urandom(2 * 1024 * 1024)
    path = f"{base_remote_dir}/{uuid.uuid4().hex}.bin"
    fs_factory()[0].pipe_file(path, data)
    return path, data


def test_head_downloads_only_the_bytes_asked_for(fs, two_mib_file, downloads):
    path, data = two_mib_file
    assert fs.head(path, 10) == data[:10]
    assert downloads == [("bytes=0-9", 10)]


def test_mixed_range_on_a_shortcut_uses_the_target_size(
    fs, service_auth, remote_dir, remote_dir_id, downloads
):
    target = create_on_drive(service_auth, remote_dir_id, "note", "0123456789")
    create_shortcut(fs.client, remote_dir_id, "link", target["id"])
    assert fs.cat_file(remote_dir + "/link", -3, 9) == b"78"
    assert downloads == [("bytes=7-8", 2)]


def test_tail_downloads_only_the_bytes_asked_for(fs, two_mib_file, downloads):
    path, data = two_mib_file
    assert fs.tail(path, 10) == data[-10:]
    assert downloads == [("bytes=2097142-2097151", 10)]


@pytest.mark.parametrize("size", [0, -5])
def test_tail_of_no_bytes_downloads_nothing(fs, two_mib_file, downloads, size):
    path, _ = two_mib_file
    assert fs.tail(path, size) == b""
    assert downloads == []


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (5, 15),
        (-10, -5),
        (5, -5),
        (-10, 2 * 1024 * 1024 - 5),
        (2 * 1024 * 1024 - 3, None),
        (3 * 1024 * 1024, None),
    ],
    ids=[
        "middle",
        "from-the-end",
        "start-to-before-the-end",
        "end-to-a-position",
        "to-the-end",
        "past-the-end",
    ],
)
def test_cat_file_of_a_range_returns_those_bytes(fs, two_mib_file, start, end):
    path, data = two_mib_file
    assert fs.cat_file(path, start, end) == data[start:end]


def test_head_of_an_empty_file_is_empty(fs, remote_dir):
    fs.pipe_file(remote_dir + "/empty", b"")
    assert fs.head(remote_dir + "/empty") == b""


def test_cat_file_of_a_range_of_a_compressed_file_returns_uncompressed_bytes(
    fs, remote_dir
):
    path = remote_dir + "/data.gz"
    fs.pipe_file(path, gzip.compress(b"abcdefghij"))
    assert fs.cat_file(path, end=5, compression="gzip") == b"abcde"


# Drive gives a Google Doc a size that is not the length of its export.
@pytest.mark.parametrize(
    ("start", "end"),
    [(0, 5), (-3, -1), (-3, None), (-3, 10)],
    ids=["head", "before-the-end", "tail", "end-to-a-position"],
)
def test_cat_file_of_a_range_of_a_google_doc_slices_its_export(
    fs, workspace_files, start, end
):
    path = workspace_files
    assert fs.cat_file(path, start, end) == fs.cat_file(path)[start:end]


@pytest.mark.parametrize(
    ("start", "end"), [(0, 5), (-10, -5)], ids=["from-start", "from-end"]
)
def test_cat_file_of_a_range_of_a_folder_raises_is_a_directory_error(
    fs, remote_dir, start, end
):
    fs.makedirs(remote_dir + "/dir")
    with pytest.raises(IsADirectoryError):
        fs.cat_file(remote_dir + "/dir", start, end)


def test_head_of_a_folder_opened_by_its_id_raises_is_a_directory_error(
    service_auth, fs_factory
):
    _, base = fs_factory()
    with pytest.raises(IsADirectoryError):
        GDriveFileSystem(base["id"], service_auth).head(base["id"])


def test_head_of_a_deleted_file_id_raises_file_not_found_error(
    service_auth, fs_factory
):
    _, base = fs_factory()
    file = GoogleDrive(service_auth).CreateFile(
        {"name": uuid.uuid4().hex, "parents": [base["id"]]}
    )
    file.SetContentString("data")
    pydrive_retry(file.Upload)
    pydrive_retry(file.Delete)
    with pytest.raises(FileNotFoundError):
        GDriveFileSystem(file["id"], service_auth).head(file["id"], 1)


class CutBody:
    """A response body whose connection drops after some bytes."""

    def __init__(self, raw, size):
        self.raw = raw
        self.left = size

    def stream(self, amt, decode_content=None):
        while self.left and (data := self.raw.read(min(amt, self.left))):
            self.left -= len(data)
            yield data
        raise ProtocolError("Connection broken: the test cut it")

    def __getattr__(self, name):
        return getattr(self.raw, name)


@pytest.fixture
def streamed(service_auth, monkeypatch):
    """Record the ranges of successful streamed Drive responses.

    With cut_after, the first body breaks off after that many bytes, and
    before_resume runs before the second request is sent.
    """

    sessions = []

    def install(cut_after=None, before_resume=None):
        session = AuthorizedSession(service_auth.credentials)
        sessions.append(session)
        adapter = session.get_adapter("https://")
        send = adapter.send
        ranges = []

        def record(request, **kwargs):
            nonlocal before_resume
            media = "alt=media" in request.url
            if media and len(ranges) == 1 and before_resume is not None:
                before_resume()
                before_resume = None
            response = send(request, **kwargs)
            if media and 200 <= response.status_code < 300:
                if cut_after is not None and not ranges:
                    response.raw = CutBody(response.raw, cut_after)
                ranges.append(request.headers.get("range"))
            return response

        monkeypatch.setattr(adapter, "send", record)
        monkeypatch.setattr(
            service_auth.thread_local, "session", session, raising=False
        )
        return ranges

    yield install
    for session in sessions:
        session.close()


@pytest.mark.parametrize(
    "block_size",
    [None, "default", 512 * 1024],
    ids=["none", "default", "512KiB"],
)
def test_reads_after_open_stream_the_file_in_one_request(
    fs, two_mib_file, streamed, block_size
):
    path, data = two_mib_file
    ranges = streamed()
    with fs.open(path, "rb", block_size=block_size) as stream:
        pieces = iter(lambda: stream.read(100 * 1024), b"")
        assert b"".join(pieces) == data
    assert ranges == [None]


def test_read_after_a_dropped_connection_resumes_at_the_next_byte(
    fs, two_mib_file, streamed
):
    path, data = two_mib_file
    ranges = streamed(cut_after=300 * 1024)
    with fs.open(path, "rb", block_size=256 * 1024) as stream:
        assert stream.read() == data
    assert ranges == [None, f"bytes={300 * 1024}-"]


def test_get_file_after_a_dropped_connection_resumes_and_matches_the_md5(
    fs, two_mib_file, streamed, tmp_path
):
    path, data = two_mib_file
    ranges = streamed(cut_after=300 * 1024)
    fs.get_file(path, tmp_path / "copy", block_size=256 * 1024)
    assert (tmp_path / "copy").read_bytes() == data
    assert ranges == [None, f"bytes={300 * 1024}-"]


@pytest.mark.parametrize(
    "new_size", [1024 * 1024, 1024 * 1024 + 1], ids=["same-size", "new-size"]
)
def test_get_file_keeps_previous_local_copy_if_drive_changes_during_resume(
    service_auth, fs_factory, base_remote_dir, streamed, tmp_path, new_size
):
    fs, base = fs_factory()
    file = GoogleDrive(service_auth).CreateFile(
        {"name": uuid.uuid4().hex, "parents": [base["id"]]}
    )
    file.content = BytesIO(os.urandom(1024 * 1024))
    pydrive_retry(file.Upload)

    def overwrite():
        file.content = BytesIO(os.urandom(new_size))
        pydrive_retry(file.Upload)

    ranges = streamed(cut_after=300 * 1024, before_resume=overwrite)
    target = tmp_path / "copy"
    target.write_bytes(b"previous local copy")
    with pytest.raises(OSError, match="changed") as error:
        fs.get_file(
            f"{base_remote_dir}/{file['name']}", target, block_size=256 * 1024
        )
    assert error.value.errno == errno.EIO
    assert ranges == [None, f"bytes={300 * 1024}-"]
    assert target.read_bytes() == b"previous local copy"
    assert list(tmp_path.iterdir()) == [target]


def test_get_file_of_a_google_doc_writes_its_export_unchecked(
    fs, workspace_files, tmp_path
):
    fs.get_file(workspace_files, tmp_path / "doc")
    with ZipFile(tmp_path / "doc") as document:
        assert b">text<" in document.read("word/document.xml")


def traced_peak(call):
    """The most Python memory, in bytes, that the call held at once."""
    tracemalloc.start()
    try:
        call()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_get_file_of_2_mib_after_1_byte_holds_under_512_kib_more(
    fs, two_mib_file, streamed, remote_dir, tmp_path
):
    path, data = two_mib_file
    fs.pipe_file(remote_dir + "/byte", b"x")
    ranges = streamed()
    small = traced_peak(
        lambda: fs.get_file(
            remote_dir + "/byte", tmp_path / "byte", block_size=64 * 1024
        )
    )
    large = traced_peak(
        lambda: fs.get_file(path, tmp_path / "copy", block_size=64 * 1024)
    )
    assert (tmp_path / "copy").read_bytes() == data
    assert ranges == [None, None]
    # The Google client builds about 1 MiB of method docs for any download.
    assert large - small < 512 * 1024, (small, large)


@pytest.mark.parametrize(
    ("start", "end", "first", "last"),
    [
        (0, -10, 0, 2 * 1024 * 1024 - 11),
        (-10, -5, 2 * 1024 * 1024 - 10, 2 * 1024 * 1024 - 6),
    ],
    ids=["start-to-before-the-end", "from-the-end"],
)
def test_cat_file_of_a_range_to_before_the_end_downloads_only_its_bytes(
    fs, two_mib_file, downloads, start, end, first, last
):
    path, data = two_mib_file
    assert fs.cat_file(path, start, end) == data[start:end]
    assert downloads == [(f"bytes={first}-{last}", last - first + 1)]


def test_cat_file_to_before_the_end_after_opening_a_file_id_reads_to_the_end(
    service_auth, fs_factory, downloads
):
    _, base = fs_factory()
    file = GoogleDrive(service_auth).CreateFile(
        {"name": uuid.uuid4().hex, "parents": [base["id"]]}
    )
    file.SetContentString("0123456789abcdef")
    pydrive_retry(file.Upload)
    fs = GDriveFileSystem(file["id"], service_auth)
    assert fs.cat_file(file["id"], 2, -3) == b"23456789abc"
    assert downloads == [("bytes=2-", 14)]


@pytest.fixture(scope="module")
def big_listing_id(service_auth):
    """The permanent big-listing folder's ID, once its marker is checked."""
    folder_id = big_listing.ready_folder_id(service_auth)
    if folder_id is None:
        pytest.fail(
            f"The big-listing folder {big_listing.PATH} is missing or "
            f"incomplete. {big_listing.REBUILD}"
        )
    return folder_id


@pytest.fixture(params=["folder ID", "path"])
def big_listing_root(request, big_listing_id):
    """The big-listing folder as DVC mounts it, by ID, and by its path."""
    return {"folder ID": big_listing_id, "path": big_listing.PATH}[
        request.param
    ]


@pytest.fixture
def listings(monkeypatch):
    """Each listing page Drive sends: query, number of files, first page."""
    pages = []
    execute = HttpRequest.execute

    def record(request, *args, **kwargs):
        result = execute(request, *args, **kwargs)
        if request.methodId == "drive.files.list":
            # A query too long for the URL is sent in the body instead.
            sent = urlsplit(request.uri).query or request.body
            if isinstance(sent, bytes):
                sent = sent.decode("ascii")
            params = dict(parse_qsl(sent))
            first = "pageToken" not in params
            pages.append((params["q"], len(result.get("files", [])), first))
        return result

    monkeypatch.setattr(HttpRequest, "execute", record)
    return pages


def test_ls_after_building_1001_files_returns_each_once_from_several_pages(
    service_auth, big_listing_root, listings
):
    fs = GDriveFileSystem(
        big_listing_root, service_auth, skip_instance_cache=True
    )
    entries = fs.ls(big_listing_root + "/flat", detail=True)
    sizes = sorted(
        (posixpath.basename(entry["name"]), entry["size"]) for entry in entries
    )
    assert sizes == [
        (big_listing.flat_name(n), len(big_listing.flat_content(n)))
        for n in range(big_listing.FLAT_FILES)
    ]
    # Name lookups resolve the path; the other pages list the folder.
    pages = [files for query, files, _ in listings if "name=" not in query]
    assert sum(pages) == big_listing.FLAT_FILES
    assert 2 <= len(pages) <= 11, pages


def test_find_after_building_51_folders_lists_their_children_in_two_queries(
    service_auth, big_listing_root, listings
):
    fs = GDriveFileSystem(
        big_listing_root, service_auth, skip_instance_cache=True
    )
    found = fs.find(big_listing_root + "/tree", detail=True)
    # A file listed under the wrong folder keeps its own folder's checksum.
    checksums = {path: entry["checksum"] for path, entry in found.items()}
    assert checksums == {
        f"{big_listing_root}/tree/{big_listing.tree_folder(n)}/"
        f"{big_listing.TREE_FILE}": hashlib.md5(
            big_listing.tree_content(n)
        ).hexdigest()
        for n in range(big_listing.TREE_FOLDERS)
    }
    # The tree folder is asked about alone, its 51 children 50 and 1 at a time.
    parents = [
        query.count(" in parents")
        for query, _, first in listings
        if first and "name=" not in query
    ]
    assert sorted(parents) == [1, 1, 50]


def test_find_pages_through_children_of_several_parents(
    service_auth, big_listing_root, listings
):
    fs = GDriveFileSystem(
        big_listing_root, service_auth, skip_instance_cache=True
    )
    found = fs.find(big_listing_root, detail=True)
    expected = {
        f"{big_listing_root}/flat/{big_listing.flat_name(n)}"
        for n in range(big_listing.FLAT_FILES)
    }
    expected.add(f"{big_listing_root}/{big_listing.MARKER}")
    for n in range(big_listing.TREE_FOLDERS):
        path = posixpath.join(
            big_listing_root,
            "tree",
            big_listing.tree_folder(n),
            big_listing.TREE_FILE,
        )
        expected.add(path)
        assert (
            found[path]["checksum"]
            == hashlib.md5(big_listing.tree_content(n)).hexdigest()
        )
    assert set(found) == expected
    pages = [
        (size, first)
        for q, size, first in listings
        if q.count(" in parents") == 2 and "name=" not in q
    ]
    assert (
        sum(size for size, _ in pages)
        == big_listing.FLAT_FILES + big_listing.TREE_FOLDERS
    )
    assert [first for _, first in pages] == [True] + [False] * (len(pages) - 1)
    assert len(pages) >= 2


@pytest.fixture(scope="module")
def listed_tree(service_auth, fs_factory, base_remote_dir):
    """A folder with a file, a subfolder and two files of one name."""
    name = uuid.uuid4().hex
    folder = create_on_drive(service_auth, fs_factory()[1]["id"], name)["id"]
    create_on_drive(service_auth, folder, "a.txt", "a")
    nested = create_on_drive(service_auth, folder, "nested")["id"]
    create_on_drive(service_auth, nested, "b.txt", "b")
    create_on_drive(service_auth, folder, "same.txt", "first")
    create_on_drive(service_auth, folder, "same.txt", "second")
    return f"{base_remote_dir}/{name}"


@pytest.fixture
def answered_requests(observe_http, service_auth, monkeypatch):
    """The method and URL of every request of this thread that Drive did.

    A request that Drive refused, for example with a rate limit, and that
    the filesystem then repeated, counts once.
    """
    answered = []

    def record(method, uri, status, **_):
        if status < 400:
            answered.append((method, uri))

    observe_http(record)
    session = service_auth._download_session()
    send_stream = session.send

    def send_download(request, **kwargs):
        response = send_stream(request, **kwargs)
        record(request.method, request.url, response.status_code)
        return response

    monkeypatch.setattr(session, "send", send_download)
    return answered


def media_requests(requests):
    return [
        uri
        for _, uri in requests
        if dict(parse_qsl(urlsplit(uri).query)).get("alt") == "media"
    ]


@pytest.mark.parametrize(
    ("suffix", "recursive", "expected_files"),
    [
        pytest.param(
            "", True, {"a.txt", "nested/b.txt", "same.txt"}, id="tree"
        ),
        pytest.param("/*.txt", False, {"a.txt", "same.txt"}, id="glob"),
    ],
)
def test_get_after_making_a_tree_sends_only_its_listing_and_downloads(
    fs_factory,
    listed_tree,
    tmp_path,
    answered_requests,
    suffix,
    recursive,
    expected_files,
):
    source = listed_tree + suffix
    target = tmp_path / "target"
    lister, _ = fs_factory()
    lister.expand_path(source, recursive=recursive)
    listing = len(answered_requests)
    answered_requests.clear()

    getter, _ = fs_factory()
    getter.get(source, str(target), recursive=recursive)

    count = len(expected_files)
    assert len(media_requests(answered_requests)) == count
    assert len(answered_requests) == listing + count
    downloaded = {
        path.relative_to(target).as_posix(): path.read_bytes()
        for path in target.rglob("*")
        if path.is_file()
    }
    same = getter.cat_file(listed_tree + "/same.txt")
    expected = {
        rel: {"a.txt": b"a", "nested/b.txt": b"b", "same.txt": same}[rel]
        for rel in expected_files
    }
    assert downloaded == expected


def test_recursive_copy_after_making_a_tree_searches_for_no_file_name(
    fs, listed_tree, answered_requests
):
    target = listed_tree + "-copy"

    fs.copy(listed_tree, target, recursive=True)

    queries = [
        dict(parse_qsl(urlsplit(uri).query)).get("q", "")
        for _, uri in answered_requests
    ]
    names = ("'a.txt'", "'b.txt'", "'same.txt'")
    assert [q for q in queries if any(name in q for name in names)] == []
    paths = [(method, urlsplit(uri).path) for method, uri in answered_requests]
    copied = [
        path.removesuffix("/copy")
        for method, path in paths
        if method == "POST" and path.endswith("/copy")
    ]
    assert len(copied) == 3
    assert all(("GET", source) not in paths for source in copied)
    assert fs.cat_file(target + "/a.txt") == b"a"
    assert fs.cat_file(target + "/nested/b.txt") == b"b"
    same = fs.cat_file(listed_tree + "/same.txt")
    assert fs.cat_file(target + "/same.txt") == same


def test_recursive_copy_after_making_names_with_slashes_copies_what_a_lookup_finds(
    service_auth, fs, remote_dir, remote_dir_id
):
    create_on_drive(service_auth, remote_dir_id, "a.txt", "a")
    create_on_drive(service_auth, remote_dir_id, "../escaped.txt", "escaped")
    slashed = create_on_drive(service_auth, remote_dir_id, "x/y")["id"]
    create_on_drive(service_auth, slashed, "c.txt", "c")
    target = remote_dir + "-copy"

    fs.copy(remote_dir, target, recursive=True)

    assert fs.find(target) == [target + "/a.txt"]


class RemoveBeforeTransfer(fsspec.Callback):
    """Remove a file through another filesystem just before its transfer."""

    def __init__(self, path, other):
        super().__init__()
        self.path = path
        self.other = other

    def branched(self, path_1, path_2, **kwargs):
        if path_1 == self.path:
            self.other.rm_file(path_1)
        return fsspec.Callback()


@pytest.mark.parametrize("trash_only", [False, True], ids=["delete", "trash"])
def test_recursive_get_after_another_client_removes_a_listed_file(
    service_auth,
    fs,
    base_remote_dir,
    remote_dir,
    remote_dir_id,
    tmp_path,
    trash_only,
):
    create_on_drive(service_auth, remote_dir_id, "a.txt", "a")
    other = GDriveFileSystem(
        base_remote_dir,
        fs.client.auth,
        trash_only=trash_only,
        skip_instance_cache=True,
    )
    removal = RemoveBeforeTransfer(remote_dir + "/a.txt", other)

    target = tmp_path / "target"
    if trash_only:
        fs.get(remote_dir, str(target), recursive=True, callback=removal)
        assert (target / "a.txt").read_bytes() == b"a"
    else:
        with pytest.raises(FileNotFoundError):
            fs.get(remote_dir, str(target), recursive=True, callback=removal)
