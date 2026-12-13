import io
import json
import uuid
from itertools import count
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from googleapiclient.http import HttpMockSequence
from requests.structures import CaseInsensitiveDict

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import FOLDER_MIME_TYPE
from pydrive2.test.test_util import (
    RUN_FOLDER_PREFIX,
    auth_test_settings,
    delete_run_folder,
    pydrive_retry,
    remove_old_run_folders,
)


class DriveHttpMock(HttpMockSequence):
    def __init__(self, responses, on_request):
        super().__init__(list(responses))
        self.on_request = on_request
        self.new_ids = {"files": count(1), "shortcuts": count(1)}

    def request(self, uri, method="GET", body=None, headers=None, **kwargs):
        if self.on_request is not None:
            self.on_request((uri, method, body, headers))
        url = urlsplit(uri)
        if url.path.endswith("/files/generateIds"):
            # IDs for new files are handed out here, so that a test lists
            # only the requests it is about. on_request still sees these.
            asked = parse_qs(url.query)
            spaces = asked.get("space")
            if spaces not in (["drive"], ["appDataFolder"]):
                raise AssertionError(
                    f"Unexpected generateIds space: {spaces!r}"
                )
            (space,) = spaces
            (kind,) = asked["type"]
            if kind == "shortcuts" and space != "drive":
                raise AssertionError(
                    "generateIds shortcuts are only supported in 'drive', "
                    f"got {space!r}"
                )
            prefix = {"files": "new-", "shortcuts": "new-shortcut-"}[kind]
            ids = [
                f"{prefix}{next(self.new_ids[kind])}"
                for _ in range(int(asked["count"][0]))
            ]
            return httplib2.Response({"status": "200"}), json.dumps(
                {"ids": ids, "space": space}
            )
        return super().request(
            uri, method, body=body, headers=headers, **kwargs
        )


class DriveAdapter(requests.adapters.BaseAdapter):
    """Answer a requests session from the same canned answers as httplib2."""

    def __init__(self, http):
        super().__init__()
        self.http = http
        self.bodies = []
        self.verified = []

    def send(self, request, **kwargs):
        self.verified.append(kwargs.get("verify"))
        answer, content = self.http.request(
            request.url,
            request.method,
            body=request.body,
            headers=dict(request.headers),
        )
        response = requests.Response()
        response.status_code = answer.status
        response.reason = answer.reason
        response.headers = CaseInsensitiveDict(answer)
        if isinstance(content, str):
            content = content.encode()
        response.raw = io.BytesIO(content)
        self.bodies.append(response.raw)
        response.url = request.url
        response.request = request
        return response

    def close(self):
        pass


def _service_auth(tmp_path_factory):
    tmpdir = tmp_path_factory.mktemp("settings")
    auth = GoogleAuth(settings=auth_test_settings("default.yaml", tmpdir))
    auth.ServiceAuth()
    return auth


@pytest.fixture(scope="module")
def service_auth(tmp_path_factory):
    return _service_auth(tmp_path_factory)


@pytest.fixture(scope="session")
def run_folder(tmp_path_factory):
    """A folder in root that holds everything this session's tests create."""
    drive = GoogleDrive(_service_auth(tmp_path_factory))
    remove_old_run_folders(drive)
    folder = drive.CreateFile(
        {
            "name": RUN_FOLDER_PREFIX + uuid.uuid4().hex,
            "mimeType": FOLDER_MIME_TYPE,
        }
    )
    pydrive_retry(folder.Upload)
    yield folder
    # Drive deletes what the folder holds in the background.
    delete_run_folder(folder)


@pytest.fixture(scope="module")
def new_file(service_auth, run_folder):
    """Make a file object that uploads into the run folder."""
    drive = GoogleDrive(service_auth)

    def make(metadata=None):
        return drive.CreateFile(
            {"parents": [run_folder["id"]], **(metadata or {})}
        )

    return make


def _unexpected_transport(*args, **kwargs):
    raise AssertionError("Unexpected real network transport in offline test")


class _UnexpectedAdapter(requests.adapters.BaseAdapter):
    def send(self, *args, **kwargs):
        _unexpected_transport()

    def close(self):
        pass


@pytest.fixture
def mock_drive():
    def build(*responses, on_request=None, credentials=None):
        http = DriveHttpMock(responses, on_request)
        auth = GoogleAuth(settings_file=None)
        auth.credentials = credentials or Credentials(
            "test-token",
            granted_scopes=["https://www.googleapis.com/auth/drive"],
        )
        auth.http = http
        auth._build_http = _unexpected_transport
        auth.Get_Http_Object = _unexpected_transport
        auth.Authorize()
        auth.thread_local.http = http
        session = requests.Session()
        session.close()
        session.adapters.clear()
        session.mount("https://", DriveAdapter(http))
        session.mount("", _UnexpectedAdapter())
        auth.thread_local.session = session

        def download_session():
            current = getattr(auth.thread_local, "session", None)
            if current is None or (
                isinstance(current, AuthorizedSession)
                and current.credentials is not auth.credentials
            ):
                _unexpected_transport()
            return current

        auth._download_session = download_session
        return GoogleDrive(auth), http.request_sequence

    return build
