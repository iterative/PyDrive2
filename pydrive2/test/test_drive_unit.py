import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from urllib.parse import urlsplit

import pytest
from googleapiclient.http import HttpMockSequence

from pydrive2.drive import GoogleDrive
from pydrive2.files import FOLDER_MIME_TYPE, ApiRequestError
from pydrive2.test.http_mock import error_response, query, response
from pydrive2.test.test_util import (
    RUN_FOLDER_PREFIX,
    SHARED_DRIVE_FOLDER_PREFIX,
    delete_run_folder,
    new_app_data_test_name,
    pydrive_retry,
    remove_old_app_data_items,
    remove_old_run_folders,
    remove_old_shared_drive_folders,
)


@pytest.mark.parametrize(
    "failure,reply",
    [
        (BrokenPipeError, response({})),
        (ConnectionAbortedError, error_response(404, "notFound")),
    ],
)
def test_run_folder_cleanup_reconnects_after_a_lost_delete(
    mock_drive, mocker, failure, reply
):
    attempts = []

    def disconnect(request):
        attempts.append(request)
        raise failure()

    drive, _ = mock_drive(on_request=disconnect)
    fresh, retried = mock_drive(reply)
    transport = fresh.auth.thread_local.http
    close = mocker.patch.object(transport, "close", create=True)
    mocker.patch.object(drive.auth, "Get_Http_Object", return_value=transport)
    delete_run_folder(drive.CreateFile({"id": "session-id"}))
    assert [(r[1], urlsplit(r[0]).path) for r in [*attempts, *retried]] == [
        ("DELETE", "/drive/v3/files/session-id")
    ] * 2
    close.assert_called_once_with()


def test_app_data_cleanup_only_deletes_old_marked_root_items(
    mock_drive, mocker
):
    clock = mocker.patch("pydrive2.test.test_util.datetime")
    clock.now.return_value = datetime(2026, 1, 2, 12, tzinfo=UTC)
    folder_name, file_name = new_app_data_test_name(), new_app_data_test_name()
    drive, requests = mock_drive(
        response(
            {
                "nextPageToken": "more",
                "files": [
                    {"id": "folder", "name": folder_name},
                    {
                        "id": "legacy",
                        "name": folder_name.removeprefix(
                            "pydrive2-ci-appdata-"
                        ),
                    },
                    {"id": "partial", "name": "backup-" + file_name},
                    {"id": "suffix", "name": file_name + ".bak"},
                    {"id": "other", "name": "pydrive2-ci-appdata-" + "a" * 32},
                ],
            }
        ),
        response({"files": [{"id": "loose-file", "name": file_name}]}),
        error_response(404, "notFound"),  # Another CI job removed the folder.
        response({}),
    )
    remove_old_app_data_items(drive)

    first, second, *deletes = requests
    for page in (first, second):
        assert page[1] == "GET"
        assert query(page)["spaces"] == ["appDataFolder"]
        assert query(page)["q"][0] == (
            "'appDataFolder' in parents and trashed = false"
            " and name contains 'pydrive2-ci-appdata-'"
            " and createdTime < '2026-01-01T12:00:00Z'"
        )
    assert query(second)["pageToken"] == ["more"]
    assert [(r[1], urlsplit(r[0]).path) for r in deletes] == [
        ("DELETE", "/drive/v3/files/folder"),
        ("DELETE", "/drive/v3/files/loose-file"),
    ]


def test_app_data_cleanup_reports_failed_deletions(mock_drive):
    drive, _ = mock_drive(
        response(
            {"files": [{"id": "stale", "name": new_app_data_test_name()}]}
        ),
        error_response(400, "badRequest"),
    )
    with pytest.raises(ApiRequestError) as error:
        remove_old_app_data_items(drive)
    assert error.value.error["code"] == 400


def test_run_folder_sweep_deletes_old_folders_and_root_files_only(
    mock_drive, mocker
):
    clock = mocker.patch("pydrive2.test.test_util.datetime")
    clock.now.return_value = datetime(2026, 1, 2, 12, tzinfo=UTC)
    run_id = "0123456789abcdef" * 2
    drive, requests = mock_drive(
        response(
            {
                "files": [
                    {
                        "id": "run-folder",
                        "name": RUN_FOLDER_PREFIX + run_id,
                        "mimeType": FOLDER_MIME_TYPE,
                    },
                    {
                        "id": "root-file",
                        "name": f"{RUN_FOLDER_PREFIX}{run_id}-root-file",
                        "mimeType": "application/octet-stream",
                    },
                    {
                        "id": "unrelated-folder",
                        "name": f"keep-{RUN_FOLDER_PREFIX}{run_id}",
                        "mimeType": FOLDER_MIME_TYPE,
                    },
                    {
                        "id": "unrelated-file",
                        "name": f"{RUN_FOLDER_PREFIX}notes.txt",
                        "mimeType": "text/plain",
                    },
                    {
                        "id": "prefixed-root-file",
                        "name": f"keep-{RUN_FOLDER_PREFIX}{run_id}-root-file",
                        "mimeType": "text/plain",
                    },
                ]
            }
        ),
        response({}),
        response({}),
    )
    remove_old_run_folders(drive)

    listing, *deletes = requests
    assert listing[1] == "GET"
    assert query(listing)["q"][0] == (
        "'root' in parents and trashed = false"
        f" and name contains '{RUN_FOLDER_PREFIX}'"
        " and createdTime < '2026-01-01T12:00:00Z'"
    )
    assert [(r[1], urlsplit(r[0]).path) for r in deletes] == [
        ("DELETE", "/drive/v3/files/run-folder"),
        ("DELETE", "/drive/v3/files/root-file"),
    ]


def test_shared_drive_sweep_trashes_only_old_marked_folders(
    mock_drive, mocker
):
    clock = mocker.patch("pydrive2.test.test_util.datetime")
    clock.now.return_value = datetime(2026, 1, 2, 12, tzinfo=UTC)
    hex_a = "0123456789abcdef" * 2
    hex_b = "fedcba9876543210" * 2
    drive, requests = mock_drive(
        response(
            {
                "files": [
                    {
                        "id": "stale-a",
                        "name": SHARED_DRIVE_FOLDER_PREFIX + hex_a,
                    },
                    {
                        "id": "stale-b",
                        "name": SHARED_DRIVE_FOLDER_PREFIX + hex_b,
                    },
                    {
                        "id": "other-prefix",
                        "name": "keep-" + SHARED_DRIVE_FOLDER_PREFIX + hex_a,
                    },
                    {
                        "id": "short-hex",
                        "name": SHARED_DRIVE_FOLDER_PREFIX + "abc",
                    },
                ]
            }
        ),
        error_response(404, "notFound"),  # Another CI job already trashed it.
        response({"id": "stale-b", "trashed": True}),
    )
    remove_old_shared_drive_folders(drive, "parent-id", "shared-drive-id")

    listing, *trashes = requests
    assert listing[1] == "GET"
    assert query(listing)["corpora"] == ["drive"]
    assert query(listing)["driveId"] == ["shared-drive-id"]
    assert query(listing)["q"][0] == (
        "'parent-id' in parents and trashed = false"
        f" and mimeType = '{FOLDER_MIME_TYPE}'"
        f" and name contains '{SHARED_DRIVE_FOLDER_PREFIX}'"
        " and createdTime < '2026-01-01T12:00:00Z'"
    )
    assert [(r[1], urlsplit(r[0]).path) for r in trashes] == [
        ("PATCH", "/drive/v3/files/stale-a"),
        ("PATCH", "/drive/v3/files/stale-b"),
    ]


@pytest.mark.parametrize(
    ("reason", "retried"),
    [
        ("rateLimitExceeded", True),
        ("userRateLimitExceeded", True),
        ("insufficientFilePermissions", False),
        ("forbidden", False),
    ],
)
def test_pydrive_retry_only_retries_rate_limit_403(
    mock_drive, monkeypatch, reason, retried
):
    monkeypatch.setattr("pydrive2.test.test_util.time.sleep", lambda _: None)
    responses = [error_response(403, reason)]
    if retried:
        responses.append(response({"id": "file"}))
    drive, requests = mock_drive(*responses)
    file = drive.CreateFile({"id": "file"})
    if retried:
        pydrive_retry(file.FetchMetadata)
        assert len(requests) == 2
    else:
        with pytest.raises(ApiRequestError):
            pydrive_retry(file.FetchMetadata)
        assert len(requests) == 1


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


def test_get_list_after_a_page_failed_lists_from_the_first_page_again(
    mock_drive,
):
    first_page = response({"nextPageToken": "more", "files": [{"id": "1"}]})
    second_page = response({"files": [{"id": "2"}]})
    drive, requests = mock_drive(
        first_page,
        error_response(500, "backendError"),
        first_page,
        second_page,
    )
    listing = drive.ListFile()
    with pytest.raises(ApiRequestError):
        listing.GetList()
    assert [item["id"] for item in listing.GetList()] == ["1", "2"]
    assert [query(request).get("pageToken") for request in requests] == [
        None,
        ["more"],
        None,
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


def test_get_about_from_two_threads_sharing_a_drive_uses_each_threads_transport(
    mock_drive,
):
    drive, _ = mock_drive()
    # Each transport answers with the ID of the thread that built it.
    drive.auth.Get_Http_Object = lambda: HttpMockSequence(
        [response({"thread": threading.get_ident()})] * 2
    )
    service = drive.auth.service
    both_signed_in = threading.Barrier(2)

    class ServiceThatWaitsForBothThreads:
        def about(self):
            both_signed_in.wait(timeout=5)
            return service.about()

    drive.auth.service = ServiceThatWaitsForBothThreads()

    def transport_belongs_to_the_caller(_):
        return drive.GetAbout()["thread"] == threading.get_ident()

    with ThreadPoolExecutor(max_workers=2) as pool:
        own = list(pool.map(transport_belongs_to_the_caller, range(2)))
    assert own == [True, True]


def test_first_calls_from_two_threads_on_a_drive_without_auth_share_one_login(
    mock_drive, monkeypatch
):
    about = {"user": {"displayName": "Drive User"}}
    created = []
    both_creating = threading.Barrier(2)

    def new_auth():
        auth = mock_drive(response(about))[0].auth
        auth.Get_Http_Object = lambda: HttpMockSequence([response(about)])
        created.append(auth)
        # Without a lock, both threads get here before either has a login.
        with suppress(threading.BrokenBarrierError):
            both_creating.wait(timeout=0.2)
        return auth

    monkeypatch.setattr("pydrive2.auth.GoogleAuth", new_auth)
    drive = GoogleDrive()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: drive.GetAbout(), range(2)))
    assert results == [about, about]
    assert len(created) == 1


def test_first_calls_from_two_threads_on_a_signed_out_auth_sign_in_once(
    mock_drive, monkeypatch
):
    about = {"user": {"displayName": "Drive User"}}
    drive, _ = mock_drive()
    auth = drive.auth
    credentials = auth.credentials
    auth.credentials = None
    auth.Get_Http_Object = lambda: HttpMockSequence([response(about)])
    sign_ins = []
    both_signing_in = threading.Barrier(2)

    def sign_in():
        sign_ins.append(threading.get_ident())
        # Without a lock, both threads get here before either is signed in.
        with suppress(threading.BrokenBarrierError):
            both_signing_in.wait(timeout=0.2)
        auth.credentials = credentials
        auth.Authorize()

    monkeypatch.setattr(auth, "LocalWebserverAuth", sign_in)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: drive.GetAbout(), range(2)))
    assert results == [about, about]
    assert len(sign_ins) == 1
