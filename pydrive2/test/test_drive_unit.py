import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from itertools import count
from urllib.parse import urlsplit

import pytest
from googleapiclient.http import HttpMockSequence

from pydrive2.drive import GoogleDrive
from pydrive2.files import FOLDER_MIME_TYPE, ApiRequestError, GoogleDriveFile
from pydrive2.test.http_mock import error_response, query, response
from pydrive2.test.test_file import _parallel_downloader, _parallel_uploader
from pydrive2.test.test_util import (
    RUN_FOLDER_PREFIX,
    RUN_FOLDER_PROPERTIES,
    SHARED_DRIVE_FOLDER_PREFIX,
    create_file,
    delete_run_folder,
    new_app_data_test_name,
    new_run_folder_metadata,
    pydrive_retry,
    remove_old_app_data_items,
    remove_old_run_folders,
    remove_old_shared_drive_folders,
    run_in_parallel,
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
    run_folder_meta = new_run_folder_metadata()
    assert run_folder_meta["mimeType"] == FOLDER_MIME_TYPE
    assert run_folder_meta["properties"] == RUN_FOLDER_PROPERTIES
    run_id = run_folder_meta["name"].removeprefix(RUN_FOLDER_PREFIX)
    other_run_id = "fedcba9876543210" * 2
    drive, requests = mock_drive(
        response(
            {
                "files": [
                    {"id": "run-folder", **run_folder_meta},
                    {
                        "id": "root-file",
                        "name": f"{RUN_FOLDER_PREFIX}{run_id}-root-file",
                        "mimeType": "application/octet-stream",
                    },
                    {
                        "id": "prefixed-notes-folder",
                        "name": f"{RUN_FOLDER_PREFIX}notes",
                        "mimeType": FOLDER_MIME_TYPE,
                    },
                    {
                        "id": "marked-non-uuid-folder",
                        "name": f"{RUN_FOLDER_PREFIX}notes-marked",
                        "mimeType": FOLDER_MIME_TYPE,
                        "properties": dict(RUN_FOLDER_PROPERTIES),
                    },
                    {
                        "id": "unmarked-run-folder",
                        "name": RUN_FOLDER_PREFIX + other_run_id,
                        "mimeType": FOLDER_MIME_TYPE,
                    },
                    {
                        "id": "wrong-marker-folder",
                        "name": RUN_FOLDER_PREFIX + other_run_id,
                        "mimeType": FOLDER_MIME_TYPE,
                        "properties": {"pydrive2TestRun": "other"},
                    },
                    {
                        "id": "unrelated-folder",
                        "name": f"keep-{RUN_FOLDER_PREFIX}{run_id}",
                        "mimeType": FOLDER_MIME_TYPE,
                        "properties": dict(RUN_FOLDER_PROPERTIES),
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
    assert query(listing)["fields"] == [
        "nextPageToken,files(id,name,mimeType,properties)"
    ]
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


@contextmanager
def _stalled_call():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def block(*args, **kwargs):
        started.set()
        try:
            release.wait()
        finally:
            finished.set()

    try:
        yield block, started
    finally:
        release.set()
        if started.is_set():
            assert finished.wait(timeout=2)


def test_run_in_parallel_times_out_promptly_with_a_blocked_worker():
    queued_ran = []
    with _stalled_call() as (blocked, started):
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            run_in_parallel(
                [blocked, lambda: queued_ran.append(True)],
                max_workers=1,
                timeout=0.1,
            )
        assert time.monotonic() - start < 1.0
        assert started.wait(timeout=2)
    assert queued_ran == []
    assert run_in_parallel(
        [lambda: 1, lambda: 2], max_workers=2, timeout=2
    ) == [1, 2]


def test_run_in_parallel_propagates_task_error_and_validates_args():
    assert run_in_parallel([], max_workers=1, timeout=1) == []
    with pytest.raises(ValueError, match="max_workers"):
        run_in_parallel([], max_workers=0, timeout=1)
    with pytest.raises(ValueError, match="timeout"):
        run_in_parallel([], max_workers=1, timeout=0)

    queued_ran = []
    with _stalled_call() as (blocked, started):

        def fail():
            assert started.wait(timeout=2)
            raise RuntimeError("boom")

        start = time.monotonic()
        with pytest.raises(RuntimeError, match="boom"):
            run_in_parallel(
                [blocked, fail, lambda: queued_ran.append(True)],
                max_workers=2,
                timeout=10,
            )
        assert time.monotonic() - start < 1.0
    assert queued_ran == []


def test_run_in_parallel_timeout_does_not_hang_process_exit():
    code = (
        "import threading\n"
        "from pydrive2.test.test_util import run_in_parallel\n"
        "started = threading.Event()\n"
        "never = threading.Event()\n"
        "def block():\n"
        "    started.set()\n"
        "    never.wait()\n"
        "try:\n"
        "    run_in_parallel([block], max_workers=1, timeout=0.1)\n"
        "except TimeoutError:\n"
        "    assert started.wait(timeout=2)\n"
        "else:\n"
        "    raise AssertionError('Expected TimeoutError')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_parallel_uploader_and_downloader_time_out_with_blocked_worker(
    mock_drive, monkeypatch, tmp_path
):
    numbers = count()

    def make_temp_file(prefix="", content=""):
        filename = str(tmp_path / f"{prefix}{next(numbers)}")
        if content:
            create_file(filename, content)
        return filename

    upload_drive, _ = mock_drive(response({"files": []}))
    created_files = []

    def new_file():
        item = upload_drive.CreateFile()
        created_files.append(item)
        return item

    try:
        with _stalled_call() as (stalled_upload, started):
            monkeypatch.setattr(GoogleDriveFile, "Upload", stalled_upload)
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                _parallel_uploader(
                    upload_drive.auth,
                    make_temp_file,
                    new_file,
                    num_of_uploads=2,
                    num_of_workers=1,
                    timeout=0.1,
                )
            assert time.monotonic() - start < 1.0
            assert started.wait(timeout=2)
    finally:
        for item in created_files:
            item.content = None

    download_drive, _ = mock_drive()
    with _stalled_call() as (stalled_download, started):
        monkeypatch.setattr(
            GoogleDriveFile, "GetContentFile", stalled_download
        )
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            _parallel_downloader(
                download_drive.auth,
                make_temp_file,
                ["file-1", "file-2"],
                num_of_workers=1,
                timeout=0.1,
            )
        assert time.monotonic() - start < 1.0
        assert started.wait(timeout=2)
