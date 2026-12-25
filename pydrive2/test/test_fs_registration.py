import errno
import io
import json
import os
import stat
import subprocess
import sys
from urllib.parse import urlsplit

import fsspec
import pytest
from google.oauth2.credentials import Credentials

from pydrive2.auth import AuthError
from pydrive2.files import FOLDER_MIME_TYPE, ApiRequestError
from pydrive2.fs import GDriveAuthError, GDriveFileSystem
from pydrive2.fs.spec import _client_auth, _ensure_private_dir
from pydrive2.test.http_mock import error_response, query, response


def test_fs_import_propagates_missing_submodule():
    # A broken fsspec install should expose the missing dependency.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
sys.modules["fsspec.callbacks"] = None
try:
    import pydrive2.fs
except ModuleNotFoundError as exc:
    assert exc.name == "fsspec.callbacks"
else:
    raise AssertionError("Expected import failure")
""",
        ],
        check=True,
    )


def test_fsspec_discovers_backend_without_eager_import(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import fsspec, sys\n"
                "assert 'pydrive2.fs' not in sys.modules\n"
                "assert 'googleapiclient.discovery' not in sys.modules\n"
                "cls = fsspec.get_filesystem_class('gdrive')\n"
                "from pydrive2.fs import GDriveFileSystem\n"
                "assert cls is GDriveFileSystem\n"
                "from pydrive2.auth import GoogleAuth\n"
                "GoogleAuth()\n"
                "assert 'google_auth_oauthlib' not in sys.modules\n"
                "assert 'oauthlib' not in sys.modules\n"
                "assert 'webbrowser' not in sys.modules\n"
                "assert 'yaml' not in sys.modules"
            ),
        ],
        cwd=tmp_path,
        check=True,
    )


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"client_json": "{}"}, "client_id and client_secret"),
        ({"client_json_file_path": "token"}, "client_id and client_secret"),
        ({"client_id": "id"}, "client_id and client_secret"),
        (
            {
                "use_service_account": True,
                "client_id": "id",
                "client_secret": "secret",
            },
            "service account needs its key",
        ),
    ],
    ids=["token-only", "token-file-only", "no-secret", "service-no-key"],
)
def test_filesystem_names_the_credentials_it_needs(options, expected):
    with pytest.raises(ValueError, match=expected):
        GDriveFileSystem("root", **options)


_TEST_CLIENT_ID = "12345-abc.apps.googleusercontent.com"
_UNSAFE_CACHE_SEGMENTS = (
    "../other/default",
    "/tmp/evil",
    "a/b",
    "a\\b",
    "..",
    ".",
    "...",
    ".. ",
    "foo.",
    "   ",
    "bad\x00name",
    "C:evil",
    ":evil",
    "default.json:evil",
    123,
)


def _mount_with_token_cache(
    monkeypatch, mocker, cache_root, client_id=_TEST_CLIENT_ID, profile=None
):
    monkeypatch.delenv("GDRIVE_NON_INTERACTIVE", raising=False)
    mocker.patch(
        "pydrive2.fs.spec._user_cache_dir", return_value=str(cache_root)
    )
    mocker.patch(
        "google_auth_oauthlib.flow.InstalledAppFlow.run_local_server",
        return_value=Credentials("token"),
    )
    old_umask = os.umask(0o000) if os.name != "nt" else None
    try:
        return GDriveFileSystem(
            "root",
            client_id=client_id,
            client_secret="secret",
            profile=profile,
            skip_instance_cache=True,
        )
    finally:
        if old_umask is not None:
            os.umask(old_umask)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *[("profile", value) for value in (*_UNSAFE_CACHE_SEGMENTS, False)],
        *[("client_id", value) for value in _UNSAFE_CACHE_SEGMENTS],
    ],
)
def test_filesystem_rejects_unsafe_cache_segments_without_creating_cache(
    tmp_path, mocker, field, value
):
    mocker.patch(
        "pydrive2.fs.spec._user_cache_dir",
        return_value=str(tmp_path / "pydrive2fs"),
    )
    login = mocker.patch(
        "google_auth_oauthlib.flow.InstalledAppFlow.run_local_server"
    )
    options = {
        "client_id": _TEST_CLIENT_ID,
        "client_secret": "secret",
        "skip_instance_cache": True,
        field: value,
    }
    with pytest.raises(ValueError, match=f"Invalid {field}"):
        GDriveFileSystem("root", **options)
    assert list(tmp_path.iterdir()) == []
    login.assert_not_called()


@pytest.mark.parametrize("client_id", ["", None])
def test_client_auth_rejects_empty_client_id_without_creating_cache(
    tmp_path, mocker, client_id
):
    mocker.patch(
        "pydrive2.fs.spec._user_cache_dir",
        return_value=str(tmp_path / "pydrive2fs"),
    )
    with pytest.raises(ValueError, match="Invalid client_id"):
        _client_auth(client_id=client_id, client_secret="secret")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("profile", "expected_filename"),
    [
        ("work-2.0", "work-2.0.json"),
        (None, "default.json"),
        ("", "default.json"),
    ],
)
def test_filesystem_creates_private_token_cache_dir_for_valid_segments(
    tmp_path, monkeypatch, mocker, profile, expected_filename
):
    cache_root = tmp_path / "pydrive2fs"
    fs = _mount_with_token_cache(
        monkeypatch, mocker, cache_root, profile=profile
    )

    v2_dir = cache_root / "v2"
    cache_dir = v2_dir / _TEST_CLIENT_ID
    assert fs.client.auth.credentials.token == "token"
    assert (cache_dir / expected_filename).is_file()
    if os.name != "nt":
        for directory in (cache_root, v2_dir, cache_dir):
            assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700


def test_ensure_private_dir_does_not_swallow_permission_error(
    tmp_path, mocker
):
    target = tmp_path / "cache"
    target.mkdir()
    mocker.patch(
        "pydrive2.fs.spec.os.makedirs",
        side_effect=PermissionError(errno.EACCES, "denied", str(target)),
    )
    with pytest.raises(PermissionError, match="denied"):
        _ensure_private_dir(str(target))


def test_ensure_private_dir_raises_when_path_is_a_file(tmp_path):
    target = tmp_path / "cache"
    target.write_text("not a dir", encoding="utf-8")
    with pytest.raises(FileExistsError):
        _ensure_private_dir(str(target))


def test_ensure_private_dir_allows_existing_dir_on_read_only_fs(
    tmp_path, mocker
):
    existing = tmp_path / "cache"
    existing.mkdir()
    missing = tmp_path / "missing"
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("x", encoding="utf-8")
    mocker.patch(
        "pydrive2.fs.spec.os.makedirs",
        side_effect=OSError(errno.EROFS, "Read-only file system"),
    )
    _ensure_private_dir(str(existing))
    for path in (missing, not_a_dir):
        with pytest.raises(OSError) as exc:
            _ensure_private_dir(str(path))
        assert exc.value.errno == errno.EROFS


def test_filesystem_preserves_existing_cache_dir_permissions(
    tmp_path, monkeypatch, mocker
):
    cache_root = tmp_path / "pydrive2fs"
    cache_root.mkdir()
    if os.name != "nt":
        os.chmod(cache_root, 0o755)
    fs = _mount_with_token_cache(monkeypatch, mocker, cache_root)

    v2_dir = cache_root / "v2"
    cache_dir = v2_dir / _TEST_CLIENT_ID
    assert fs.client.auth.credentials.token == "token"
    assert (cache_dir / "default.json").is_file()
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(cache_root).st_mode) == 0o755
        for directory in (v2_dir, cache_dir):
            assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
        os.chmod(cache_dir, 0o755)
        _ensure_private_dir(str(cache_dir))
        assert stat.S_IMODE(os.stat(cache_dir).st_mode) == 0o755


def test_filesystem_factory(mock_drive):
    with pytest.raises(ValueError, match="client_id and client_secret"):
        fsspec.filesystem("gdrive")
    drive, requests = mock_drive()
    fs = fsspec.filesystem("gdrive", google_auth=drive.auth)
    assert (fs.root, fs.base) == ("root", "")
    mounted = GDriveFileSystem("FoLdEr/sub", google_auth=drive.auth)
    assert (mounted.root, mounted.base) == ("FoLdEr", "sub")
    assert not requests


def test_open_by_file_id(mock_drive):
    drive, requests = mock_drive(({"status": "200"}, b"contents"))
    with fsspec.open("gdrive://FiLe_ID", google_auth=drive.auth) as stream:
        assert stream.read() == b"contents"
    (download,) = requests
    assert urlsplit(download[0]).path == "/drive/v3/files/FiLe_ID"
    assert query(download)["alt"] == ["media"]


def test_open_files_reuses_folder_lookup(mock_drive):
    def entry(name, item_id, mime_type="text/plain"):
        return response(
            {"files": [{"name": name, "id": item_id, "mimeType": mime_type}]}
        )

    drive, requests = mock_drive(
        response({"driveId": "shared"}),
        entry("sub", "sub-ID", FOLDER_MIME_TYPE),
        entry("a", "file-a"),
        ({"status": "200"}, b"one"),
        entry("b", "file-b"),
        ({"status": "200"}, b"two"),
        response({"files": []}),
    )
    prefix = "gdrive://FoLdEr/sub"
    options = {"google_auth": drive.auth}
    first, second = fsspec.open_files(
        [prefix + "/a", prefix + "/b"], **options
    )
    reopened = fsspec.open(prefix + "/b", **options)
    assert not requests
    with first as a, second as b:
        assert (a.read(), b.read()) == (b"one", b"two")
    assert reopened.fs.ls(prefix) == []
    shared, sub, a_lookup, _, b_lookup, _, listing = requests
    assert urlsplit(shared[0]).path.endswith("/FoLdEr")
    assert "'FoLdEr' in parents" in query(sub)["q"][0]
    assert all(
        "'sub-ID' in parents" in query(r)["q"][0]
        for r in (a_lookup, b_lookup, listing)
    )
    assert query(listing)["driveId"] == ["shared"]


def test_missing_file_id(mock_drive):
    drive, requests = mock_drive(error_response(404, "notFound"))
    fs, path = fsspec.core.url_to_fs(
        "gdrive://Missing", google_auth=drive.auth
    )
    assert not fs.exists(path)
    assert len(requests) == 1
    with pytest.raises(ValueError, match="folder ID and name"):
        fs.open(path, "wb")
    with pytest.raises(ValueError, match="outside Drive root"):
        fs.ls("gdrive://Other/sub")


@pytest.mark.parametrize(
    "url",
    [
        "gdrive://",
        "gdrive://root",
        "gdrive://FoLdEr/",
        "gdrive://appDataFolder",
    ],
)
def test_writes_require_filename(mock_drive, tmp_path, url):
    drive, requests = mock_drive()
    fs, path = fsspec.core.url_to_fs(url, google_auth=drive.auth)
    local = tmp_path / "input"
    local.write_bytes(b"content")
    for destination in (url, path):
        with pytest.raises(ValueError, match="folder ID and name"):
            fs.open(destination, "wb")
        with pytest.raises(ValueError, match="folder ID and name"):
            fs.upload_fobj(io.BytesIO(), destination)
        with pytest.raises(ValueError, match="folder ID and name"):
            fs.put_file(local, destination)
    assert not requests


SOURCE_LOOKUP = response(
    {"files": [{"name": "source", "id": "S", "mimeType": "text/plain"}]}
)


@pytest.mark.parametrize(
    ("url", "responses"),
    [
        ("gdrive://", [SOURCE_LOOKUP]),
        ("gdrive://root", [SOURCE_LOOKUP]),
        (
            "gdrive://FoLdEr/",
            [response({"mimeType": FOLDER_MIME_TYPE}), SOURCE_LOOKUP],
        ),
        ("gdrive://appDataFolder", [SOURCE_LOOKUP]),
    ],
)
def test_copying_a_file_onto_the_root_requires_a_filename(
    mock_drive, url, responses
):
    drive, requests = mock_drive(*responses)
    fs, path = fsspec.core.url_to_fs(url, google_auth=drive.auth)
    with pytest.raises(ValueError, match="folder ID and name"):
        fs.cp_file(f"{fs.root}/source", path)
    assert all(request[1] == "GET" for request in requests)


def test_copy_to_implicit_root(mock_drive):
    source = {"name": "source", "id": "source-id", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        response({"files": [source]}), response({"id": "copy"})
    )
    fs = fsspec.filesystem("gdrive", google_auth=drive.auth)
    fs.cp_file("root/source", "gdrive:///copy")
    _, copy = requests
    assert json.loads(copy[2]) == {
        "id": "new-1",
        "name": "copy",
        "parents": ["root"],
    }


@pytest.mark.parametrize("method", ["info", "open", "get_file"])
@pytest.mark.parametrize(
    "status,reason", [(404, "notFound"), (403, "forbidden")]
)
def test_file_id_errors(mock_drive, tmp_path, method, status, reason):
    drive, requests = mock_drive(error_response(status, reason))
    fs, path = fsspec.core.url_to_fs("gdrive://FiLe", google_auth=drive.auth)
    args = {"info": (), "open": ("rb",), "get_file": (tmp_path / "dest",)}
    expected = FileNotFoundError if status == 404 else ApiRequestError
    with pytest.raises(expected) as error:
        getattr(fs, method)(path, *args[method])
    if status == 404:
        assert error.value.errno == errno.ENOENT
        assert error.value.filename == path
        assert isinstance(error.value.__cause__, ApiRequestError)
    else:
        assert error.value.error["code"] == status
    assert len(requests) == 1
    assert not (tmp_path / "dest").exists()


def test_trashed_file_id_is_absent_from_metadata(mock_drive):
    trashed = {"mimeType": "text/plain", "trashed": True}
    drive, requests = mock_drive(
        response({"mimeType": "text/plain"}),
        response({"trashed": True}),
        response(trashed),
        response(trashed),
    )
    fs, path = fsspec.core.url_to_fs("gdrive://FiLe", google_auth=drive.auth)
    fs.rm_file(path)
    assert not fs.exists(path)
    with pytest.raises(FileNotFoundError) as error:
        fs.info(path)
    assert error.value.filename == path
    first, trash, *metadata = requests
    assert trash[1] == "PATCH"
    assert json.loads(trash[2]) == {"trashed": True}
    assert all(
        "trashed" in query(req)["fields"][0].split(",")
        for req in [first, *metadata]
    )


def test_filesystem_login_failure_can_be_caught_as_an_auth_error(tmp_path):
    with pytest.raises(AuthError) as error:
        GDriveFileSystem(
            "root",
            use_service_account=True,
            client_json_file_path=str(tmp_path / "missing.json"),
        )
    assert isinstance(error.value, GDriveAuthError)


def test_public_api_exports():
    from pydrive2 import auth, files, fs

    assert fs.GDriveAuthError is fs.spec.GDriveAuthError
    assert "GDriveAuthError" in fs.__all__
    assert "InvalidCredentialsError" in auth.__all__
    assert "GoogleDriveFile" in files.__all__
