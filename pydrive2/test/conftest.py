import json
from itertools import count
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from google.oauth2.credentials import Credentials
from googleapiclient.http import HttpMockSequence

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.test.test_util import settings_file_path, setup_credentials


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
            kind = asked["type"][0]
            prefix = {"files": "new-", "shortcuts": "new-shortcut-"}[kind]
            ids = [
                f"{prefix}{next(self.new_ids[kind])}"
                for _ in range(int(asked["count"][0]))
            ]
            return httplib2.Response({"status": "200"}), json.dumps(
                {"ids": ids}
            )
        return super().request(
            uri, method, body=body, headers=headers, **kwargs
        )


@pytest.fixture(scope="module")
def service_auth(tmp_path_factory):
    setup_credentials()
    tmpdir = tmp_path_factory.mktemp("settings")
    auth = GoogleAuth(settings_file_path("default.yaml", wkdir=tmpdir))
    auth.ServiceAuth()
    return auth


@pytest.fixture
def mock_drive():
    def build(*responses, on_request=None, credentials=None):
        http = DriveHttpMock(responses, on_request)
        auth = GoogleAuth(settings_file=None)
        auth.credentials = credentials or Credentials(
            "test-token",
            granted_scopes=["https://www.googleapis.com/auth/drive"],
        )
        auth.Authorize()
        auth.thread_local.http = http
        return GoogleDrive(auth), http.request_sequence

    return build
