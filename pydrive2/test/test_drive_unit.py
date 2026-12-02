from urllib.parse import urlsplit

import pytest

from pydrive2.files import ApiRequestError
from pydrive2.test.http_mock import error_response, query, response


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


@pytest.mark.parametrize(
    ("param", "first"),
    [({}, None), ({"pageToken": "resume"}, ["resume"])],
    ids=["from-the-start", "from-a-given-page"],
)
def test_get_list_after_a_page_failed_lists_from_the_same_start_again(
    mock_drive, param, first
):
    first_page = response({"nextPageToken": "more", "files": [{"id": "1"}]})
    second_page = response({"files": [{"id": "2"}]})
    drive, requests = mock_drive(
        first_page,
        error_response(500, "backendError"),
        first_page,
        second_page,
    )
    listing = drive.ListFile(param)
    with pytest.raises(ApiRequestError):
        listing.GetList()
    assert [item["id"] for item in listing.GetList()] == ["1", "2"]
    assert [query(request).get("pageToken") for request in requests] == [
        first,
        ["more"],
        first,
        ["more"],
    ]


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
