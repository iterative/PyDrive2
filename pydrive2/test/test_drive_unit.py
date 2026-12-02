import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import pytest
from googleapiclient.http import HttpMockSequence

from pydrive2.test.http_mock import query, response


def test_list_retains_next_page_token(mock_drive):
    drive, requests = mock_drive(
        response({"nextPageToken": "more", "files": []}),
        response({"files": [{"name": "second"}]}),
    )
    listing = drive.ListFile({"fields": "files(name)"})
    assert [item["name"] for item in listing.GetList()] == ["second"]
    first, second = requests
    assert (
        urlsplit(first[0]).path
        == urlsplit(second[0]).path
        == "/drive/v3/files"
    )
    assert query(first)["fields"] == ["nextPageToken,files(name)"]
    assert query(second)["pageToken"] == ["more"]


def test_list_wildcard_includes_page_token(mock_drive):
    drive, requests = mock_drive(response({"files": []}))
    assert drive.ListFile({"fields": " * "}).GetList() == []
    assert query(requests[0])["fields"] == ["*"]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [(None, "*"), ("user/displayName", "user/displayName")],
)
def test_about_fields(mock_drive, fields, expected):
    about = {"user": {"displayName": "Drive User"}}
    drive, requests = mock_drive(response(about))
    assert drive.GetAbout(fields=fields) == about
    (request,) = requests
    assert urlsplit(request[0]).path == "/drive/v3/about"
    assert query(request)["fields"] == [expected]


class ThreadTransport(HttpMockSequence):
    """A fake transport that records which thread built it and which used it."""

    def __init__(self, answer, used):
        super().__init__([answer, answer])
        self.owner = threading.get_ident()
        self.used = used

    def request(self, *args, **kwargs):
        self.used.append((self.owner, threading.get_ident()))
        return super().request(*args, **kwargs)


def test_get_about_from_two_threads_sharing_a_drive_uses_each_threads_transport(
    mock_drive,
):
    about = {"user": {"displayName": "Drive User"}}
    drive, _ = mock_drive()
    used = []
    drive.auth.Get_Http_Object = lambda: ThreadTransport(response(about), used)
    service = drive.auth.service
    both_signed_in = threading.Barrier(2)

    class ServiceThatWaitsForBothThreads:
        def about(self):
            both_signed_in.wait(timeout=5)
            return service.about()

    drive.auth.service = ServiceThatWaitsForBothThreads()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: drive.GetAbout(), range(2)))
    assert results == [about, about]
    assert len(used) == 2
    assert all(owner == user for owner, user in used)
