import errno
import io
import json
import subprocess
import sys
from urllib.parse import urlsplit

import fsspec
import pytest

from pydrive2.auth import AuthError
from pydrive2.files import ApiRequestError
from pydrive2.fs import GDriveFileSystem
from pydrive2.fs.spec import FOLDER_MIME_TYPE, GDriveAuthError
from pydrive2.test.http_mock import error_response, query, response


def test_fsspec_discovers_backend_without_eager_import():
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
                "assert cls is GDriveFileSystem"
            ),
        ],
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


def test_fs_import_without_fsspec_gives_install_instructions():
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "class BlockFsspec:\n"
                "    def find_spec(self, fullname, path, target=None):\n"
                "        if fullname == 'fsspec':\n"
                "            raise ModuleNotFoundError(\n"
                "                \"No module named 'fsspec'\", name='fsspec'\n"
                "            )\n"
                "        return None\n"
                "sys.meta_path.insert(0, BlockFsspec())\n"
                "try:\n"
                "    import pydrive2.fs\n"
                "except ImportError as exc:\n"
                "    assert type(exc) is ImportError\n"
                "    assert \"pip install 'PyDrive2[fsspec]'\" in str(exc)\n"
                "    assert isinstance(exc.__cause__, ModuleNotFoundError)\n"
                "    assert exc.__cause__.name == 'fsspec'\n"
                "else:\n"
                "    raise AssertionError('Expected ImportError')\n"
            ),
        ],
        check=True,
    )


def test_fs_import_reraises_unrelated_missing_module():
    subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys\n"
                "class BlockRequests:\n"
                "    def find_spec(self, fullname, path, target=None):\n"
                "        if fullname == 'requests':\n"
                "            raise ModuleNotFoundError(\n"
                "                \"No module named 'requests'\", name='requests'\n"
                "            )\n"
                "        return None\n"
                "sys.meta_path.insert(0, BlockRequests())\n"
                "try:\n"
                "    import pydrive2.fs\n"
                "except ModuleNotFoundError as exc:\n"
                "    assert exc.name == 'requests'\n"
                "else:\n"
                "    raise AssertionError('Expected ModuleNotFoundError')\n"
            ),
        ],
        check=True,
    )
