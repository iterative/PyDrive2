import errno
import gc
import hashlib
import io
import ipaddress
import json
import logging
import multiprocessing
import os
import posixpath
import re
import shutil
import ssl
import stat
import sys
import tempfile
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from pathlib import PurePosixPath
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlsplit

import certifi
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fsspec.callbacks import Callback
from fsspec.implementations.dirfs import DirFileSystem
from fsspec.spec import AbstractFileSystem
from google.auth.exceptions import TransportError
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from httplib2 import Response, ServerNotFoundError
from requests import Response as RequestsResponse
from requests import get as request_get
from requests.exceptions import ChunkedEncodingError, ReadTimeout
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import SSLError as RequestsSSLError

from pydrive2.auth import GoogleAuth, RefreshError
from pydrive2.files import (
    SHORTCUT_MIME_TYPE,
    ApiRequestError,
    FileNotDownloadableError,
)
from pydrive2.fs import GDriveFileSystem
from pydrive2.fs.spec import _NAME_FIELDS, FOLDER_MIME_TYPE
from pydrive2.fs.utils import IterStream
from pydrive2.test.http_mock import error_response, query, response


def filesystem(drive, root="root", **kwargs):
    return GDriveFileSystem(
        root, google_auth=drive.auth, skip_instance_cache=True, **kwargs
    )


def folder(name, item_id):
    return {"name": name, "id": item_id, "mimeType": FOLDER_MIME_TYPE}


def listing(*items):
    return response({"files": items})


@pytest.mark.parametrize("root", ["root", "appDataFolder"])
def test_find_accepts_canonical_parent_of_root_alias(mock_drive, root):
    item = {
        "id": "child",
        "name": "note",
        "mimeType": "text/plain",
        "parents": ["canonical-root-id"],
        "size": "5",
    }
    drive, requests = mock_drive(response({"files": [item]}))
    assert filesystem(drive, root).find(root) == [f"{root}/note"]
    (listing,) = requests
    assert f"'{root}' in parents" in query(listing)["q"][0]
    if root == "appDataFolder":
        assert query(listing)["spaces"] == ["appDataFolder"]


@pytest.mark.parametrize("withdirs", [True, False])
def test_find_mount_with_only_subdirectories_skips_stat(mock_drive, withdirs):
    folder = {
        "name": "sub",
        "id": "sub-id",
        "mimeType": FOLDER_MIME_TYPE,
        "parents": ["FolderID"],
    }
    listing = response({"files": [folder]})
    drive, requests = mock_drive(
        response({"driveId": "shared", "mimeType": FOLDER_MIME_TYPE}),
        listing,
        listing,
    )
    fs = filesystem(drive, "FolderID")
    fs.makedirs("FolderID", exist_ok=True)
    for _ in range(2):
        found = fs.find("FolderID", maxdepth=1, withdirs=withdirs, detail=True)
        assert set(found) == (
            {"FolderID", "FolderID/sub"} if withdirs else set()
        )
        assert all(name == item["name"] for name, item in found.items())
    scope, *lists = requests
    assert len(lists) == 2
    assert set(query(scope)["fields"][0].split(",")) == {
        "driveId",
        "mimeType",
        "spaces",
        "trashed",
    }
    assert all("'FolderID' in parents" in query(r)["q"][0] for r in lists)


@pytest.mark.parametrize("withdirs", [False, True])
def test_find_empty_named_mount_uses_its_listing_type(mock_drive, withdirs):
    drive, requests = mock_drive(
        listing(folder("empty", "E")), listing(), listing()
    )
    path = "root/empty"
    fs = filesystem(drive, path)
    for _ in range(2):
        assert fs.find(path, withdirs=withdirs) == ([path] if withdirs else [])
    lookup, first, second = requests
    assert "name='empty'" in query(lookup)["q"][0]
    assert all(
        "'E' in parents" in query(req)["q"][0] for req in (first, second)
    )


@pytest.mark.parametrize("survivors", [[], [folder("empty", "B")]])
def test_find_after_external_removal_of_a_cached_named_folder(
    mock_drive, survivors
):
    path = "root/empty"
    drive, requests = mock_drive(
        listing(folder("empty", "A"), folder("empty", "B")),
        listing(),
        listing(*survivors),
        *([listing()] if survivors else []),
    )
    fs = filesystem(drive)
    assert fs.find(path, withdirs=True) == [path]
    fs.invalidate_cache(path)
    assert fs.find(path, withdirs=True) == ([path] if survivors else [])
    assert "name='empty'" in query(requests[2])["q"][0]
    if survivors:
        assert query(requests[3])["q"] == [
            "('B' in parents) and trashed=false"
        ]


def test_find_and_ls_stop_at_a_trashed_folder_id_before_listing_children(
    mock_drive,
):
    trashed = response({"mimeType": FOLDER_MIME_TYPE, "trashed": True})
    drive, requests = mock_drive(trashed, trashed)
    fs = filesystem(drive, "FolderID")
    assert fs.find("FolderID/a.txt", detail=True) == {}
    with pytest.raises(FileNotFoundError):
        fs.ls("FolderID/a.txt")
    assert len(requests) == 2
    for request in requests:
        assert urlsplit(request[0]).path.endswith("/files/FolderID")
        assert "trashed" in query(request)["fields"][0].split(",")


@pytest.mark.parametrize("operation", ["find", "ls"])
@pytest.mark.parametrize("mount", ["Blob", "root", "root/note"])
def test_file_listing_refreshes_stat(mock_drive, mount, operation):
    first = {
        "id": "Blob",
        "name": "note",
        "mimeType": "text/plain",
        "size": "7",
        "md5Checksum": "original",
    }
    updated = dict(first, size="9", md5Checksum="updated")
    bare = mount == "Blob"
    path = mount if bare else "root/note"
    drive, requests = mock_drive(
        *(
            response(item) if bare else listing(item)
            for item in (first, updated)
        )
    )
    fs = filesystem(drive, mount)
    for item in (first, updated):
        before = len(requests)
        entry = {
            "name": path,
            "type": "file",
            "size": int(item["size"]),
            "checksum": item["md5Checksum"],
        }
        if operation == "find":
            assert fs.find(path, withdirs=True, detail=True) == {path: entry}
        else:
            assert fs.ls(path, detail=True) == [entry]
        (get,) = requests[before:]
        assert get[1] == "GET"
        if bare:
            assert urlsplit(get[0]).path.endswith("/files/Blob")
            assert {"trashed", "size", "md5Checksum"} <= set(
                query(get)["fields"][0].split(",")
            )
        else:
            assert "name='note'" in query(get)["q"][0]


def test_find_empty_folder_checks_trash_when_including_start(mock_drive):
    empty = response({"files": []})
    drive, requests = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE}),
        empty,
        empty,
        response({"mimeType": FOLDER_MIME_TYPE, "trashed": True}),
    )
    fs = filesystem(drive, "FolderID")
    assert fs.find("FolderID", withdirs=True) == ["FolderID"]
    assert len(requests) == 2
    assert fs.find("FolderID", withdirs=True) == []


@pytest.mark.parametrize("warm", [False, True])
def test_find_at_depth_one_only_lists_the_requested_directory(
    mock_drive, warm
):
    sub = dict(folder("sub", "S"), parents=["D"])
    file = {
        "name": "file",
        "id": "F",
        "mimeType": "text/plain",
        "parents": ["D"],
    }
    warmup = [listing(sub), listing(folder("dir2", "other"))] if warm else []
    drive, requests = mock_drive(
        listing(folder("dir", "D")), *warmup, listing(sub, file)
    )
    fs = filesystem(drive)
    if warm:
        assert fs.exists("root/dir/sub")
        assert fs.exists("root/dir2")
    found = fs.find("root/dir", 1, True, True)
    assert set(found) == {"root/dir", "root/dir/sub", "root/dir/file"}
    assert re.findall(
        r"'([^']+)' in parents", query(requests[-1])["q"][0]
    ) == ["D"]


@pytest.mark.parametrize("operation", ["glob", "expand_path"])
def test_fsspec_traversal_lists_one_level(mock_drive, operation):
    sub = dict(folder("sub", "S"), parents=["D"])
    file = {
        "name": "file",
        "id": "F",
        "mimeType": "text/plain",
        "parents": ["D"],
    }
    drive, requests = mock_drive(
        listing(folder("dir", "D")), listing(sub, file), listing(sub, file)
    )
    fs = filesystem(drive)
    path = "root/dir"
    children = {path + "/sub", path + "/file"}
    for cold in (True, False):
        before = len(requests)
        if operation == "glob":
            assert set(fs.glob(path + "/*")) == children
        else:
            assert set(
                fs.expand_path(path, recursive=True, maxdepth=1)
            ) == children | {path}
        calls = requests[before:]
        if cold:
            lookup, children_request = calls
            assert "name='dir'" in query(lookup)["q"][0]
        else:
            (children_request,) = calls
        assert re.findall(
            r"'([^']+)' in parents", query(children_request)["q"][0]
        ) == ["D"]


@pytest.mark.parametrize("detail", [False, True])
def test_find_wide_directory(mock_drive, detail):
    ids = [f"folder-{index}" for index in range(251)]
    folders = [dict(folder(i, i), parents=["root"]) for i in ids]
    files = [
        {
            "id": f"data-{parent}",
            "name": "data",
            "mimeType": "application/octet-stream",
            "parents": [parent],
            "size": "7",
            "md5Checksum": "checksum",
        }
        for parent in ids
    ]
    # Cold, the root must be listed before its 251 children are known.
    # Warm, the root and the first 49 parents fit in the same query.
    cold_pages = [listing(*folders)] + [
        listing(*files[i : i + 50]) for i in range(0, len(files), 50)
    ]
    warm_pages = [listing(*folders, *files[:49])] + [
        listing(*files[i : i + 50]) for i in range(49, len(files), 50)
    ]
    drive, requests = mock_drive(*cold_pages, *warm_pages)
    fs = filesystem(drive)
    expected = sorted(f"root/{parent}/data" for parent in ids)
    for expected_calls in (7, 6):
        before = len(requests)
        found = fs.find("root", detail=detail)
        assert list(found) == expected
        if detail:
            assert all(
                item
                == {
                    "name": path,
                    "type": "file",
                    "size": 7,
                    "checksum": "checksum",
                }
                for path, item in found.items()
            )
        calls = requests[before:]
        assert len(calls) == expected_calls
        for req in calls:
            fields = query(req)["fields"][0]
            assert ("size" in fields) == detail
            assert ("md5Checksum" in fields) == detail
        batches = [
            re.findall(r"'([^']+)' in parents", query(req)["q"][0])
            for req in calls
        ]
        assert all(0 < len(batch) <= 50 for batch in batches)
        assert [parent for batch in batches for parent in batch] == [
            "root",
            *ids,
        ]


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("folder_id", ["A", "Z"])
def test_detailed_find_and_info_agree_under_duplicate_folders(
    mock_drive, warm, folder_id
):
    parents = listing(folder("dup", "P1"), folder("dup", "P2"))
    subdirs = listing(
        dict(folder("a", "A2"), parents=["P2"]),
        dict(folder("a", "A1"), parents=["P1"]),
    )
    directory = dict(folder("x", folder_id), parents=["A1"])
    file = {
        "name": "x",
        "id": "M",
        "parents": ["A2"],
        "mimeType": "text/plain",
        "size": "7",
        "md5Checksum": "original",
    }
    items = listing(directory, file)
    child = dict(file, name="inside", id="N", parents=[folder_id])
    pages = [parents, subdirs, items, listing(child)]
    if warm:
        pages.append(listing(directory, file, child))
    drive, requests = mock_drive(*pages, items)
    fs = filesystem(drive)
    if warm:
        fs.find("root")
    start = "root/dup/a"
    before = len(requests)
    found = fs.find(start, withdirs=True, detail=True)
    assert len(requests) - before == (1 if warm else 4)
    assert found[start + "/x/inside"]["type"] == "file"
    path = start + "/x"
    before = len(requests)
    stat = fs.info(path)
    assert found[path] == dict(stat, name=path)
    (lookup,) = requests[before:]
    assert "name='x'" in query(lookup)["q"][0]


def test_detailed_find_selects_the_lowest_file_id_across_pages(mock_drive):
    first = {"name": "x", "id": "A", "mimeType": "text/plain", "size": "5"}
    middle = dict(first, id="M", size="7")
    last = dict(first, id="Z", size="9")
    drive, requests = mock_drive(
        response({"files": [first], "nextPageToken": "next"}),
        listing(middle, last, folder("x", "0")),
        listing(first, middle, last, folder("x", "0")),
    )
    fs = filesystem(drive)
    assert fs.find("root", maxdepth=1, detail=True)["root/x"]["size"] == 5
    assert fs.find("root", maxdepth=1) == ["root/x"]
    assert len(requests) == 3


@pytest.mark.parametrize("folder_id", ["0", "Z"])
def test_detailed_find_and_info_agree_at_the_start(mock_drive, folder_id):
    file = {"name": "x", "id": "A", "mimeType": "text/plain", "size": "7"}
    directory = folder("x", folder_id)
    both = listing(file, directory)
    drive, requests = mock_drive(
        both,
        both,
        listing(dict(file, name="inside", id="N")),
        both,
    )
    fs = filesystem(drive)
    fs.ls("root")
    found = fs.find("root/x", withdirs=True, detail=True)
    assert found["root/x/inside"]["type"] == "file"
    before = len(requests)
    assert found["root/x"] == dict(fs.info("root/x"), name="root/x")
    (lookup,) = requests[before:]
    assert "name='x'" in query(lookup)["q"][0]


@pytest.mark.parametrize("withdirs", [False, True])
@pytest.mark.parametrize("mixed_dir_id", ["M0", "M2"])
def test_find_deduplicates_names_to_match_detailed_keys(
    mock_drive, withdirs, mixed_dir_id
):
    file_a = {
        "name": "dup.txt",
        "id": "A",
        "mimeType": "text/plain",
        "parents": ["root"],
        "size": "5",
    }
    file_b = dict(file_a, id="B", size="7")
    dir_1 = dict(folder("dir", "D1"), parents=["root"])
    dir_2 = dict(folder("dir", "D2"), parents=["root"])
    nested_1 = dict(file_a, name="same.txt", id="N1", parents=["D1"])
    nested_2 = dict(file_a, name="same.txt", id="N2", parents=["D2"])
    sub_1 = dict(folder("sub", "S1"), parents=["D1"])
    sub_2 = dict(folder("sub", "S2"), parents=["D2"])
    mixed_file = dict(file_a, name="mixed", id="M1", parents=["root"])
    mixed_dir = dict(folder("mixed", mixed_dir_id), parents=["root"])
    inside = dict(file_a, name="inside.txt", id="I1", parents=[mixed_dir_id])
    slash_file = dict(file_a, name="dir/same.txt", id="SL", parents=["root"])

    root_items = [
        file_a,
        file_b,
        dir_1,
        dir_2,
        mixed_file,
        mixed_dir,
        slash_file,
    ]
    level_1 = [nested_1, nested_2, sub_1, sub_2, inside]
    cold_pages = [listing(*root_items), listing(*level_1), listing()]
    warm_pages = [listing(*root_items, *level_1)]

    drive, _ = mock_drive(*cold_pages, *warm_pages)
    fs = filesystem(drive)
    paths = fs.find("root", withdirs=withdirs, detail=False)
    detailed = fs.find("root", withdirs=withdirs, detail=True)
    expected = (
        [
            "root",
            "root/dir",
            "root/dir/same.txt",
            "root/dir/sub",
            "root/dup.txt",
            "root/mixed",
            "root/mixed/inside.txt",
        ]
        if withdirs
        else [
            "root/dir/same.txt",
            "root/dup.txt",
            "root/mixed",
            "root/mixed/inside.txt",
        ]
    )
    assert paths == expected
    assert paths == list(detailed)


@pytest.mark.parametrize("trash_only", [True, False], ids=["trash", "delete"])
def test_bounded_rm_removes_all_same_name_siblings_despite_find_deduplication(
    mock_drive, trash_only
):
    first = {
        "name": "dup.txt",
        "id": "A",
        "mimeType": "text/plain",
        "parents": ["D"],
        "size": "5",
    }
    second = dict(first, id="B", size="7")
    mutation = (
        response({"id": "ok", "trashed": True}) if trash_only else response({})
    )
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(first, second),
        listing(first, second),  # _rm_bounded resolves both IDs for dup.txt
        mutation,  # remove B
        mutation,  # remove A
        listing(),  # verify D is now empty
        mutation,  # remove D
    )
    fs = filesystem(drive, trash_only=trash_only)
    fs.rm("root/dir", recursive=True, maxdepth=1)
    expected_method = "PATCH" if trash_only else "DELETE"
    removed = [
        (method, urlsplit(uri).path)
        for uri, method, *_ in requests
        if method != "GET"
    ]
    assert removed == [
        (expected_method, "/drive/v3/files/B"),
        (expected_method, "/drive/v3/files/A"),
        (expected_method, "/drive/v3/files/D"),
    ]


@pytest.fixture
def live_heap_bytes():
    def measure():
        gc.collect()
        return tracemalloc.get_traced_memory()[0]

    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        yield measure
    finally:
        if not tracing:
            tracemalloc.stop()


@pytest.mark.parametrize("total", [False, True])
@pytest.mark.parametrize("withdirs", [False, True])
@pytest.mark.parametrize("detail", [False, True])
def test_du_counts_files_and_distinguishes_same_name_directories(
    mock_drive, total, withdirs, detail
):
    file = {"id": "A", "name": "x", "mimeType": "text/plain", "size": "7"}
    link = {"id": "S", "name": "link", "mimeType": SHORTCUT_MIME_TYPE}
    drive, requests = mock_drive(
        listing(file, folder("x", "Z")),
        listing(
            folder("y", "B"), dict(file, id="C", name="y", size="11"), link
        ),
        listing(),
    )
    fs = filesystem(drive)
    result = fs.du("root/x", total=total, withdirs=withdirs, detail=detail)
    sizes = {"root/x": 7, "root/x/y": 11, "root/x/link": 0}
    if withdirs:
        sizes.update({"root/x/": 0, "root/x/y/": 0})
    assert result == (sum(sizes.values()) if total else sizes)
    assert len(requests) == 3
    assert all("q" in query(request) for request in requests)


@pytest.mark.parametrize("operation", ["ls", "find"])
def test_listing_a_hash_prefix_releases_file_names_and_ids(
    mock_drive, operation, live_heap_bytes
):
    # Either field alone takes about 1 MiB if retained for every file.
    page = listing(
        *(
            {
                "id": f"{i:01024x}",
                "name": f"{i:01024d}",
                "mimeType": "text/plain",
            }
            for i in range(1000)
        )
    )
    drive, requests = mock_drive(listing(folder("ab", "A")), listing(), page)
    fs = filesystem(drive)
    fs.ls("root")
    scan = getattr(fs, operation)
    assert scan("root/ab") == []

    before = live_heap_bytes()
    assert len(scan("root/ab")) == 1000
    assert live_heap_bytes() - before < 256 * 1024
    assert fs.exists("root/ab")
    assert len(requests) == 3


def test_ls_releases_file_ids_between_pages(mock_drive, live_heap_bytes):
    pages = []
    for page in range(3):
        items = [
            {"id": f"{i:08192x}", "name": str(i), "mimeType": "text/plain"}
            for i in range(page * 128, (page + 1) * 128)
        ]
        data = {"files": items}
        if page < 2:
            data["nextPageToken"] = str(page + 1)
        pages.append(response(data))

    samples = []

    def measure(request):
        if "pageToken" in query(request):
            samples.append(live_heap_bytes())

    drive, _ = mock_drive(*pages, on_request=measure)
    assert len(filesystem(drive).ls("root")) == 384
    first, second = samples
    # Retaining another page of IDs would add 1 MiB.
    assert second - first < 512 * 1024


@pytest.mark.parametrize("operation", ["remove", "rename"])
def test_folder_mutations_release_old_names_under_duplicate_parents(
    mock_drive, live_heap_bytes, operation
):
    # Long names make a retained entry distinguishable from test overhead.
    names = [f"folder-{i}-" + "x" * 1024 for i in range(65)]
    replies = [listing(folder("dup", "A"), folder("dup", "B"))]
    for i, (old, new) in enumerate(pairwise(names)):
        if operation == "rename":
            replies.append(listing())  # The destination does not exist.
        item_id = "D" if operation == "rename" else f"D{i}"
        replies.append(listing(dict(folder(old, item_id), parents=["A"])))
        if operation == "remove":
            replies.append(listing())  # The folder is empty.
        replies.append(
            response(folder(new, item_id) if operation == "rename" else {})
        )
    drive, requests = mock_drive(*replies)
    fs = filesystem(drive, trash_only=False)
    fs.ls("root")
    for old, new in pairwise(names):
        if operation == "rename":
            fs.mv(f"root/dup/{old}", f"root/dup/{new}")
        else:
            fs.rm_file(f"root/dup/{old}")
    assert len(requests) == len(replies)

    before = live_heap_bytes()
    fs.invalidate_cache()
    assert before - live_heap_bytes() < 32 * 1024


@pytest.mark.parametrize("operation", ["find", "expand_path"])
@pytest.mark.parametrize("maxdepth", [1, 2, 3])
def test_bounded_traversal_from_root(mock_drive, operation, maxdepth):
    folders = [
        dict(folder("a", "A"), parents=["root"]),
        dict(folder("b", "B"), parents=["A"]),
        dict(folder("c", "C"), parents=["B"]),
    ]
    drive, requests = mock_drive(
        *(listing(item) for item in folders[:maxdepth])
    )
    fs = filesystem(drive)
    expected = ["root", "root/a", "root/a/b", "root/a/b/c"][: maxdepth + 1]
    if operation == "find":
        assert fs.find("root", withdirs=True, maxdepth=maxdepth) == expected
    else:
        assert (
            fs.expand_path("root", recursive=True, maxdepth=maxdepth)
            == expected
        )
    assert len(requests) == maxdepth


@pytest.mark.parametrize("maxdepth", [2, 3])
def test_warm_find_only_lists_parents_within_depth(mock_drive, maxdepth):
    folders = [
        dict(folder(name, name.upper()), parents=[parent])
        for name, parent in [
            ("dir", "root"),
            ("a", "DIR"),
            ("b", "A"),
            ("c", "B"),
            ("d", "C"),
        ]
    ]
    drive, requests = mock_drive(
        *(listing(item) for item in folders),
        listing(*folders[1 : maxdepth + 1]),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir/a/b/c/d")
    before = len(requests)
    assert (
        fs.find("root/dir", maxdepth=maxdepth, withdirs=True)
        == [
            "root/dir",
            "root/dir/a",
            "root/dir/a/b",
            "root/dir/a/b/c",
        ][: maxdepth + 1]
    )
    (lookup,) = requests[before:]
    assert (
        re.findall(r"'([^']+)' in parents", query(lookup)["q"][0])
        == ["DIR", "A", "B"][:maxdepth]
    )


@pytest.mark.parametrize("pattern", ["root/*", "root/**"])
def test_expanding_a_bounded_glob_does_not_list_children(mock_drive, pattern):
    drive, requests = mock_drive(
        listing(dict(folder("a", "A"), parents=["root"]))
    )
    found = filesystem(drive).expand_path(pattern, recursive=True, maxdepth=1)
    assert "root/a" in found
    (lookup,) = requests
    assert "'root' in parents" in query(lookup)["q"][0]


@pytest.mark.parametrize(
    ("maxdepth", "error", "message"),
    [
        (True, TypeError, "detail=True"),
        (False, TypeError, "detail=False"),
        (0, ValueError, "maxdepth"),
        (-1, ValueError, "maxdepth"),
    ],
)
def test_find_with_a_depth_that_is_not_a_positive_number_raises_before_listing(
    mock_drive, maxdepth, error, message
):
    drive, requests = mock_drive()
    with pytest.raises(error, match=message):
        filesystem(drive).find("root", maxdepth)
    assert requests == []


def test_recursive_get_with_a_boolean_depth_raises_before_listing(
    mock_drive, tmp_path
):
    drive, requests = mock_drive()
    with pytest.raises(TypeError, match="detail=True"):
        filesystem(drive).get(
            "root", str(tmp_path / "out"), recursive=True, maxdepth=True
        )
    assert requests == []


@pytest.mark.parametrize("bare", [True, False])
def test_find_missing_path_uses_one_lookup(mock_drive, bare):
    drive, requests = mock_drive(
        error_response(404, "notFound") if bare else listing()
    )
    mount, path = ("missing", "missing") if bare else ("root", "root/missing")
    assert filesystem(drive, mount).find(path, withdirs=True) == []
    (lookup,) = requests
    assert lookup[1] == "GET"
    assert ("q" in query(lookup)) == (not bare)


def batch_child(parent):
    return {
        "id": f"file-{parent}",
        "name": parent,
        "mimeType": "text/plain",
        "parents": [parent],
    }


@pytest.mark.parametrize("count", [1, 50, 51, 100, 251])
def test_ls_queries_each_duplicate_folder_once_in_batches(mock_drive, count):
    ids = [f"dir-{i}" for i in range(count)]
    batches = [ids[i : i + 50] for i in range(0, count, 50)]
    drive, requests = mock_drive(
        listing(*(folder("dup", i) for i in ids)),
        *(listing(*map(batch_child, batch)) for batch in batches),
    )
    assert filesystem(drive).ls("root/dup") == [f"root/dup/{i}" for i in ids]
    assert "name='dup'" in query(requests[0])["q"][0]
    assert [
        re.findall(r"'([^']+)' in parents", query(req)["q"][0])
        for req in requests[1:]
    ] == batches


@pytest.mark.parametrize("warmup", ["ls", "find"])
def test_listed_duplicate_parents_reuse_their_child_folders(
    mock_drive, warmup
):
    sub = dict(folder("sub", "S"), parents=["left"])
    file = {
        "name": "sub",
        "id": "F",
        "mimeType": "text/plain",
        "parents": ["right"],
    }
    page = listing(sub, file)
    drive, requests = mock_drive(
        listing(folder("dup", "left"), folder("dup", "right")),
        page,
        listing(),
        page,
        listing(),
        page,
    )
    fs = filesystem(drive)
    for _ in range(2):
        if warmup == "ls":
            fs.ls("root/dup")
        else:
            fs.find("root/dup", maxdepth=1)
        before = len(requests)
        assert fs.ls("root/dup/sub") == []
        (children,) = requests[before:]
        assert query(children)["q"] == ["('S' in parents) and trashed=false"]

    assert fs.info("root/dup/sub")["type"] == "file"
    assert "name='sub'" in query(requests[-1])["q"][0]


def test_incomplete_relisting_rechecks_children_of_duplicate_parents(
    mock_drive,
):
    first = dict(folder("sub", "S"), parents=["left"])
    second = folder("sub", "T")
    drive, requests = mock_drive(
        listing(folder("dup", "left"), folder("dup", "right")),
        listing(first),
        listing(first, second),  # Drive hides the second folder's parent.
        listing(first, dict(second, parents=["right"])),
        listing(),
    )
    fs = filesystem(drive)
    fs.ls("root/dup")
    fs.ls("root/dup")
    assert fs.ls("root/dup/sub") == []
    assert "name='sub'" in query(requests[-2])["q"][0]
    assert query(requests[-1])["q"] == [
        "('S' in parents or 'T' in parents) and trashed=false"
    ]


def test_ls_missing_folder_only_queries_its_name(mock_drive):
    drive, requests = mock_drive(listing())
    with pytest.raises(FileNotFoundError) as exc:
        filesystem(drive).ls("root/dup")
    assert exc.value.errno == errno.ENOENT
    (request,) = requests
    assert "name='dup'" in query(request)["q"][0]


def paged_duplicate_folders(mock_drive, last_page, *more):
    return mock_drive(
        listing(*(folder("dup", f"dir-{i}") for i in range(51))),
        response({"files": [batch_child("dir-0")], "nextPageToken": "second"}),
        last_page,
        *more,
    )


def test_ls_finishes_all_pages_before_requesting_the_next_batch(mock_drive):
    drive, requests = paged_duplicate_folders(
        mock_drive,
        listing(batch_child("dir-1")),
        listing(batch_child("dir-50")),
    )
    assert filesystem(drive).ls("root/dup") == [
        "root/dup/dir-0",
        "root/dup/dir-1",
        "root/dup/dir-50",
    ]
    _, first, second, last = requests
    assert query(second)["q"] == query(first)["q"]
    assert query(second)["pageToken"] == ["second"]
    assert query(last)["q"] == ["('dir-50' in parents) and trashed=false"]


def test_ls_stops_before_the_next_batch_if_a_page_is_incomplete(mock_drive):
    drive, requests = paged_duplicate_folders(
        mock_drive,
        response({"files": [batch_child("dir-1")], "incompleteSearch": True}),
    )
    with pytest.raises(OSError, match="Incomplete Drive listing"):
        filesystem(drive).ls("root/dup")
    _, first, second = requests
    assert query(second)["q"] == query(first)["q"]
    assert query(second)["pageToken"] == ["second"]


@pytest.mark.parametrize(
    ("detail", "fields", "expected"),
    [
        (
            False,
            "id,name,parents,mimeType",
            ["root/initial", "root/final/", "root/final"],
        ),
        (
            True,
            (
                "id,name,parents,mimeType,size,md5Checksum,"
                "shortcutDetails(targetId,targetMimeType)"
            ),
            [
                {
                    "name": "root/initial",
                    "type": "file",
                    "size": 1,
                    "checksum": "old",
                },
                {"name": "root/final/", "type": "directory", "size": 0},
                {
                    "name": "root/final",
                    "type": "file",
                    "size": 2,
                    "checksum": "new",
                },
            ],
        ),
    ],
)
def test_ls_requests_only_needed_fields_and_returns_rows_in_page_order(
    mock_drive, detail, fields, expected
):
    file = {
        "id": "A",
        "name": "initial",
        "mimeType": "text/plain",
        "size": "1",
        "md5Checksum": "old",
    }
    updated = dict(file, name="final", size="2", md5Checksum="new")
    directory = folder("final", "Z")
    drive, requests = mock_drive(
        response({"files": [file, directory], "nextPageToken": "next"}),
        listing(updated),
        listing(updated, directory),
        ({"status": "200", "content-length": "1"}, b"x"),
    )
    fs = filesystem(drive)
    assert fs.ls("root", detail=detail) == expected
    first, second = requests
    assert (
        query(first)["fields"]
        == query(second)["fields"]
        == [f"nextPageToken,incompleteSearch,files({fields})"]
    )
    assert query(second)["pageToken"] == ["next"]
    with fs.open("root/final", "rb") as stream:
        assert stream.read() == b"x"
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


def test_ls_deduplicates_a_file_shared_across_parent_batches(mock_drive):
    parents = [f"parent-{i}" for i in range(51)]
    shared = {
        "id": "shared",
        "name": "same",
        "mimeType": "text/plain",
        "parents": [parents[0], parents[-1]],
        "size": "1",
    }
    other = dict(shared, id="distinct", parents=[parents[-1]], size="2")
    folders = [folder("duplicate", item_id) for item_id in parents]
    drive, requests = mock_drive(
        response({"files": folders, "nextPageToken": "next"}),
        listing(folders[0]),
        listing(shared),
        listing(shared, other),
    )
    fs = filesystem(drive)
    assert [
        (item["name"], item["size"])
        for item in fs.ls("root/duplicate", detail=True)
    ] == [("root/duplicate/same", 1), ("root/duplicate/same", 2)]
    _, page, first, second = requests
    assert query(page)["pageToken"] == ["next"]
    assert [
        re.findall(r"'([^']+)' in parents", query(req)["q"][0])
        for req in (first, second)
    ] == [parents[:50], parents[50:]]


def test_find_tracks_a_moved_file_that_now_shares_its_name_with_a_folder(
    mock_drive,
):
    parents = [folder(f"dir{i}", f"P{i}") for i in range(51)]
    file = {"id": "A", "name": "item", "mimeType": "text/plain"}
    moved = dict(file, parents=["P50"])
    directory = dict(folder("item", "Z"), parents=["P50"])
    drive, requests = mock_drive(
        listing(*parents),
        listing(dict(file, parents=["P0"])),
        listing(moved, directory),
        listing(moved, directory),
        ({"status": "200", "content-length": "1"}, b"x"),
    )
    fs = filesystem(drive)
    assert fs.find("root", maxdepth=2) == ["root/dir50/item"]
    with fs.open("root/dir50/item", "rb") as stream:
        assert stream.read() == b"x"
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


@pytest.mark.parametrize(
    ("operation", "detail"), [("ls", False), ("find", False), ("find", True)]
)
def test_warm_directory_listing_uses_one_request_when_a_file_shares_its_name(
    mock_drive, operation, detail
):
    file = {"id": "A", "name": "data", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(file, folder("data", "Z")),
        listing(dict(file, id="N", name="note")),
    )
    fs = filesystem(drive)
    fs.ls("root")
    found = getattr(fs, operation)("root/data", detail=detail)
    assert list(found) == ["root/data/note"]
    assert [query(r)["q"] for r in requests[1:]] == [
        ["('Z' in parents) and trashed=false"]
    ]


@pytest.mark.parametrize("mount", ["root", "root/data", "root/data/sub"])
def test_warm_calls_below_a_folder_with_a_same_name_file_reuse_its_id(
    mock_drive, mount
):
    data = folder("data", "D")
    file = {"id": "A", "name": "data", "mimeType": "text/plain"}
    sub = folder("sub", "S")
    note = dict(file, id="N", name="note")
    drive, requests = mock_drive(
        listing(data, file),
        listing(sub),
        listing(note),
        listing(note),
        response({"id": "uploaded"}),
    )
    fs = filesystem(drive, mount)
    assert fs.exists("root/data/sub/note")
    before = len(requests)
    fs.makedirs("root/data/sub", exist_ok=True)
    assert len(requests) == before
    assert fs.exists("root/data/sub/note")
    assert [query(req)["q"] for req in requests[before:]] == [
        ["('S' in parents) and trashed=false and name='note'"]
    ]
    fs.touch("root/data/uploaded")
    assert [req[1] for req in requests[before + 1 :]] == ["POST"]


def test_find_caches_only_the_new_path_for_a_folder_moved_between_batches(
    mock_drive,
):
    parents = [folder(f"dir{i}", f"P{i}") for i in range(51)]
    child = folder("before", "C")
    drive, requests = mock_drive(
        listing(*parents),
        listing(dict(child, parents=["P0"])),
        listing(dict(child, name="after", parents=["P50"])),
        listing(),
    )
    fs = filesystem(drive)
    result = fs.find("root", maxdepth=2, withdirs=True)
    assert "root/dir50/after" in result
    assert "root/dir0/before" not in result
    before = len(requests)
    assert fs.exists("root/dir50/after")
    assert len(requests) == before
    assert not fs.exists("root/dir0/before")


def test_ls_finishes_listing_parents_resolved_before_a_rename(mock_drive):
    parents = [folder("dir", f"id-{i}") for i in range(51)]
    renamed = dict(parents[-1], name="renamed")
    child = {"id": "child", "name": "last-file", "mimeType": "text/plain"}

    def discover_rename(request):
        if "'id-0' in parents" in query(request)["q"][0]:
            assert fs.exists("root/renamed")

    drive, requests = mock_drive(
        listing(*parents),
        listing(renamed),
        listing(),
        listing(child),
        listing(),
        on_request=discover_rename,
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir")
    assert fs.ls("root/dir") == ["root/dir/last-file"]
    assert "'id-50' in parents" in query(requests[-1])["q"][0]
    assert fs.ls("root/dir") == []
    assert "'id-50' in parents" not in query(requests[-1])["q"][0]


def test_ls_reuses_exact_case_folder_across_parent_batches(mock_drive):
    parents = [folder("duplicate", f"id-{i}") for i in range(51)]
    name = r"File's\name"
    child = {"id": "child", "name": "contents", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(*parents),
        listing(folder(name.lower(), "wrong-case")),
        listing(folder(name, "exact")),
        listing(child),
    )
    fs = filesystem(drive)
    path = f"root/duplicate/{name}"
    assert fs.exists(path)
    assert fs.ls(path) == [path + "/contents"]

    _, first, second, children = requests
    for req, batch in ((first, parents[:50]), (second, parents[50:])):
        q = query(req)["q"][0]
        assert r"name='File\'s\\name'" in q
        assert "trashed=false" in q
        assert re.findall(r"'([^']+)' in parents", q) == [
            p["id"] for p in batch
        ]
    assert re.findall(r"'([^']+)' in parents", query(children)["q"][0]) == [
        "exact"
    ]


def test_repeated_separators_use_the_same_directory_cache(mock_drive):
    drive, requests = mock_drive(
        listing(folder("reports", "R")), listing(folder("daily", "D"))
    )
    fs = filesystem(drive)
    path = "gdrive://root///reports/////daily"
    assert fs.split_path(path) == ("root", "reports/daily")
    assert fs.exists(path)
    assert fs.exists("root/reports/daily")
    assert len(requests) == 2


def test_ls_evicts_the_old_path_after_a_folder_rename(mock_drive):
    drive, requests = mock_drive(
        listing(folder("old", "D")),
        listing(folder("child", "C")),
        listing(folder("new", "D"), folder("new", "other")),
        listing(),
        listing({"id": "note", "name": "note", "mimeType": "text/plain"}),
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/child")
    assert fs.ls("root") == ["root/new/", "root/new/"]
    assert not fs.exists("root/old/child")
    before = len(requests)
    assert fs.ls("root/new") == ["root/new/note"]
    assert len(requests) == before + 1
    assert set(
        re.findall(r"'([^']+)' in parents", query(requests[-1])["q"][0])
    ) == {"D", "other"}


@pytest.mark.parametrize("duplicate_parents", [False, True])
def test_second_open_of_a_name_shared_by_a_file_and_folder_reads_the_same_id(
    mock_drive, duplicate_parents
):
    parents = [folder("dup", "P"), folder("dup", "Q")]
    file = {"id": "A", "name": "item", "mimeType": "text/plain"}
    directory = folder("item", "Z")
    if duplicate_parents:
        file["parents"] = ["P"]
        directory["parents"] = ["Q"]
    found = listing(file, directory)
    media = ({"status": "200", "content-length": "1"}, b"x")
    drive, requests = mock_drive(
        *([listing(*parents)] if duplicate_parents else []),
        found,
        media,
        found,
        media,
    )
    fs = filesystem(drive)
    path = "root/dup/item" if duplicate_parents else "root/item"
    for _ in range(2):
        with fs.open(path, "rb") as stream:
            assert stream.read() == b"x"
        assert urlsplit(requests[-1][0]).path.endswith("/files/A")


@pytest.mark.parametrize("operation", ["ls", "find"])
def test_fresh_listing_forgets_only_the_disappeared_folder(
    mock_drive, operation
):
    keep, gone = folder("keep", "K"), folder("gone", "G")
    drive, requests = mock_drive(
        listing(gone), listing(keep), listing(keep), listing()
    )
    fs = filesystem(drive)
    assert fs.exists("root/gone")
    assert fs.exists("root/keep")
    if operation == "find":
        assert fs.find("root", maxdepth=1, withdirs=True) == [
            "root",
            "root/keep",
        ]
    else:
        assert fs.ls("root") == ["root/keep/"]
    assert fs.exists("root/keep")
    assert not fs.exists("root/gone")
    assert len(requests) == 4
    assert "name='gone'" in query(requests[-1])["q"][0]


def test_repeated_stat_reuses_the_folder_after_a_same_name_file_is_removed(
    mock_drive,
):
    file = {"id": "A", "name": "item", "mimeType": "text/plain"}
    directory = folder("item", "Z")
    drive, requests = mock_drive(
        listing(file, directory), response({}), listing(directory)
    )
    fs = filesystem(drive)
    fs.rm_file("root/item")
    assert fs.info("root/item")["type"] == "directory"
    before = len(requests)
    assert fs.info("root/item")["type"] == "directory"
    assert requests[before:] == []


def test_local_rename_preserves_cached_child(mock_drive):
    drive, requests = mock_drive(
        listing(folder("old", "D")),
        listing(folder("child", "C")),
        listing(),
        response(folder("new", "D")),
        listing(folder("new", "D")),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/child")
    fs.mv("root/old", "root/new")
    before = len(requests)
    assert fs.exists("root/new/child")
    assert len(requests) == before + 1
    assert "name='new'" in query(requests[-1])["q"][0]
    assert not fs.exists("root/old/child")


def test_old_lookup_cannot_restore_folder_after_empty_listing(mock_drive):
    def list_after_lookup_starts(request):
        if "name='gone'" in query(request)["q"][0] and not requests:
            assert fs.ls("root") == []

    drive, requests = mock_drive(
        listing(),
        listing(folder("gone", "D")),
        listing(),
        on_request=list_after_lookup_starts,
    )
    fs = filesystem(drive)
    assert fs.exists("root/gone")
    assert not fs.exists("root/gone")
    assert len(requests) == 3


WRITTEN_FILE = {"name": "item", "id": "A", "mimeType": "text/plain"}


@pytest.mark.parametrize(
    ("write", "responses"),
    [
        pytest.param(
            lambda fs: fs.cp_file("root/source", "root/dest/item"),
            [
                listing(dict(WRITTEN_FILE, name="source")),
                response(WRITTEN_FILE),
            ],
            id="copy",
        ),
    ],
)
def test_file_written_beside_cached_folder_can_be_read(
    mock_drive, write, responses
):
    directory = folder("item", "Z")
    drive, requests = mock_drive(
        listing(folder("dest", "P")),
        listing(directory),
        *responses,
        listing(WRITTEN_FILE, directory),
        ({"status": "200", "content-length": "1"}, b"x"),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dest/item")
    write(fs)
    with fs.open("root/dest/item", "rb") as stream:
        assert stream.read() == b"x"
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


def test_renamed_duplicate_keeps_each_parents_children_warm(mock_drive):
    left, right = folder("dup", "P"), folder("dup", "Q")
    child = dict(folder("left", "L"), parents=["P"])
    sibling = dict(folder("right", "R"), parents=["Q"])
    drive, requests = mock_drive(
        listing(left, right),
        listing(child, sibling),
        listing(dict(left, name="new"), right),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.find("root", maxdepth=2) == []
    assert fs.exists("root/dup/left")
    fs.makedirs("root/dup/right", exist_ok=True)
    assert len(requests) == 2
    fs.ls("root")
    assert fs.exists("root/new/left")
    assert fs.exists("root/dup/right")
    assert len(requests) == 3
    assert not fs.exists("root/dup/left")
    assert query(requests[-1])["q"] == [
        "('Q' in parents) and trashed=false and name='left'"
    ]


@pytest.mark.parametrize("is_folder", [True, False], ids=["folder", "file"])
def test_rename_rechecks_destination_after_parent_is_renamed(
    mock_drive, is_folder
):
    parent = folder("parent", "P")
    renamed_parent = dict(parent, name="renamed")
    source = folder("before", "A")
    if not is_folder:
        source["mimeType"] = "text/plain"
    renamed = dict(source, name="after")
    sibling = folder("after", "Z")

    def rename_parent(request):
        if request[1] == "PATCH" and urlsplit(request[0]).path.endswith("/A"):
            fs.mv("root/parent", "root/renamed")
            fs.ls("root/renamed")

    drive, requests = mock_drive(
        listing(parent),
        listing(),
        listing(source),
        listing(),
        response(renamed_parent),
        listing(renamed_parent),
        listing(source, sibling),
        response(renamed),
        listing(sibling, renamed),
        on_request=rename_parent,
    )
    fs = filesystem(drive)
    fs.mv("root/parent/before", "root/parent/after")
    fs.info("root/renamed/after")
    assert query(requests[-1])["q"] == [
        "('P' in parents) and trashed=false and name='after'"
    ]


def test_file_rename_rechecks_folder_discovered_during_the_move(mock_drive):
    def list_destination(request):
        if request[1] == "PATCH":
            assert fs.ls("root") == ["root/new/"]

    old = {"id": "A", "name": "old", "mimeType": "text/plain"}
    new = dict(old, name="new")
    directory = folder("new", "Z")
    drive, requests = mock_drive(
        listing(),
        listing(old),
        listing(directory),
        response(new),
        listing(new, directory),
        ({"status": "200", "content-length": "1"}, b"x"),
        on_request=list_destination,
    )
    fs = filesystem(drive)
    fs.mv("root/old", "root/new")
    with fs.open("root/new", "rb") as stream:
        assert stream.read() == b"x"
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


@pytest.mark.parametrize("operation", ["exists", "ls", "find"])
def test_failed_later_page_does_not_cache_partial_duplicate_matches(
    mock_drive, operation
):
    a, b = folder("dup", "A"), folder("dup", "B")
    drive, requests = mock_drive(
        response({"files": [a], "nextPageToken": "page2"}),
        response({"files": [], "incompleteSearch": True}),
        listing(a, b),
        listing(),
    )
    fs = filesystem(drive)
    with pytest.raises(OSError, match="Incomplete Drive listing"):
        if operation == "exists":
            fs.exists("root/dup")
        else:
            getattr(fs, operation)("root")
    assert fs.ls("root/dup") == []
    assert len(requests) == 4
    assert query(requests[1])["pageToken"] == ["page2"]
    assert "'A' in parents or 'B' in parents" in query(requests[-1])["q"][0]


@pytest.mark.parametrize(
    ("actual_parent", "max_probes"), [("P0", 1), ("P24", 8), ("P49", 7)]
)
def test_find_bounds_requests_to_locate_one_item_without_parents(
    mock_drive, mocker, actual_parent, max_probes
):
    folders = [folder(f"dir{i}", f"P{i}") for i in range(50)]
    note = {"id": "N", "name": "note", "mimeType": "text/plain"}
    drive, _ = mock_drive()
    queries = []

    def list_files(uri, method="GET", **kwargs):
        assert method == "GET"
        q = query((uri,))["q"][0]
        parents = re.findall(r"'([^']+)' in parents", q)
        queries.append(q)
        if parents == ["root"]:
            items = folders
        else:
            items = [note] if actual_parent in parents else []
        return Response({"status": "200"}), json.dumps(
            {"files": items}
        ).encode()

    mocker.patch.object(
        drive.auth.thread_local.http, "request", new=list_files
    )
    assert filesystem(drive).find("root") == [
        f"root/dir{actual_parent[1:]}/note"
    ]
    assert 1 <= len(queries) - 2 <= max_probes
    assert all("name='note'" in q for q in queries[2:])


def test_find_places_items_without_parents_by_name_and_id(mock_drive):
    a, b = folder("a", "A"), folder("b", "B")
    one = {"id": "1", "name": "one", "mimeType": "text/plain"}
    two = dict(one, id="2", name="two")
    drive, requests = mock_drive(
        listing(a, b),
        listing(one, two),
        listing(one, dict(two, id="unrelated")),
        listing(two),
    )
    assert filesystem(drive).find("root") == ["root/a/one", "root/b/two"]
    assert [query(r)["q"][0] for r in requests[2:]] == [
        "('A' in parents) and trashed=false and (name='one' or name='two')",
        "('B' in parents) and trashed=false and name='two'",
    ]


def test_find_places_two_items_without_parents_in_different_folders(
    mock_drive,
):
    one = {"id": "1", "name": "one", "mimeType": "text/plain"}
    two = dict(one, id="2", name="two")
    drive, requests = mock_drive(
        listing(*(folder(name, name.upper()) for name in "abcd")),
        listing(one, two),
        listing(),
        listing(one),
        listing(),
        listing(two),
    )
    assert filesystem(drive).find("root") == ["root/b/one", "root/d/two"]
    assert len(requests) == 6


def test_find_bounds_the_query_for_many_items_without_parents(mock_drive):
    items = [
        {"id": str(i), "name": f"file-{i}", "mimeType": "text/plain"}
        for i in range(51)
    ]
    drive, requests = mock_drive(
        listing(folder("a", "A"), folder("b", "B")),
        listing(*items),
        listing(*items),
    )
    assert filesystem(drive).find("root") == sorted(
        f"root/a/{item['name']}" for item in items
    )
    assert len(requests) == 3
    assert query(requests[-1])["q"] == ["('A' in parents) and trashed=false"]


def test_find_omits_a_file_that_disappears_between_pages(mock_drive):
    note = {"id": "N", "name": "note", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(folder("a", "A"), folder("b", "B")),
        response(
            {"files": [dict(note, parents=["A"])], "nextPageToken": "next"}
        ),
        listing(note),
        listing(),
        listing(),
    )
    assert filesystem(drive).find("root") == []
    assert [query(req)["q"][0] for req in requests[-2:]] == [
        "('A' in parents) and trashed=false and name='note'",
        "('B' in parents) and trashed=false and name='note'",
    ]


def test_find_keeps_cached_folders_when_items_without_parents_disappear(
    mock_drive,
):
    a, b = (dict(folder(n, n.upper()), parents=["root"]) for n in ("a", "b"))
    item = folder("renamed", "C")
    drive, requests = mock_drive(
        listing(a, b),
        listing(folder("old", "C")),
        listing(a, b, item),
        listing(),
        listing(),
        listing(),
    )
    fs = filesystem(drive)
    fs.ls("root")
    assert fs.exists("root/a/old")
    assert fs.find("root", maxdepth=2) == []
    before = len(requests)
    assert fs.exists("root/a/old")
    assert len(requests) == before


def test_ls_started_before_invalidation_cannot_evict_a_new_lookup(mock_drive):
    def refresh_during_listing(request):
        if query(request)["q"] == ["('root' in parents) and trashed=false"]:
            fs.invalidate_cache()
            assert fs.exists("root/old/child")

    old, child = listing(folder("old", "D")), listing(folder("child", "C"))
    drive, requests = mock_drive(
        old,
        child,
        old,
        child,
        listing(folder("new", "D")),
        on_request=refresh_during_listing,
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/child")
    assert fs.ls("root") == ["root/new/"]
    before = len(requests)
    assert fs.exists("root/old/child")
    assert len(requests) == before


def test_nested_file_operations_reuse_resolved_directories(mock_drive):
    a = dict(folder("a", "A"), parents=["run"])
    b = dict(folder("b", "B"), parents=["A"])
    c = dict(folder("c", "C"), parents=["B"])
    file = {
        "name": "test.txt",
        "id": "file",
        "mimeType": "text/plain",
        "parents": ["C"],
    }
    drive, requests = mock_drive(
        listing(folder("mount", "M")),
        listing(),
        response({"id": "run"}),
        listing(),
        response(a),
        listing(),
        response(b),
        listing(),
        response(c),
        response({"id": "file"}),
        listing(file),
        listing(a),
        listing(file),
        listing(file),
        listing(a, b, c, file),
    )
    fs = filesystem(drive, "root/mount")
    parent = "root/mount/run"
    leaf = parent + "/a/b/c"
    path = leaf + "/test.txt"
    fs.touch(path)
    assert [r[1] for r in requests] == [
        "GET",
        *(["GET", "POST"] * 4),
        "POST",
    ]
    assert [
        query(r)["q"][0].split("name=")[-1] for r in requests if r[1] == "GET"
    ] == ["'mount'", "'run'", "'a'", "'b'", "'c'"]

    for operation, target, expected in (
        (fs.exists, path, True),
        (fs.ls, parent, [parent + "/a/"]),
        (fs.ls, leaf, [path]),
        (fs.find, leaf, [path]),
        (fs.find, parent, [path]),
    ):
        before = len(requests)
        assert operation(target) == expected
        (request,) = requests[before:]
        assert request[1] == "GET" and "q" in query(request)


def test_find_matches_legacy_parent_before_assuming_root(mock_drive):
    folder = {
        "id": "dir",
        "name": "sub",
        "mimeType": FOLDER_MIME_TYPE,
        "parents": ["canonical-root"],
    }
    file = {
        "id": "file",
        "name": "child",
        "mimeType": "text/plain",
        "parents": ["elsewhere", "dir"],
    }
    drive, _ = mock_drive(
        response({"files": [folder]}), response({"files": [file, folder]})
    )
    fs = filesystem(drive)
    assert fs.exists("root/sub")
    assert fs.find("root") == ["root/sub/child"]


def test_ls_warms_folders_alongside_a_shared_file(mock_drive):
    sibling = folder("item", "Z")
    shared = dict(WRITTEN_FILE, parents=["root", "another-parent"])
    drive, requests = mock_drive(
        listing(shared, sibling, folder("child", "C")),
        listing(sibling, shared),
    )
    fs = filesystem(drive)
    assert fs.ls("root") == ["root/item", "root/item/", "root/child/"]
    assert fs.exists("root/child")
    assert len(requests) == 1
    assert fs.info("root/item")["type"] == "file"
    assert len(requests) == 2
    assert "name='item'" in query(requests[-1])["q"][0]


def test_ambiguous_parent_row_cannot_hide_a_file_at_the_root_alias(mock_drive):
    sub = dict(folder("sub", "P"), parents=["canonical-root"])
    directory = dict(folder("item", "Z"), parents=["canonical-root"])
    file = {
        "name": "item",
        "id": "A",
        "mimeType": "text/plain",
        "parents": ["canonical-root", "P"],
    }
    drive, requests = mock_drive(
        listing(sub),
        listing(sub, directory, file),
        listing(),
        listing(directory, file),
        ({"status": "200", "content-length": "1"}, b"x"),
    )
    fs = filesystem(drive)
    assert fs.exists("root/sub")
    assert fs.find("root", maxdepth=2) == ["root/sub/item"]
    with fs.open("root/item", "rb") as stream:
        assert stream.read() == b"x"
    assert "name='item'" in query(requests[-2])["q"][0]
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


@pytest.mark.parametrize("operation", ["trash", "rename"])
def test_directory_mutation_evicts_descendants_only(mock_drive, operation):
    moved = folder("renamed", "dir-id")
    child = dict(
        folder("child", "child-id"),
        parents=["dir-id"],
        capabilities={"canTrash": True},
    )
    mutation = (
        [listing(), response(moved)]
        if operation == "rename"
        else [
            response({"capabilities": {"canTrash": True}}),
            listing(child),
            listing(),
            response({}),
        ]
    )
    drive, requests = mock_drive(
        listing(folder("dir", "dir-id")),
        listing(folder("child", "child-id")),
        listing(folder("directory", "other-id")),
        *mutation,
        listing(),
    )
    fs = filesystem(drive, trash_only=True)
    assert fs.exists("root/dir/child")
    assert fs.exists("root/directory")
    before = len(requests)
    if operation == "rename":
        fs.mv("root/dir", "gdrive:///renamed")
        assert [r[1] for r in requests[before:]] == ["GET", "PATCH"]
        assert "name='renamed'" in query(requests[before])["q"][0]
    else:
        fs.rm("root/dir", recursive=True)
        methods = [r[1] for r in requests[before:]]
        assert methods == ["GET", "GET", "GET", "PATCH"]

    assert not fs.exists("root/dir/child")
    assert "name='dir'" in query(requests[-1])["q"][0]
    before = len(requests)
    assert fs.exists("root/directory")
    assert len(requests) == before


def test_move_rechecks_the_physical_destination_when_its_path_was_uncached(
    mock_drive,
):
    duplicate_parents = listing(folder("dup", "P"), folder("dup", "R"))
    q, t = folder("q", "Q"), folder("t", "T")
    cached, arriving = folder("x", "X"), folder("x", "N")
    # Drive returns q below one of the two dup folders without exposing which
    # one. The move can use Q and T even while q's path cannot be cached.
    hidden_parent = listing(q)
    move_t = [
        hidden_parent,
        hidden_parent,
        listing(),
        hidden_parent,
        response({"parents": ["canonical-root"]}),
        response(t),
    ]
    move_x = [
        hidden_parent,
        listing(t),
        hidden_parent,
        listing(arriving),
        hidden_parent,
        listing(t),
        listing(),
        hidden_parent,
        listing(t),
        response({"parents": ["Q"]}),
        response(arriving),
    ]
    drive, requests = mock_drive(
        listing(t),
        listing(cached),
        duplicate_parents,
        *move_t,
        *move_x,
        listing(dict(q, parents=["P"])),
        listing(t),
        listing(cached, arriving),
    )
    fs = filesystem(drive)
    assert fs.exists("root/t/x")
    assert fs.exists("root/dup")
    fs.mv("root/t", "root/dup/q")
    fs.mv("root/dup/q/x", "root/dup/q/t")
    with pytest.raises(FileExistsError):
        fs.rm_file("root/dup/q/t/x")
    assert query(requests[-1])["q"] == [
        "('T' in parents) and trashed=false and name='x'"
    ]


def test_invalidate_after_move_to_a_folder_with_hidden_parent(mock_drive):
    parents = listing(folder("dup", "P"), folder("dup", "R"))
    target = folder("q", "Q")
    moved = folder("t", "T")
    drive, requests = mock_drive(
        listing(moved),
        listing(folder("x", "X")),
        parents,
        listing(target),
        listing(target),
        listing(),
        listing(target),
        response({"parents": ["canonical-root"]}),
        response(moved),
        parents,
        listing(dict(target, parents=["P"])),
        listing(moved),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.exists("root/t/x")
    fs.mv("root/t", "root/dup/q")
    # Another client deletes x before this branch is rediscovered.
    fs.invalidate_cache("root/dup")
    assert fs.exists("root/dup/q/t")
    assert not fs.exists("root/dup/q/t/x")
    assert query(requests[-1])["q"] == [
        "('T' in parents) and trashed=false and name='x'"
    ]


def test_listing_after_parent_and_child_swap_places(mock_drive):
    a, b = folder("a", "A"), folder("b", "B")
    drive, requests = mock_drive(
        listing(a),
        listing(b, folder("gone", "X")),
        listing(a),  # Drive now has root/b/a and has removed gone.
        listing(b),
        listing(a),
        listing(),
    )
    fs = filesystem(drive)
    fs.ls("root/a")
    assert fs.ls("root/a/b") == ["root/a/b/a/"]
    fs.invalidate_cache("root/a")
    assert fs.ls("root/b") == ["root/b/a/"]
    assert not fs.exists("root/b/a/gone")
    assert query(requests[-1])["q"] == [
        "('A' in parents) and trashed=false and name='gone'"
    ]


def test_find_keeps_folders_warm_after_observing_both_sides_of_a_move(
    mock_drive,
):
    a, b = folder("a", "A"), folder("b", "B")
    drive, requests = mock_drive(
        listing(a),
        listing(b),
        listing(dict(a, parents=["B"]), dict(b, parents=["root"])),
    )
    fs = filesystem(drive)
    assert fs.exists("root/a/b")
    assert fs.find("root", withdirs=True) == ["root", "root/b", "root/b/a"]
    assert fs.exists("root/b/a")
    assert len(requests) == 3


def test_move_into_a_folder_that_shares_its_name_with_a_file(mock_drive):
    dest = folder("dest", "Z")
    file = {"id": "A", "name": "dest", "mimeType": "text/plain"}
    source = dict(file, id="source", name="source", parents=["canonical-root"])
    drive, requests = mock_drive(
        listing(file, dest),
        listing(source),
        listing(),
        response({"parents": ["canonical-root"]}),
        response(source),
    )
    fs = filesystem(drive)
    fs.ls("root")
    fs.mv("root/source", "root/dest")
    update = requests[-1]
    assert update[1] == "PATCH"
    assert query(update)["addParents"] == ["Z"]
    assert len(requests) == 5


def test_mv_after_a_file_at_the_target_renames_the_source_then_trashes_it(
    mock_drive,
):
    file = {"id": "A", "name": "dest", "mimeType": "text/plain"}
    source = dict(file, id="source", name="source")
    drive, requests = mock_drive(
        listing(file),
        listing(source),
        response(dict(source, name="dest")),
        response(dict(file, trashed=True)),
    )
    filesystem(drive).mv("root/source", "root/dest")
    assert [
        (method, urlsplit(uri).path.rsplit("/", 1)[-1], body)
        for uri, method, body, _ in requests[2:]
    ] == [
        ("PATCH", "source", json.dumps({"name": "dest"})),
        ("PATCH", "A", json.dumps({"trashed": True})),
    ]


@pytest.mark.parametrize("operation", ["cp_file", "mv"])
@pytest.mark.parametrize("trash_only", [True, False])
@pytest.mark.parametrize("kind", ["document", "shortcut"])
def test_copy_or_move_refuses_to_replace_a_workspace_file_or_shortcut(
    mock_drive, operation, trash_only, kind
):
    target = {
        "id": "T",
        "name": "dest",
        "mimeType": f"application/vnd.google-apps.{kind}",
        "parents": ["root"],
    }
    source = dict(target, id="S", name="source", mimeType="text/plain")
    if operation == "cp_file":
        # Another client replaced the ordinary file we knew at this path.
        old = dict(target, id="old", mimeType="text/plain")
        drive, requests = mock_drive(
            listing(old), listing(source), listing(target)
        )
    else:
        drive, requests = mock_drive(listing(target), listing(source))
    fs = filesystem(drive, trash_only=trash_only)
    if operation == "cp_file":
        assert fs.exists("root/dest")
        requests.clear()

    with pytest.raises(PermissionError) as error:
        getattr(fs, operation)("root/source", "root/dest")

    assert error.value.errno == errno.EPERM
    assert error.value.filename == "root/dest"
    assert [req[1] for req in requests] == ["GET", "GET"]


def test_mv_of_a_folder_after_a_file_at_the_target_raises_and_changes_nothing(
    mock_drive,
):
    file = {"id": "A", "name": "dest", "mimeType": "text/plain"}
    drive, requests = mock_drive(listing(file), listing(folder("dir", "D")))
    with pytest.raises(NotADirectoryError) as error:
        filesystem(drive).mv("root/dir", "root/dest")
    assert error.value.errno == errno.ENOTDIR
    assert error.value.filename == "root/dest"
    assert [r[1] for r in requests] == ["GET", "GET"]


def test_mv_reports_the_file_blocking_the_destination_parent(mock_drive):
    block = listing(dict(TEXT_FILE, id="B", name="block"))
    drive, _ = mock_drive(block, listing(NOTE), block)
    with pytest.raises(NotADirectoryError) as error:
        filesystem(drive).mv("root/note", "root/block/out")
    assert error.value.errno == errno.ENOTDIR
    assert error.value.filename == "root/block"


@pytest.mark.parametrize(
    ("source", "target", "item"),
    [
        ("root/item", "root/item", WRITTEN_FILE),
        ("root/dir", "root/dir/", folder("dir", "D")),
        ("root/dir/", "gdrive:///dir", folder("dir", "D")),
    ],
)
def test_mv_of_an_item_onto_its_own_path_changes_nothing(
    mock_drive, source, target, item
):
    drive, requests = mock_drive(listing(item))
    filesystem(drive).mv(source, target)
    assert sent(requests) == [("GET", "files")]


@pytest.mark.parametrize(
    "parents", [["root"], ["root", "other"]], ids=["one", "two"]
)
def test_cp_file_of_a_file_onto_its_own_path_changes_nothing(
    mock_drive, parents
):
    file = {
        "id": "A",
        "name": "file",
        "mimeType": "text/plain",
        "parents": parents,
    }
    drive, requests = mock_drive(listing(file))
    filesystem(drive).cp_file("root/file", "root/file")
    assert [r[1] for r in requests] == ["GET"]


def test_cp_file_of_a_file_onto_another_path_to_the_same_file_changes_nothing(
    mock_drive,
):
    file = {
        "id": "A",
        "name": "file",
        "mimeType": "text/plain",
        "parents": ["L", "R"],
    }
    drive, requests = mock_drive(
        listing(folder("right", "R")),
        listing(file),
        listing(folder("left", "L")),
        listing(file),
        listing(file),
    )
    fs = filesystem(drive)
    assert fs.exists("root/right/file")
    fs.cp_file("root/left/file", "root/right/file")
    assert [r[1] for r in requests] == ["GET"] * 5


@pytest.mark.parametrize("alias", ["root", "appDataFolder"])
def test_move_directory_to_implicit_root(mock_drive, alias):
    moved = folder("dir", "dir-id")
    drive, requests = mock_drive(
        listing(folder("sub", "sub-id")),
        listing(moved),
        listing(),
        response({"parents": ["sub-id"]}),
        response({"id": "my-drive"}),
        response(moved),
        listing(),
    )
    fs = filesystem(drive, alias)
    fs.mv(f"{alias}/sub/dir", "gdrive://" if alias == "root" else alias)
    assert any(
        urlsplit(req[0]).path.endswith("/files/" + alias) for req in requests
    )
    assert not fs.exists(f"{alias}/sub/dir")
    (update,) = [r for r in requests if r[1] == "PATCH"]
    assert query(update)["addParents"] == ["my-drive"]
    assert query(update)["removeParents"] == ["sub-id"]


def test_invalidated_lookup_does_not_recache_its_response(mock_drive):
    def invalidate(request):
        fs.invalidate_cache("root/dir")

    drive, _ = mock_drive(
        listing(folder("dir", "old")), listing(), on_request=invalidate
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir")
    assert not fs.exists("root/dir")


@pytest.mark.parametrize("trash_only", [True, False], ids=["trash", "delete"])
def test_delayed_lookup_cannot_restore_a_removed_folder(
    mock_drive, trash_only
):
    removing, lookup_started = Event(), Event()
    path = "root/dir"

    def pause_removal(request):
        if request[1] == "GET":
            return  # The emptiness check.
        removing.set()
        assert lookup_started.wait(5)

    def delay_listing(request):
        if removing.is_set():
            lookup_started.set()
            removal.result(timeout=5)

    found = listing(folder("dir", "D"))
    drive, lookups = mock_drive(
        found, found, listing(), on_request=delay_listing
    )
    writer, mutations = mock_drive(
        listing(), response({}), on_request=pause_removal
    )
    fs = filesystem(drive, trash_only=trash_only)
    assert fs.exists(path)

    def remove(http):
        drive.auth.thread_local.http = http
        fs.rm_file(path)

    with ThreadPoolExecutor(max_workers=1) as pool:
        removal = pool.submit(remove, writer.auth.thread_local.http)
        assert removing.wait(5)
        fs.invalidate_cache(path)
        assert fs.exists(path)  # The in-flight listing still sees the folder.
    assert not fs.exists(path)
    assert [r[1] for r in lookups] == ["GET"] * 3
    assert [r[1] for r in mutations] == [
        "GET",
        "PATCH" if trash_only else "DELETE",
    ]


def test_copy_into_parent_invalidated_during_lookup(mock_drive):
    def invalidate(request):
        if "name='child'" in query(request).get("q", [""])[0]:
            fs.invalidate_cache("root/dir")

    source = {"name": "source", "id": "source", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(folder("dir", "old-parent")),
        listing(source),
        listing(),
        response({"id": "new-child"}),
        response({"id": "copy"}),
        listing(),
        on_request=invalidate,
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir")
    fs.cp_file("root/source", "root/dir/child/copy")
    assert not fs.exists("root/dir/child")
    assert [
        json.loads(r[2])["parents"] for r in requests if r[1] == "POST"
    ] == [["old-parent"], ["new-child"]]


def test_move_refreshes_cached_destination_after_source_eviction(mock_drive):
    def invalidate(request):
        if request[1] == "PATCH":
            fs.invalidate_cache("root/dir")
            assert fs.exists("root/dst/dir/child")

    old = folder("dir", "already-there")
    moved = folder("dir", "moved")
    drive, requests = mock_drive(
        listing(folder("dst", "destination")),
        listing(moved),
        listing(),
        response({"parents": ["canonical-root"]}),
        listing(old),
        listing(folder("child", "old-child")),
        response(moved),
        listing(old, moved),
        listing(folder("child", "old-child"), folder("child", "new-child")),
        listing({"id": "file", "name": "arrived", "mimeType": "text/plain"}),
        on_request=invalidate,
    )
    fs = filesystem(drive)
    assert fs.exists("root/dst")
    fs.mv("root/dir", "root/dst")
    assert fs.ls("root/dst/dir/child") == ["root/dst/dir/child/arrived"]
    parents = query(requests[-1])["q"][0]
    assert "'old-child' in parents" in parents
    assert "'new-child' in parents" in parents


@pytest.mark.parametrize("other_instance", [True, False])
def test_unrelated_folder_creates_can_overlap(mock_drive, other_instance):
    first_create, release = Event(), Event()
    source = {"id": "src", "name": "src", "mimeType": "text/plain"}

    def hold_first(request):
        if request[1] == "POST" and not request[0].split("?")[0].endswith(
            "/copy"
        ):
            first_create.set()
            assert release.wait(10)

    def setup(name, hook=None):
        drive, _ = mock_drive(
            listing(source),
            listing(),
            response({"id": name}),
            response({"id": "copied"}),
            on_request=hook,
        )
        return filesystem(drive), drive.auth.thread_local.http

    first, first_http = setup("one", hold_first)
    other, other_http = setup("two")

    def copy(fs, http, name):
        fs.client.auth.thread_local.http = http
        fs.cp_file("root/src", f"root/{name}/copy")

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(copy, first, first_http, "one")
        try:
            assert first_create.wait(5)
            pool.submit(
                copy, other if other_instance else first, other_http, "two"
            ).result(timeout=5)
        finally:
            release.set()
        pending.result(timeout=5)

    assert first.exists("root/one")
    assert (other if other_instance else first).exists("root/two")


@pytest.mark.parametrize("trash_only", [True, False])
def test_rmdir_after_external_rename_forgets_the_old_path(
    mock_drive, trash_only
):
    drive, requests = mock_drive(
        listing(folder("old", "D")),
        listing(folder("child", "C")),
        listing(folder("new", "D")),
        listing(),
        response({}),
        listing(),
    )
    fs = filesystem(drive, trash_only=trash_only)
    assert fs.exists("root/old/child")
    fs.rmdir("root/new")
    assert not fs.exists("root/old/child")
    assert "name='old'" in query(requests[-1])["q"][0]


@pytest.mark.parametrize("trash_only", [True, False])
def test_rmdir_removes_only_a_freshly_resolved_empty_folder(
    mock_drive, trash_only
):
    drive, requests = mock_drive(
        listing(folder("dir", "old")),
        listing(folder("dir", "current")),
        listing(),
        response({}),
        listing(),
    )
    fs = filesystem(drive, trash_only=trash_only)
    assert fs.exists("root/dir")
    fs.rmdir("root/dir")
    assert not fs.exists("root/dir")
    _, resolve, children, remove, _ = requests
    assert "name='dir'" in query(resolve)["q"][0]
    assert query(children)["pageSize"] == ["1"]
    q = query(children)["q"][0]
    assert "'current' in parents" in q and ("trashed=false" in q) == trash_only
    assert urlsplit(remove[0]).path.endswith("/files/current")
    assert remove[1] == ("PATCH" if trash_only else "DELETE")


@pytest.mark.parametrize(
    "items,error",
    [
        ([], FileNotFoundError),
        (
            [{"name": "dir", "id": "F", "mimeType": "text/plain"}],
            NotADirectoryError,
        ),
        ([folder("dir", "A"), folder("dir", "B")], FileExistsError),
        (
            [
                folder("dir", "A"),
                {"name": "dir", "id": "F", "mimeType": "text/plain"},
            ],
            FileExistsError,
        ),
    ],
)
def test_rmdir_refuses_missing_files_and_ambiguous_names(
    mock_drive, items, error
):
    drive, requests = mock_drive(listing(*items))
    with pytest.raises(error):
        filesystem(drive).rmdir("root/dir")
    assert [req[1] for req in requests] == ["GET"]


@pytest.mark.parametrize(
    "pages",
    [
        [response({"files": [folder("dir", "D")], "incompleteSearch": True})],
        [
            response({"files": [folder("dir", "D")], "nextPageToken": "next"}),
            response({"files": [], "incompleteSearch": True}),
        ],
    ],
    ids=["first-page", "later-page"],
)
def test_rmdir_leaves_folder_alone_when_name_search_is_incomplete(
    mock_drive, pages
):
    drive, requests = mock_drive(*pages, listing(), response({}))
    with pytest.raises(OSError) as error:
        filesystem(drive, trash_only=False).rmdir("root/dir")
    assert error.value.errno == errno.EIO
    assert [req[1] for req in requests] == ["GET"] * len(pages)
    for req in requests:
        assert "incompleteSearch" in query(req)["fields"][0].split(",")


@pytest.mark.parametrize("root", ["root", "appDataFolder"])
def test_rmdir_protects_root_aliases(mock_drive, root):
    drive, requests = mock_drive()
    with pytest.raises(PermissionError):
        filesystem(drive, root).rmdir(root)
    assert not requests


@pytest.mark.parametrize(
    "page,code",
    [
        (listing({"id": "child"}), errno.ENOTEMPTY),
        (response({"files": [], "incompleteSearch": True}), errno.EIO),
    ],
)
def test_rmdir_checks_later_pages_before_removing_by_id(
    mock_drive, page, code
):
    drive, requests = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE, "parents": ["parent"]}),
        response({"files": [], "nextPageToken": "next"}),
        page,
    )
    with pytest.raises(OSError) as error:
        filesystem(drive, "FolderID").rmdir("FolderID")
    assert error.value.errno == code
    assert [r[1] for r in requests] == ["GET"] * 3
    assert query(requests[-1])["pageToken"] == ["next"]


@pytest.mark.parametrize(
    "missing", [True, False], ids=["missing", "now-a-file"]
)
def test_rmdir_evicts_a_stale_parent_and_its_children(mock_drive, missing):
    stale = (
        []
        if missing
        else [{"id": "F", "name": "old", "mimeType": "text/plain"}]
    )
    drive, requests = mock_drive(
        listing(folder("old", "D")),
        listing(folder("child", "C")),
        listing(*stale),
        listing(*stale),
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/child")
    with pytest.raises(
        FileNotFoundError if missing else NotADirectoryError
    ) as error:
        fs.rmdir("root/old/child")
    assert error.value.errno == (errno.ENOENT if missing else errno.ENOTDIR)
    assert not fs.exists("root/old/child")
    assert len(requests) == 4
    assert "name='old'" in query(requests[-1])["q"][0]


@pytest.mark.parametrize("warm", [False, True])
def test_rmdir_checks_configured_mount_before_a_sibling(mock_drive, warm):
    drive, requests = mock_drive(
        *([listing(folder("mount", "M"))] if warm else []), listing()
    )
    fs = filesystem(drive, "root/mount")
    if warm:
        assert fs.exists("root/mount")
    with pytest.raises(FileNotFoundError):
        fs.rmdir("root/sibling")
    assert len(requests) == (2 if warm else 1)
    assert all("name='mount'" in query(req)["q"][0] for req in requests)


def test_rmdir_by_id_lists_app_data_children_in_their_own_space(mock_drive):
    drive, requests = mock_drive(
        response(
            {
                "mimeType": FOLDER_MIME_TYPE,
                "spaces": ["appDataFolder"],
                "parents": ["appDataFolder"],
            }
        ),
        listing({"id": "child"}),
        credentials=Credentials(
            "token",
            granted_scopes=["https://www.googleapis.com/auth/drive.appdata"],
        ),
    )
    with pytest.raises(OSError) as error:
        filesystem(drive, "FolderID", trash_only=False).rmdir("FolderID")
    assert error.value.errno == errno.ENOTEMPTY
    stat, children = requests
    assert "spaces" in query(stat)["fields"][0].split(",")
    assert query(children)["spaces"] == ["appDataFolder"]
    assert [req[1] for req in requests] == ["GET", "GET"]


@pytest.mark.parametrize("trash_only", [True, False])
@pytest.mark.parametrize(
    "granted",
    [None, ["https://www.googleapis.com/auth/drive.file"]],
    ids=["unknown", "per-file"],
)
def test_rmdir_requires_granted_access_to_list_children(
    mock_drive, trash_only, granted
):
    credentials = Credentials(
        "token",
        scopes=["https://www.googleapis.com/auth/drive"],
        granted_scopes=granted,
    )
    drive, requests = mock_drive(
        listing(folder("dir", "D")), listing(), credentials=credentials
    )
    with pytest.raises(PermissionError) as error:
        filesystem(drive, trash_only=trash_only).rmdir("root/dir")
    assert error.value.errno == errno.EACCES
    assert [req[1] for req in requests] == ["GET", "GET"]


@pytest.mark.parametrize(
    "metadata,error",
    [
        ({"mimeType": FOLDER_MIME_TYPE, "trashed": True}, FileNotFoundError),
        ({"mimeType": "text/plain"}, NotADirectoryError),
        (
            {"mimeType": FOLDER_MIME_TYPE, "driveId": "FolderID"},
            PermissionError,
        ),
    ],
)
def test_rmdir_refuses_protected_or_invalid_folder_ids(
    mock_drive, metadata, error
):
    drive, requests = mock_drive(response(metadata))
    with pytest.raises(error):
        filesystem(drive, "FolderID").rmdir("FolderID")
    (stat,) = requests
    assert stat[1] == "GET"


@pytest.mark.parametrize("trash_only", [True, False])
@pytest.mark.parametrize(
    "deleted_elsewhere", [True, False], ids=["gone-before-delete", "success"]
)
def test_rmdir_by_id_rechecks_cached_children_after_removal(
    mock_drive,
    trash_only,
    deleted_elsewhere,
):
    metadata = response(
        {
            "mimeType": FOLDER_MIME_TYPE,
            "spaces": ["drive"],
            "parents": ["parent"],
        }
    )
    drive, requests = mock_drive(
        metadata,
        listing(folder("child", "C")),
        metadata,
        listing(),
        error_response(404, "notFound") if deleted_elsewhere else response({}),
        error_response(404, "notFound"),
    )
    fs = filesystem(drive, "FolderID", trash_only=trash_only)
    fs.makedirs("FolderID/child", exist_ok=True)
    if deleted_elsewhere:
        with pytest.raises(FileNotFoundError) as error:
            fs.rmdir("FolderID")
        assert error.value.errno == errno.ENOENT
    else:
        fs.rmdir("FolderID")
    with pytest.raises(FileNotFoundError):
        fs.makedirs("FolderID/child", exist_ok=True)
    assert [req[1] for req in requests] == [
        "GET",
        "GET",
        "GET",
        "GET",
        "PATCH" if trash_only else "DELETE",
        "GET",
    ]
    assert urlsplit(requests[-2][0]).path.endswith("/files/FolderID")
    assert "q" not in query(requests[-1])


@pytest.mark.parametrize("trash_only", [True, False])
def test_rmdir_after_a_delete_404_forgets_the_old_name(mock_drive, trash_only):
    drive, requests = mock_drive(
        listing(folder("old", "D")),
        listing(folder("new", "D")),
        listing(),
        error_response(404, "notFound"),
        listing(),
        listing(),
    )
    fs = filesystem(drive, trash_only=trash_only)
    assert fs.exists("root/old")
    with pytest.raises(FileNotFoundError):
        fs.rmdir("root/new")
    assert not fs.exists("root/old")
    assert not fs.exists("root/new")
    assert len(requests) == 6


@pytest.mark.parametrize("space", ["drive", "appDataFolder"])
def test_rmdir_accepts_service_account_scopes_for_the_target_space(
    mock_drive, space
):
    scope = "https://www.googleapis.com/auth/drive"
    scope += ".appdata" if space == "appDataFolder" else ""
    credentials = service_account.Credentials(
        None,
        "service@example.test",
        "https://oauth2.googleapis.com/token",
        scopes=[scope],
    )
    credentials.token = "token"
    drive, requests = mock_drive(
        response(
            {
                "mimeType": FOLDER_MIME_TYPE,
                "spaces": [space],
                "parents": ["parent"],
            }
        ),
        listing(),
        response({}),
        credentials=credentials,
    )
    filesystem(drive, "FolderID", trash_only=False).rmdir("FolderID")
    assert [req[1] for req in requests] == ["GET", "GET", "DELETE"]


@pytest.mark.parametrize(
    ("code", "reason"), [(503, "backendError"), (409, "conflict")]
)
def test_rmdir_checks_emptiness_again_after_transient_failure(
    mock_drive, mocker, code, reason
):
    mocker.patch("time.sleep")
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(),
        error_response(code, reason),
        listing({"id": "new-child"}),
    )
    with pytest.raises(OSError) as error:
        filesystem(drive, trash_only=False).rmdir("root/dir")
    assert error.value.errno == errno.ENOTEMPTY
    assert error.value.filename == "root/dir"
    assert [r[1] for r in requests] == ["GET", "GET", "DELETE", "GET"]


@pytest.mark.parametrize(
    "last",
    [response({}), error_response(404, "notFound")],
    ids=["deleted", "already-gone"],
)
def test_permanent_delete_retries_conflicts_on_the_same_id(
    mock_drive, mocker, last
):
    sleep = mocker.patch("time.sleep")
    conflict = error_response(409, "conflict")
    drive, requests = mock_drive(listing(TEXT_FILE), conflict, conflict, last)
    filesystem(drive, trash_only=False).rm_file("root/a.txt")
    lookup, *deletes = requests
    assert lookup[1] == "GET"
    assert [(r[1], urlsplit(r[0]).path) for r in deletes] == [
        ("DELETE", "/drive/v3/files/A")
    ] * 3
    sleep.assert_not_called()


@pytest.mark.parametrize(
    ("other_errors", "expected_waits"),
    [
        ([], []),
        (
            [
                error_response(503, "backendError"),
                error_response(429, "rateLimitExceeded"),
            ],
            [0.5, 0.5 * 1.618],
        ),
    ],
    ids=["conflicts-only", "with-backoff"],
)
def test_third_delete_conflict_reaches_the_caller(
    mock_drive, mocker, other_errors, expected_waits
):
    sleep = mocker.patch("time.sleep")
    conflict = error_response(409, "conflict")
    failures = [conflict, *other_errors, conflict, conflict]
    drive, requests = mock_drive(listing(TEXT_FILE), *failures)
    with pytest.raises(ApiRequestError) as caught:
        filesystem(drive, trash_only=False).rm_file("root/a.txt")
    assert caught.value.error["code"] == 409
    assert caught.value.GetField("reason") == "conflict"
    assert [r[1] for r in requests] == ["GET"] + ["DELETE"] * len(failures)
    waits = [call.args[0] for call in sleep.call_args_list]
    assert waits == expected_waits


@pytest.mark.parametrize(
    ("trash_only", "code", "reason"),
    [
        (True, 409, "conflict"),
        (False, 409, "fileIdInUse"),
        (False, 400, "badRequest"),
    ],
)
def test_other_delete_errors_return_immediately(
    mock_drive, mocker, trash_only, code, reason
):
    sleep = mocker.patch("time.sleep")
    drive, requests = mock_drive(
        listing(TEXT_FILE), error_response(code, reason)
    )
    with pytest.raises(ApiRequestError) as caught:
        filesystem(drive, trash_only=trash_only).rm_file("root/a.txt")
    assert caught.value.GetField("reason") == reason
    assert [r[1] for r in requests] == [
        "GET",
        "PATCH" if trash_only else "DELETE",
    ]
    sleep.assert_not_called()


def reporting(http, on_request):
    """A mock connection that reports each request before answering it."""
    http.on_request = on_request
    return http


def run_while_paused(first, second, pause_method):
    """Start second while first waits for Drive's answer to pause_method.

    Return the methods second sent before first was answered.
    """
    started, release = Event(), Event()
    early = []

    def pause(request):
        if request[1] == pause_method:
            started.set()
            assert release.wait(5)

    def record(request):
        if not release.is_set():
            early.append(request[1])

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(first, pause)
        try:
            assert started.wait(5)
            later = pool.submit(second, record)
            # Give the second thread time to send a request if it can.
            time.sleep(0.2)
        finally:
            release.set()
        pending.result(timeout=5)
        return early, later


def test_write_waits_for_mkdir_of_the_same_name_and_raises_is_a_directory_error(
    mock_drive,
):
    creator, _ = mock_drive(listing(), response(folder("item", "Z")))
    writer, _ = mock_drive()
    fs = filesystem(creator)
    threads = creator.auth.thread_local
    creator_http = creator.auth.thread_local.http
    writer_http = writer.auth.thread_local.http

    def make_folder(on_request):
        threads.http = reporting(creator_http, on_request)
        fs.mkdir("root/item")

    def write(on_request):
        threads.http = reporting(writer_http, on_request)
        fs.touch("root/item")

    early, later = run_while_paused(make_folder, write, "POST")
    assert early == []
    with pytest.raises(IsADirectoryError):
        later.result(timeout=5)


def test_two_threads_writing_one_new_path_create_one_file(mock_drive):
    file = {
        "id": "A",
        "name": "new",
        "mimeType": "text/plain",
        "parents": ["RealRoot"],
    }
    first, _ = mock_drive(response(file))
    second, second_requests = mock_drive(response(file))
    fs = filesystem(first)
    threads = first.auth.thread_local
    first_http = first.auth.thread_local.http
    second_http = second.auth.thread_local.http

    def write_first(on_request):
        threads.http = reporting(first_http, on_request)
        fs.pipe_file("root/new", b"one")

    def write_second(on_request):
        threads.http = reporting(second_http, on_request)
        fs.pipe_file("root/new", b"two")

    early, later = run_while_paused(write_first, write_second, "POST")
    later.result(timeout=5)
    assert early == []
    assert [r[1] for r in second_requests] == ["PATCH"]


def test_invalidating_a_file_forgets_its_id_but_keeps_its_parent(mock_drive):
    item = {"id": "A", "name": "item", "parents": ["D"]}
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        response(item),
        response(dict(item, id="B")),
    )
    fs = filesystem(drive)
    fs.pipe_file("root/dir/item", b"one")
    fs.invalidate_cache("root/dir/item")
    fs.pipe_file("root/dir/item", b"two")
    assert [r[1] for r in requests] == ["GET", "POST", "POST"]


def test_invalidating_a_folder_forgets_descendants_and_keeps_siblings(
    mock_drive,
):
    folders = listing(folder("dir", "D"), folder("dir", "E"))
    nested = listing(dict(folder("nested", "N"), parents=["E"]))
    kept = {"id": "A", "name": "item", "parents": ["S"]}
    forgotten = {"id": "B", "name": "item", "parents": ["N"]}
    drive, requests = mock_drive(
        listing(folder("directory", "S")),
        response(kept),
        folders,
        nested,
        response(forgotten),
        response(kept),
        folders,
        nested,
        response(dict(forgotten, id="C")),
    )
    fs = filesystem(drive)
    fs.pipe_file("root/directory/item", b"one")
    fs.pipe_file("root/dir/nested/item", b"one")
    before = len(requests)

    fs.invalidate_cache("gdrive://root/dir/")
    fs.pipe_file("root/directory/item", b"two")
    fs.pipe_file("root/dir/nested/item", b"two")

    assert [r[1] for r in requests[before:]] == ["PATCH", "GET", "GET", "POST"]
    assert urlsplit(requests[before][0]).path.endswith("/files/A")
    assert "name='dir'" in query(requests[before + 1])["q"][0]
    assert "name='nested'" in query(requests[before + 2])["q"][0]


def test_rmdir_on_a_known_file_keeps_the_overwrite_target(mock_drive):
    item = {
        "id": "A",
        "name": "item",
        "parents": ["RealRoot"],
        "mimeType": "text/plain",
    }
    drive, requests = mock_drive(response(item), listing(item), response(item))
    fs = filesystem(drive)
    fs.pipe_file("root/item", b"one")
    with pytest.raises(NotADirectoryError):
        fs.rmdir("root/item")
    fs.pipe_file("root/item", b"two")
    assert [r[1] for r in requests] == ["POST", "GET", "PATCH"]


def test_invalidating_a_folder_with_a_hidden_parent_forgets_its_file(
    mock_drive,
):
    parents = listing(folder("dup", "P"), folder("dup", "R"))
    hidden = listing(folder("nested", "N"))
    item = {"id": "A", "name": "item", "parents": ["N"]}
    drive, requests = mock_drive(
        parents, hidden, response(item), hidden, response(dict(item, id="B"))
    )
    fs = filesystem(drive)
    fs.pipe_file("root/dup/nested/item", b"one")
    fs.invalidate_cache("root/dup/nested")
    fs.pipe_file("root/dup/nested/item", b"two")
    assert [r[1] for r in requests] == ["GET", "GET", "POST", "GET", "POST"]


def test_recursive_removal_forgets_unplaced_files_only_below_its_path(
    mock_drive,
):
    drive, _ = mock_drive(
        listing(folder("tree", "D")),
        response({"capabilities": {"canTrash": True}}),
        listing(),
        response({"trashed": True}),
    )
    fs = filesystem(drive)
    known = fs._dirs.known_files
    known.add("hidden", "tree/nested/file", "A", "text/plain")
    known.add("other", "treehouse/nested/file", "B", "text/plain")

    fs.rm("root/tree", recursive=True)

    assert known.get(["hidden"], "file") is None
    assert known.get(["other"], "file").id == "B"


@pytest.mark.parametrize("invalidated", [None, "root/item"])
def test_write_after_invalidate_cache_during_a_lookup_creates_a_file(
    mock_drive,
    invalidated,
):
    found = {"id": "A", "name": "item", "mimeType": "text/plain"}
    finder, _ = mock_drive(listing(found))
    writer, writer_requests = mock_drive(response(dict(found, id="B")))
    fs = filesystem(finder)
    threads = finder.auth.thread_local
    finder_http = finder.auth.thread_local.http
    writer_http = writer.auth.thread_local.http

    def look_up(on_request):
        threads.http = reporting(finder_http, on_request)
        assert fs.exists("root/item")

    def invalidate(on_request):
        fs.invalidate_cache(invalidated)

    _, later = run_while_paused(look_up, invalidate, "GET")
    later.result(timeout=5)
    threads.http = writer_http

    fs.pipe_file("root/item", b"new")

    assert [r[1] for r in writer_requests] == ["POST"]


@pytest.mark.parametrize(
    ("removals", "already_known"),
    [
        (["item"], False),
        (["item", "other", "third"], False),
        (["other"], False),
        (["other"], True),
    ],
    ids=["same-name", "past-cache-limit", "unrelated", "keep-known"],
)
def test_lookup_overlapping_file_removal_does_not_change_write_targets(
    mock_drive, monkeypatch, removals, already_known
):
    monkeypatch.setattr("pydrive2.fs.spec._KNOWN_FILES_LIMIT", 2)
    item = {
        "id": "A",
        "name": "item",
        "mimeType": "text/plain",
        "parents": ["RealRoot"],
    }

    def remove(fs):
        if already_known:
            fs.pipe_file("root/item", b"old")
        for name in removals:
            fs.rm_file(f"root/{name}")

    def look_up(fs):
        assert fs.exists("root/item") == (not already_known)

    responses = [response(item)] if already_known else []
    for name in removals:
        removed = item if name == "item" else dict(item, id=name, name=name)
        responses.extend([listing(removed), response({})])
    fs, requests = overlap_requests(
        mock_drive,
        first=remove,
        first_responses=responses,
        pause_on=lambda req: req[1] == "PATCH",
        second=look_up,
        second_responses=[
            listing() if already_known else listing(item),
            response(item),
        ],
    )

    fs.pipe_file("root/item", b"new")
    assert [r[1] for r in requests] == [
        "GET",
        "PATCH" if already_known else "POST",
    ]


def test_lookup_started_after_removal_remembers_the_new_file(mock_drive):
    old = {
        "id": "A",
        "name": "item",
        "mimeType": "text/plain",
        "parents": ["D"],
    }
    new = dict(old, id="B")
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(old),
        response({}),
        listing(new),
        response(new),
    )
    fs = filesystem(drive)
    fs.rm_file("root/dir/item")
    assert fs.exists("root/dir/item")
    fs.pipe_file("root/dir/item", b"new")

    assert [r[1] for r in requests] == ["GET", "GET", "PATCH", "GET", "PATCH"]
    assert urlsplit(requests[-1][0]).path.endswith("/files/B")


def test_write_after_exists_no_longer_finds_a_known_file_replaces_the_other(
    mock_drive,
):
    first = {"id": "A", "name": "file", "mimeType": "text/plain"}
    second = dict(first, id="B")
    drive, requests = mock_drive(
        listing(folder("dup", "P"), folder("dup", "Q")),
        listing(dict(first, parents=["P"]), dict(second, parents=["Q"])),
        listing(dict(second, parents=["Q"])),
        response(dict(second, parents=["Q"])),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dup/file")
    # Another client has removed A since.
    assert fs.exists("root/dup/file")

    fs.pipe_file("root/dup/file", b"new")

    assert requests[-1][1] == "PATCH"
    assert urlsplit(requests[-1][0]).path.endswith("/files/B")


def test_write_after_exists_found_a_lower_id_file_with_two_parents_replaces_it(
    mock_drive,
):
    first = {
        "id": "A",
        "name": "file",
        "mimeType": "text/plain",
        "parents": ["P", "X"],
    }
    second = dict(first, id="B", parents=["P"])
    drive, requests = mock_drive(
        listing(folder("dir", "P")),
        listing(first, second),
        response(first),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir/file")

    fs.pipe_file("root/dir/file", b"new")

    assert requests[-1][1] == "PATCH"
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


@pytest.mark.parametrize(
    "operation",
    [
        "trash",
        "delete",
        "recursive",
        "missing",
        "rename",
        "externally-renamed",
    ],
)
def test_removing_a_two_parent_file_forgets_its_other_path(
    mock_drive, operation
):
    item = {
        "id": "F",
        "name": "item",
        "mimeType": "text/plain",
        "parents": ["L", "R"],
    }
    # Another client can rename the file after we learn the right-hand alias.
    alias = (
        dict(item, name="previous")
        if operation == "externally-renamed"
        else item
    )
    other = dict(item, id="U", parents=["S"])
    mutation = (
        [listing(), listing(item), response(dict(item, name="new"))]
        if operation == "rename"
        else [
            listing(item),
            error_response(404, "notFound")
            if operation == "missing"
            else response({}),
        ]
    )
    drive, requests = mock_drive(
        listing(folder("left", "L")),
        listing(item),
        listing(folder("right", "R")),
        listing(alias),
        listing(folder("sibling", "S")),
        listing(other),
        *mutation,
        response(dict(alias, id="G", parents=["R"])),
        response(other),
    )
    fs = filesystem(drive, trash_only=operation != "delete")
    assert fs.exists("root/left/item")
    right_path = "root/right/" + alias["name"]
    assert fs.exists(right_path)
    assert fs.exists("root/sibling/item")
    if operation == "rename":
        fs.mv("root/left/item", "root/left/new")
    elif operation == "missing":
        with pytest.raises(FileNotFoundError):
            fs.rm("root/left/item", recursive=True)
    elif operation == "recursive":
        fs.rm("root/left/item", recursive=True)
    else:
        fs.rm_file("root/left/item")

    before = len(requests)
    fs.pipe_file(right_path, b"new file")
    fs.pipe_file("root/sibling/item", b"overwrite")
    assert [r[1] for r in requests[before:]] == ["POST", "PATCH"]
    assert urlsplit(requests[-1][0]).path.endswith("/files/U")


def test_write_after_mv_renamed_a_file_with_two_parents_replaces_it(
    mock_drive,
):
    old = {
        "id": "A",
        "name": "old",
        "mimeType": "text/plain",
        "parents": ["P", "X"],
    }
    new = dict(old, name="new")
    drive, requests = mock_drive(
        listing(folder("dir", "P")),
        listing(),
        listing(old),
        response(new),
        response(new),
    )
    fs = filesystem(drive)
    fs.mv("root/dir/old", "root/dir/new")
    before = len(requests)

    fs.pipe_file("root/dir/new", b"data")

    assert sent(requests[before:]) == [("PATCH", "A")]


def test_write_after_cp_file_onto_a_found_file_replaces_the_copy(
    mock_drive,
):
    found = {
        "id": "A",
        "name": "item",
        "mimeType": "text/plain",
        "parents": ["RealRoot", "P"],
    }
    drive, requests = mock_drive(
        listing(folder("other", "P")),
        listing(found),
        listing(found),
        listing(dict(found, id="S", name="source", parents=["RealRoot"])),
        listing(found),
        response(dict(found, id="B", parents=["RealRoot"])),
        response(dict(found, trashed=True)),
        response(dict(found, id="B", parents=["RealRoot"])),
        response({"id": "RealRoot"}),
        response(dict(found, id="C", parents=["P"])),
    )
    fs = filesystem(drive)
    assert fs.exists("root/other/item")
    assert fs.exists("root/item")
    fs.cp_file("root/source", "root/item")

    fs.pipe_file("root/item", b"new")

    fs.pipe_file("root/other/item", b"new at the old alias")
    assert [
        (method, urlsplit(uri).path.rsplit("/", 1)[-1])
        for uri, method, *_ in requests[5:]
    ] == [
        ("POST", "copy"),
        ("PATCH", "A"),
        ("PATCH", "B"),
        ("GET", "root"),
        ("POST", "files"),
    ]


def sent(requests):
    return [
        (method, urlsplit(uri).path.rsplit("/", 1)[-1])
        for uri, method, *_ in requests
    ]


@pytest.mark.parametrize("interrupt", ["invalidate", "ls"])
@pytest.mark.parametrize("replace_sibling", [False, True])
@pytest.mark.parametrize("operation", ["cp_file", "mv"])
def test_write_after_an_overtaken_replacement_lookup_rechecks_a_stale_lower_id(
    mock_drive, operation, replace_sibling, interrupt
):
    old = dict(TEXT_FILE, name="item", id="A", parents=["P"])
    other = dict(old, id="B", parents=["Q"])
    new = dict(old, id="C")
    source = dict(new, name="source")
    visible = listing(other) if replace_sibling else listing()
    lookups = (
        [listing(source), visible]
        if operation == "cp_file"
        else [visible, listing(source)]
    )
    drive, requests = mock_drive(
        listing(folder("dup", "P"), folder("dup", "Q")),
        listing(old),
        *lookups,
        response(new),
        *([response({})] if replace_sibling else []),
        listing(new),
        response(new),
    )
    fs = filesystem(drive)
    destination = "root/dup/item"
    assert fs.exists(destination)

    def invalidate_during_lookup(request):
        if "name='item'" in query(request).get("q", [""])[0]:
            threads = drive.auth.thread_local
            original = threads.http
            original.on_request = None
            if interrupt == "invalidate":
                fs.invalidate_cache("root/unrelated")
            else:
                reader, _ = mock_drive(listing())
                threads.http = reader.auth.thread_local.http
                try:
                    fs.ls("root/dup")
                finally:
                    threads.http = original

    drive.auth.thread_local.http.on_request = invalidate_during_lookup
    getattr(fs, operation)("root/dup/source", destination)
    before = len(requests)
    fs.pipe_file(destination, b"update")
    assert sent(requests[before:]) == [("GET", "files"), ("PATCH", "C")]


@pytest.mark.parametrize("operation", ["cp_file", "mv"])
def test_replacement_preserves_a_lower_file_learned_during_cleanup(
    mock_drive,
    operation,
):
    old = dict(TEXT_FILE, name="item", id="B", parents=["D"])
    lower = dict(old, id="A")
    replacement = dict(old, id="C")
    source = dict(replacement, name="source")
    lookups = [listing(source), listing(old)]
    if operation == "mv":
        lookups.reverse()
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(old),
        *lookups,
        response(replacement),
        response({}),
        listing(lower, replacement),
        response(lower),
    )
    fs = filesystem(drive)
    dest = "root/dir/item"
    assert fs.exists(dest)
    threads = drive.auth.thread_local
    writer = threads.http

    def observe_lower_file(request):
        if request[1] == "PATCH" and urlsplit(request[0]).path.endswith(
            "/files/B"
        ):
            reader, _ = mock_drive(listing(lower, old))
            threads.http = reader.auth.thread_local.http
            try:
                assert fs.exists(dest)
            finally:
                threads.http = writer

    writer.on_request = observe_lower_file
    getattr(fs, operation)("root/dir/source", dest)
    before = len(requests)
    fs.pipe_file(dest, b"update")
    assert sent(requests[before:]) == [("GET", "files"), ("PATCH", "A")]


@pytest.mark.parametrize("old_is_gone", [False, True])
def test_write_after_cp_file_replaced_the_lower_of_two_files_updates_the_other(
    mock_drive,
    old_is_gone,
):
    first = {"id": "A", "name": "item", "mimeType": "text/plain"}
    second = dict(first, id="B")
    drive, requests = mock_drive(
        listing(first, second),
        listing(dict(first, id="S", name="source")),
        listing(first, second),
        response(dict(first, id="C")),
        error_response(404, "notFound")
        if old_is_gone
        else response(dict(first, trashed=True)),
        response(dict(second, parents=["RealRoot"])),
        response({"id": "RealRoot"}),
    )
    fs = filesystem(drive)
    assert fs.exists("root/item")
    fs.cp_file("root/source", "root/item")

    fs.pipe_file("root/item", b"new")

    # Reads return B, the lowest ID left at the path, so the write goes there.
    assert sent(requests[3:]) == [
        ("POST", "copy"),
        ("PATCH", "A"),
        ("PATCH", "B"),
        ("GET", "root"),
    ]


@pytest.mark.parametrize("operation", ["cp_file", "mv"])
def test_concurrent_removal_during_replacement_cannot_restore_a_sibling(
    mock_drive, operation
):
    a = {"id": "A", "name": "item", "parents": ["D"], "mimeType": "text/plain"}
    b, c = dict(a, id="B"), dict(a, id="C")
    src = dict(c, name="source")
    lookups = (
        [listing(src), listing(a, b)]
        if operation == "cp_file"
        else [listing(a, b), listing(src)]
    )
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(a, b),
        *lookups,
        response(c),
        response(dict(a, trashed=True)),
        listing(c),
        response(c),
    )
    remover, _ = mock_drive(listing(b, c), response(dict(b, trashed=True)))
    fs = filesystem(drive)
    assert fs.exists("root/dir/item")
    threads = drive.auth.thread_local
    replacing_http = threads.http

    def remove_b_while_a_is_being_trashed(request):
        if request[1] == "PATCH" and urlsplit(request[0]).path.endswith(
            "/files/A"
        ):
            threads.http = remover.auth.thread_local.http
            try:
                fs.rm_file("root/dir/item")
            finally:
                threads.http = replacing_http

    replacing_http.on_request = remove_b_while_a_is_being_trashed
    getattr(fs, operation)("root/dir/source", "root/dir/item")
    before = len(requests)
    fs.pipe_file("root/dir/item", b"overwrite")
    assert sent(requests[before:]) == [("GET", "files"), ("PATCH", "C")]


@pytest.mark.parametrize("trash_only", [True, False])
@pytest.mark.parametrize("first_move_visible", [False, True])
@pytest.mark.parametrize("read_before_write", [False, True])
@pytest.mark.parametrize("second_operation", ["mv", "cp_file"])
def test_write_after_overlapping_transfers_updates_the_file_a_fresh_lookup_reads(
    mock_drive,
    trash_only,
    first_move_visible,
    read_before_write,
    second_operation,
):
    old = {
        "id": "O",
        "name": "report",
        "mimeType": "text/plain",
        "parents": ["D"],
    }
    a = dict(old, id="A", md5Checksum="digest-A")
    z = dict(old, id="Z", md5Checksum="digest-Z")
    delayed, fast = (a, z) if first_move_visible else (z, a)
    survivors = [z] if first_move_visible else [z, a]
    expected = min(f["id"] for f in survivors)
    renaming, resume = Event(), Event()

    def delay_rename_reply(request):
        if request[1] == "PATCH" and urlsplit(request[0]).path.endswith(
            "/" + delayed["id"]
        ):
            renaming.set()
            assert resume.wait(5)

    early, _ = mock_drive(
        listing(old),
        listing(dict(delayed, name="slow")),
        response(delayed),
        error_response(404, "notFound")
        if not trash_only and not first_move_visible
        else response({}),
        on_request=delay_rename_reply,
    )
    # The second lookup can see the first rename before its reply arrives.
    visible = [old, delayed] if first_move_visible else [old]
    lookups = [listing(*visible), listing(dict(fast, name="fast"))]
    if second_operation == "cp_file":
        lookups.reverse()
    other, _ = mock_drive(
        *lookups,
        response(fast),
        response({}),
    )
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(*survivors),
        response(dict(old, id=expected)),
        response(dict(old, id=expected)),
    )
    fs = filesystem(drive, trash_only=trash_only)
    assert fs.exists("root/dir")
    dest = "root/dir/report"
    threads = drive.auth.thread_local
    main_http = threads.http
    early_http = early.auth.thread_local.http

    def move_slow():
        threads.http = early_http
        fs.mv("root/dir/slow", dest)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(move_slow)
        try:
            assert renaming.wait(5)
            threads.http = other.auth.thread_local.http
            getattr(fs, second_operation)("root/dir/fast", dest)
        finally:
            resume.set()
            threads.http = main_http
        future.result(timeout=5)

    if read_before_write:
        assert fs.exists(dest)
    fs.pipe_file(dest, b"first write")
    fs.pipe_file(dest, b"second write")
    assert sent(requests[1:]) == [
        ("GET", "files"),
        ("PATCH", expected),
        ("PATCH", expected),
    ]

    reader, reads = mock_drive(
        listing(folder("dir", "D")),
        listing(*survivors),
    )
    assert filesystem(reader).info(dest)["checksum"] == f"digest-{expected}"
    assert sent(reads) == [("GET", "files"), ("GET", "files")]


@pytest.mark.parametrize("trash_only", [True, False])
def test_copy_warns_if_cleanup_fails_and_keeps_the_lower_copy_known(
    mock_drive, caplog, trash_only
):
    found = {"id": "B", "name": "item", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(found),
        listing(dict(found, id="S", name="source")),
        listing(found),
        response(dict(found, id="A")),
        error_response(403, "insufficientFilePermissions"),
        response(dict(found, id="A", parents=["RealRoot"])),
        response({"id": "RealRoot"}),
    )
    fs = filesystem(drive, trash_only=trash_only)
    assert fs.exists("root/item")
    fs.cp_file("root/source", "root/item")

    (warning,) = [r for r in caplog.records if r.name == "pydrive2.fs.spec"]
    assert warning.levelno == logging.WARNING
    assert (
        "root/item" in warning.message
        and "replacement ID A" in warning.message
    )
    assert "old ID B: HTTP 403 insufficientFilePermissions" in warning.message
    assert sent(requests[4:]) == [("PATCH" if trash_only else "DELETE", "B")]

    fs.pipe_file("root/item", b"new")

    assert sent(requests[5:]) == [("PATCH", "A"), ("GET", "root")]


@pytest.mark.parametrize("trash_only", [True, False])
def test_move_warns_if_cleanup_fails_and_forgets_the_old_source_path(
    mock_drive, caplog, trash_only
):
    target = {"id": "A", "name": "dest", "mimeType": "text/plain"}
    source = dict(target, id="S", name="source")
    drive, requests = mock_drive(
        listing(target),
        listing(source),
        response(dict(source, name="dest")),
        error_response(403, "insufficientFilePermissions"),
        response(dict(source, id="N")),
    )
    fs = filesystem(drive, trash_only=trash_only)
    fs.mv("root/source", "root/dest")

    (warning,) = [r for r in caplog.records if r.name == "pydrive2.fs.spec"]
    assert warning.levelno == logging.WARNING
    assert (
        "root/dest" in warning.message
        and "replacement ID S" in warning.message
    )
    assert "old ID A: HTTP 403 insufficientFilePermissions" in warning.message
    assert sent(requests[2:]) == [
        ("PATCH", "S"),
        ("PATCH" if trash_only else "DELETE", "A"),
    ]

    fs.pipe_file("root/source", b"new")

    # The moved file is no longer known at its old path.
    assert sent(requests[4:]) == [("POST", "files")]


def test_failed_move_raises_before_removing_existing_destination(
    mock_drive, caplog
):
    target = {"id": "A", "name": "dest", "mimeType": "text/plain"}
    source = dict(target, id="S", name="source")
    drive, requests = mock_drive(
        listing(target),
        listing(source),
        error_response(403, "insufficientFilePermissions"),
    )
    with pytest.raises(ApiRequestError):
        filesystem(drive).mv("root/source", "root/dest")
    assert sent(requests[2:]) == [("PATCH", "S")]
    assert not any(r.name == "pydrive2.fs.spec" for r in caplog.records)


@pytest.mark.parametrize("old_survives", [False, True])
def test_move_warns_once_if_cleanup_retries_run_out(
    mock_drive, mocker, caplog, old_survives
):
    mocker.patch("time.sleep")
    attempts = []

    def lose_delete_response(request):
        if request[1] == "DELETE":
            attempts.append(request)
            raise TimeoutError("delete timed out")

    target = {"id": "A", "name": "dest", "mimeType": "text/plain"}
    source = dict(target, id="S", name="source")
    replacement = dict(source, name="dest", parents=["RealRoot"])
    remaining = [target, replacement] if old_survives else [replacement]
    selected = target if old_survives else replacement
    drive, requests = mock_drive(
        listing(target),
        listing(source),
        response(replacement),
        listing(*remaining),
        response(dict(selected, parents=["RealRoot"])),
        response({"id": "RealRoot"}),
        on_request=lose_delete_response,
    )
    fs = filesystem(drive, trash_only=False)
    fs.mv("root/source", "root/dest")
    assert len(attempts) == 4
    assert [r[1] for r in requests] == ["GET", "GET", "PATCH"]
    (warning,) = caplog.messages
    assert "old ID A" in warning and "delete timed out" in warning

    fs.pipe_file("root/dest", b"new")
    assert sent(requests[3:]) == [
        ("GET", "files"),
        ("PATCH", selected["id"]),
        ("GET", "root"),
    ]


@pytest.mark.parametrize("list_tree", ["ls", "find"])
def test_write_after_listing_colliding_sibling_parents_replaces_the_file(
    mock_drive, list_tree
):
    item = dict(TEXT_FILE, name="item", parents=["Q"])
    found = listing(dict(folder("item", "Z"), parents=["P"]), item)
    drive, requests = mock_drive(
        listing(folder("dup", "P"), folder("dup", "Q")),
        found,
        found,
        response(item),
    )
    fs = filesystem(drive)
    if list_tree == "ls":
        fs.ls("root/dup")
    else:
        fs.find("root/dup", maxdepth=1)
    assert fs.exists("root/dup/item")
    fs.pipe_file("root/dup/item", b"new")
    assert [r[1] for r in requests] == ["GET", "GET", "GET", "PATCH"]
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


def test_write_after_separately_listed_folders_gain_the_same_name(mock_drive):
    left, right = folder("left", "P"), folder("right", "Q")
    directory = dict(folder("item", "Z"), parents=["P"])
    item = dict(TEXT_FILE, name="item", parents=["Q"])
    drive, requests = mock_drive(
        listing(left, right),
        listing(directory),
        listing(item),
        # Another client renamed right to left.
        listing(left, dict(right, name="left")),
        listing(directory, item),
        response(item),
    )
    fs = filesystem(drive)
    fs.ls("root")
    fs.ls("root/left")
    fs.ls("root/right")
    fs.ls("root")
    assert fs.exists("root/left/item")
    fs.pipe_file("root/left/item", b"new")
    assert [req[1] for req in requests[4:]] == ["GET", "PATCH"]
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


@pytest.mark.parametrize("duplicate", [False, True])
def test_renaming_a_folder_updates_hidden_descendants_in_the_file_cache(
    mock_drive, duplicate
):
    old = folder("old", "D")
    folders = [old, folder("old", "E")] if duplicate else [old]
    drive, _ = mock_drive(
        listing(*folders), listing(), response(dict(old, name="new"))
    )
    fs = filesystem(drive)
    assert fs.exists("root/old")
    files = fs._dirs.known_files
    files.add("hidden", "old/nested/file", "A", "text/plain")
    files.add("other", "older/nested/file", "B", "text/plain")
    fs.mv("root/old", "root/new")
    assert (files.get(["hidden"], "file") is None) == duplicate
    fs.invalidate_cache("root/old")
    assert (files.get(["hidden"], "file") is None) == duplicate
    fs.invalidate_cache("root/new")
    assert files.get(["hidden"], "file") is None
    assert files.get(["other"], "file").id == "B"


def test_write_remembers_a_lookup_two_levels_below_a_hidden_parent(mock_drive):
    hidden = listing(folder("hidden", "H"))
    nested = listing(folder("nested", "N"))
    item = dict(TEXT_FILE, parents=["N"])
    drive, requests = mock_drive(
        listing(folder("dup", "P"), folder("dup", "Q")),
        hidden,
        nested,
        listing(item),
        hidden,
        nested,
        response(item),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dup/hidden/nested/a.txt")
    fs.pipe_file("root/dup/hidden/nested/a.txt", b"new")
    assert requests[-1][1] == "PATCH"
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


def test_write_replaces_the_lower_id_file_despite_a_same_name_folder(
    mock_drive,
):
    file = {
        "id": "A",
        "name": "item",
        "mimeType": "text/plain",
        "parents": ["real-root"],
    }
    drive, requests = mock_drive(
        listing(file, folder("item", "Z")),
        response(file),
        response({"id": "real-root"}),
    )
    fs = filesystem(drive)
    assert fs.exists("root/item")
    fs.pipe_file("root/item", b"new content")
    assert requests[1][1] == "PATCH"
    assert urlsplit(requests[1][0]).path.endswith("/files/A")


def test_write_after_known_file_eviction_creates_a_second_file(
    mock_drive,
    monkeypatch,
):
    others = 3
    monkeypatch.setattr("pydrive2.fs.spec._KNOWN_FILES_LIMIT", others)
    drive, requests = mock_drive(
        *(
            response({"id": f"F{i}", "name": f"f{i}"})
            for i in range(others + 2)
        )
    )
    fs = filesystem(drive)
    for i in range(others + 1):
        fs.pipe_file(f"root/f{i}", b"")

    fs.pipe_file("root/f0", b"")

    assert requests[-1][1] == "POST"


def overlap_requests(
    mock_drive, *, first, first_responses, pause_on, second, second_responses
):
    """Finish the first operation while the second awaits its Drive response."""
    started, release = Event(), Event()

    def pause(request):
        if pause_on(request):
            started.set()
            assert release.wait(5)

    def finish(request):
        release.set()
        pending.result(timeout=5)

    writer, _ = mock_drive(*first_responses, on_request=pause)
    reader, requests = mock_drive(*second_responses, on_request=finish)
    write_http = writer.auth.thread_local.http

    def run():
        fs.client.auth.thread_local.http = write_http
        first(fs)

    fs = filesystem(reader)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(run)
        try:
            assert started.wait(5)
            second(fs)
        finally:
            release.set()
        pending.result(timeout=5)
    return fs, requests


def test_folder_retired_before_its_children_arrive_cannot_warm_the_new_path(
    mock_drive,
):
    def retire(fs):
        assert fs.exists("root/old")
        assert fs.ls("root") == []

    def list_children(fs):
        assert fs.ls("root/old") == ["root/old/child/"]

    fs, _ = overlap_requests(
        mock_drive,
        first=retire,
        first_responses=[listing(folder("old", "D")), listing()],
        pause_on=lambda req: (
            query(req).get("q") == ["('root' in parents) and trashed=false"]
        ),
        second=list_children,
        second_responses=[
            listing(folder("child", "C")),
            listing(folder("new", "D")),
            listing(),
        ],
    )
    assert fs.exists("root/new")
    assert not fs.exists("root/new/child")


def test_late_lookup_cannot_reattach_an_id_retired_under_another_parent(
    mock_drive,
):
    def retire(request):
        if (
            "name='previous'" in query(request).get("q", [""])[0]
            and len(requests) == 2
        ):
            assert fs.ls("root/p") == []

    drive, requests = mock_drive(
        listing(folder("p", "P")),
        listing(folder("current", "D")),
        listing(),
        listing(folder("previous", "D")),
        listing(),
        on_request=retire,
    )
    fs = filesystem(drive)
    assert fs.exists("root/p/current")
    assert fs.exists("root/previous")
    assert not fs.exists("root/previous")


def test_listing_started_during_create_cannot_evict_the_new_folder(mock_drive):
    def read(fs):
        assert fs.ls("root") == []

    fs, requests = overlap_requests(
        mock_drive,
        first=lambda fs: fs.mkdir("root/item"),
        first_responses=[listing(), response(folder("item", "A"))],
        pause_on=lambda req: req[1] == "POST",
        second=read,
        second_responses=[listing(), listing(folder("item", "A"))],
    )
    before = len(requests)
    assert fs.exists("root/item")
    assert len(requests) == before


def test_create_rechecks_a_sibling_discovered_during_the_folder_post(
    mock_drive,
):
    sibling, created = folder("item", "Z"), folder("item", "A")

    def see_sibling(request):
        if request[1] == "POST":
            assert fs.ls("root") == ["root/item/"]

    drive, requests = mock_drive(
        listing(),
        listing(sibling),
        response(created),
        listing(sibling, created),
        on_request=see_sibling,
    )
    fs = filesystem(drive)
    fs.mkdir("root/item")
    assert fs.info("root/item")["type"] == "directory"
    assert "name='item'" in query(requests[-1])["q"][0]


def test_listing_started_before_move_cannot_hide_the_arriving_folder(
    mock_drive,
):
    dest, moved, other = (
        folder("dest", "P"),
        folder("item", "A"),
        folder("item", "Z"),
    )

    def move(request):
        if query(request).get("q") == ["('P' in parents) and trashed=false"]:
            fs.mv("root/item", "root/dest")

    drive, requests = mock_drive(
        listing(dest, moved),
        listing(),
        response({"parents": ["canonical-root"]}),
        response(moved),
        listing(other),
        listing(other, moved),
        on_request=move,
    )
    fs = filesystem(drive)
    fs.ls("root")
    assert fs.ls("root/dest") == ["root/dest/item/"]
    assert fs.info("root/dest/item")["type"] == "directory"
    assert query(requests[-1])["q"] == [
        "('P' in parents) and trashed=false and name='item'"
    ]


def test_delayed_lookup_caches_neither_the_old_name_nor_its_children(
    mock_drive,
):
    def observe_new_name(request):
        if "name='old'" in query(request)["q"][0] and not requests:
            assert fs.exists("root/new")

    drive, requests = mock_drive(
        listing(folder("new", "D")),
        listing(folder("old", "D")),
        listing(folder("child", "C")),
        listing(),
        listing(),
        on_request=observe_new_name,
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/child")
    assert not fs.exists("root/old")
    assert fs.exists("root/new")
    assert not fs.exists("root/new/child")
    assert len(requests) == 5


@pytest.mark.parametrize("older_finishes_first", [True, False])
def test_newer_listing_determines_which_id_a_warm_read_uses(
    mock_drive, older_finishes_first
):
    file = {"id": "A", "name": "item", "mimeType": "text/plain"}
    current, stale = folder("item", "CURRENT"), folder("item", "STALE")
    path = "root/item"
    media = ({"status": "200", "content-length": "1"}, b"x")
    drive, requests = mock_drive(
        listing(current, file), listing(current, file), media
    )
    fs = filesystem(drive)
    fs.ls("root")

    def start(pool, items):
        started, release = Event(), Event()

        def hold_lookup(request):
            if "q" in query(request):
                started.set()
                assert release.wait(5)

        worker, _ = mock_drive(listing(*items), media, on_request=hold_lookup)
        http = worker.auth.thread_local.http
        session = worker.auth.thread_local.session

        def read():
            drive.auth.thread_local.http = http
            drive.auth.thread_local.session = session
            with fs.open(path, "rb") as stream:
                return stream.read()

        result = pool.submit(read)
        assert started.wait(5)
        return release, result

    with ThreadPoolExecutor(max_workers=2) as pool:
        older = start(pool, [stale])
        newer = start(pool, [file, current])
        first, second = (
            (older, newer) if older_finishes_first else (newer, older)
        )

        def check(result):
            if result is older:
                with pytest.raises(IsADirectoryError):
                    result[1].result(timeout=5)
            else:
                assert result[1].result(timeout=5) == b"x"

        try:
            first[0].set()
            check(first)
        finally:
            second[0].set()
        check(second)
    with fs.open(path, "rb") as stream:
        assert stream.read() == b"x"
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


@pytest.mark.parametrize("invalidate", [False, True])
def test_concurrent_copies_create_their_shared_folder_once(
    mock_drive, invalidate
):
    creating, release = Event(), Event()
    second_started, second_lookup = Event(), Event()
    source = {"id": "src", "name": "src", "mimeType": "text/plain"}

    def pause_create(request):
        if request[1] == "POST" and json.loads(request[2]).get("mimeType"):
            creating.set()
            assert release.wait(5)

    def observe_lookup(request):
        q = query(request).get("q", [""])[0]
        if "name='src'" in q:
            second_started.set()
        if "name='ab'" in q:
            second_lookup.set()

    first, first_requests = mock_drive(
        listing(source),
        listing(),
        response({"id": "AB"}),
        response({"id": "first-copy"}),
        on_request=pause_create,
    )
    second, second_requests = mock_drive(
        listing(source),
        *([listing(folder("ab", "AB"))] if invalidate else []),
        response({"id": "second-copy"}),
        on_request=observe_lookup,
    )
    fs = filesystem(first)

    def copy(http, name):
        fs.client.auth.thread_local.http = http
        fs.cp_file("root/src", f"root/ab/{name}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(copy, first.auth.thread_local.http, "one")
        try:
            assert creating.wait(5)
            if invalidate:
                fs.invalidate_cache("root/ef")
            two = pool.submit(copy, second.auth.thread_local.http, "two")
            assert second_started.wait(5)
            # Drive cannot return the new folder until the first create finishes.
            assert not second_lookup.wait(0.1)
        finally:
            release.set()
        one.result(timeout=5)
        two.result(timeout=5)

    for requests in (first_requests, second_requests):
        assert json.loads(requests[-1][2])["parents"] == ["AB"]
    assert [r[1] for r in first_requests] == ["GET", "GET", "POST", "POST"]
    assert [r[1] for r in second_requests] == (
        ["GET", "GET", "POST"] if invalidate else ["GET", "POST"]
    )


def test_invalidating_an_unopened_mount_needs_no_drive_request(mock_drive):
    drive, requests = mock_drive()
    filesystem(drive, "root/parent/mount").invalidate_cache("root/parent")
    assert requests == []


def test_rediscovered_directory_id_leaves_its_old_path(mock_drive):
    drive, _ = mock_drive(
        listing(folder("old", "same-id")),
        listing(folder("new", "same-id")),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.exists("root/old")
    assert fs.exists("root/new")
    assert not fs.exists("root/old")


@pytest.mark.parametrize("operation", ["move", "trash", "delete"])
def test_folder_mutation_forgets_a_name_discovered_during_the_request(
    mock_drive, operation
):
    def rediscover(request):
        if request[1] in {"PATCH", "DELETE"}:
            assert fs.exists("root/other/child")

    drive, requests = mock_drive(
        listing(folder("old", "D")),
        # The destination lookup of a move, or the emptiness check.
        listing(),
        listing(folder("other", "D")),
        listing(folder("child", "C")),
        response(folder("new", "D")),
        listing(),
        on_request=rediscover,
    )
    fs = filesystem(drive, trash_only=operation != "delete")
    assert fs.exists("root/old")
    if operation == "move":
        fs.mv("root/old", "root/new")
    else:
        fs.rm_file("root/old")
    assert not fs.exists("root/other/child")
    assert "name='other'" in query(requests[-1])["q"][0]


def test_find_warms_descendants_when_it_rediscovers_a_renamed_folder(
    mock_drive,
):
    child = dict(folder("child", "C"), parents=["D"])
    note = {
        "id": "F",
        "name": "note",
        "mimeType": "text/plain",
        "parents": ["C"],
    }
    drive, requests = mock_drive(
        listing(folder("old", "D")),
        listing(folder("new", "D")),
        listing(child),
        listing(note),
        listing(child, note),
    )
    fs = filesystem(drive)
    assert fs.exists("root/old")
    assert fs.find("root/new") == ["root/new/child/note"]
    before = len(requests)
    assert fs.find("root/new") == ["root/new/child/note"]
    (warm,) = requests[before:]
    assert set(re.findall(r"'([^']+)' in parents", query(warm)["q"][0])) == {
        "D",
        "C",
    }


@pytest.mark.parametrize("duplicate", [False, True])
def test_rediscovered_directory_evicts_old_descendants(mock_drive, duplicate):
    old = [folder("old", "moved")]
    if duplicate:
        old.append(folder("old", "stays"))
    child = folder("child", "C")
    drive, requests = mock_drive(
        listing(*old),
        listing(child),
        listing(folder("sibling", "S")),
        listing(folder("new", "moved")),
        listing(),
        listing(child),
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/child")
    assert fs.exists("root/sibling")
    assert fs.exists("root/new")
    before = len(requests)
    assert not fs.exists("root/old/child")
    (lookup,) = requests[before:]
    expected = "'stays' in parents" if duplicate else "name='old'"
    assert expected in query(lookup)["q"][0]
    assert fs.exists("root/new/child")
    before = len(requests)
    assert fs.exists("root/sibling")
    assert len(requests) == before


def test_old_child_lookup_cannot_repopulate_a_rediscovered_directory(
    mock_drive,
):
    def rediscover(request):
        if "name='child'" in query(request)["q"][0]:
            assert fs.exists("root/new")

    drive, _ = mock_drive(
        listing(folder("old", "D")),
        listing(folder("new", "D")),
        listing(folder("child", "C")),
        listing(),
        on_request=rediscover,
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/child")
    assert not fs.exists("root/old/child")


@pytest.mark.parametrize("children_first", [False, True])
def test_find_uses_current_parent_links_after_a_rename(
    mock_drive, children_first
):
    old = dict(folder("old", "D"), parents=["root"])
    child = dict(folder("child", "C"), parents=["D"])
    file = {
        "id": "F",
        "name": "note",
        "mimeType": "text/plain",
        "parents": ["C"],
    }
    rows = [dict(old, name="new"), child, file]
    drive, requests = mock_drive(
        listing(old),
        listing(child),
        listing(*(reversed(rows) if children_first else rows)),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/child")
    before = len(requests)
    assert fs.find("root") == ["root/new/child/note"]
    assert len(requests) == before + 1
    assert not fs.exists("root/old/child")


def test_empty_root_marker_refreshes_a_folder_id_mount(mock_drive):
    drive, requests = mock_drive(
        response({"driveId": "shared"}),
        listing(folder("dir", "old")),
        response({"driveId": "new-drive"}),
        listing(),
    )
    fs = filesystem(drive, "FolderID")
    assert fs.exists("FolderID/dir")
    fs.invalidate_cache("")
    assert not fs.exists("FolderID/dir")
    assert query(requests[-1])["driveId"] == ["new-drive"]


@pytest.mark.parametrize("operation", ["rename", "trash", "delete"])
def test_file_mutation_reuses_cached_parent(mock_drive, operation):
    file = {"name": "file", "id": "blob", "mimeType": "text/plain"}
    mutation = (
        [listing(), listing(file), response(file)]
        if operation == "rename"
        else [listing(file), response({})]
    )
    drive, requests = mock_drive(listing(folder("dir", "parent")), *mutation)
    fs = filesystem(drive, trash_only=operation == "trash")
    assert fs.exists("root/dir")
    before = len(requests)
    if operation == "rename":
        fs.mv("root/dir/file", "root/dir/renamed")
        assert [r[1] for r in requests[before:]] == ["GET", "GET", "PATCH"]
    else:
        fs.rm_file("root/dir/file")
        method = "PATCH" if operation == "trash" else "DELETE"
        assert [r[1] for r in requests[before:]] == ["GET", method]
    assert all("q" in query(r) for r in requests[before:-1])
    before = len(requests)
    assert fs.exists("root/dir")
    assert len(requests) == before


@pytest.mark.parametrize("trash_only", [False, True])
@pytest.mark.parametrize(
    "error_detail",
    [
        {"reason": "insufficientFilePermissions"},
        {"reason": "forbidden", "location": "file.permissions"},
    ],
    ids=["reason", "location"],
)
def test_shared_drive_delete_permission_error(
    mock_drive, trash_only, error_detail
):
    denied = (
        {"status": "403"},
        json.dumps({"error": {"code": 403, "errors": [error_detail]}}),
    )
    drive, requests = mock_drive(
        response({"driveId": "shared"}),
        listing(folder("dir", "folder-id")),
        listing(),  # The folder is empty.
        denied,
    )
    fs = filesystem(drive, "shared", trash_only=trash_only)
    with pytest.raises(PermissionError) as caught:
        fs.rm_file("shared/dir")
    assert caught.value.errno == errno.EACCES
    assert caught.value.filename == "shared/dir"
    message = str(caught.value)
    if trash_only:
        assert "move the file into Trash" in message
        assert "Manager or Content Manager" in message
        assert requests[-1][1] == "PATCH"
    else:
        assert "permanently delete the file" in message
        assert "Manager" in message
        assert "Content Manager" not in message
        assert requests[-1][1] == "DELETE"
    assert fs.exists("shared/dir")
    assert len(requests) == 4


def test_copy_creates_missing_directories_and_copies_on_drive(mock_drive):
    source = {"name": "payload", "id": "source", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        response({"files": [source]}),
        response({"files": []}),
        response({"id": "new"}),
        response({"files": []}),
        response({"id": "nested"}),
        response({"id": "copy"}),
    )
    filesystem(drive).cp_file(
        path1="root/payload", path2="root/new/nested/copy"
    )
    (
        source_lookup,
        new_lookup,
        new_folder,
        nested_lookup,
        nested_folder,
        copy,
    ) = requests
    assert [r[1] for r in requests] == [
        "GET",
        "GET",
        "POST",
        "GET",
        "POST",
        "POST",
    ]
    assert "name='payload'" in query(source_lookup)["q"][0]
    assert "'root' in parents" in query(new_lookup)["q"][0]
    assert json.loads(new_folder[2])["parents"] == ["root"]
    assert "'new' in parents" in query(nested_lookup)["q"][0]
    assert json.loads(nested_folder[2])["parents"] == ["new"]
    assert urlsplit(copy[0]).path == "/drive/v3/files/source/copy"
    assert json.loads(copy[2]) == {
        "id": "new-3",
        "name": "copy",
        "parents": ["nested"],
    }


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (503, "backendError"),
        (403, "rateLimitExceeded"),
        (429, "rateLimitExceeded"),
    ],
)
def test_copy_retries_only_copy_request(mock_drive, mocker, code, reason):
    mocker.patch("time.sleep")
    source = {"name": "payload", "id": "source", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        response({"files": [source]}),
        error_response(code, reason),
        response({"id": "copy"}),
    )
    filesystem(drive).cp_file("root/payload", "root/copy")
    lookup, first, retry = requests
    assert lookup[1] == "GET"
    assert first[:3] == retry[:3]
    assert urlsplit(retry[0]).path.endswith("/source/copy")


def test_find_asks_once_for_a_name_shared_by_items_without_parents(
    mock_drive, mocker
):
    folders = [folder("dir0", "P0"), folder("dir1", "P1")]
    notes = {
        parent: {"id": f"N{parent}", "name": "note", "mimeType": "text/plain"}
        for parent in ("P0", "P1")
    }
    drive, _ = mock_drive()
    queries = []

    def list_files(uri, method="GET", **kwargs):
        q = query((uri,))["q"][0]
        parents = re.findall(r"'([^']+)' in parents", q)
        queries.append(q)
        if parents == ["root"]:
            items = folders
        else:
            items = [notes[parent] for parent in parents]
        return Response({"status": "200"}), json.dumps(
            {"files": items}
        ).encode()

    mocker.patch.object(
        drive.auth.thread_local.http, "request", new=list_files
    )
    assert sorted(filesystem(drive).find("root")) == [
        "root/dir0/note",
        "root/dir1/note",
    ]
    assert len(queries) > 2
    assert all(q.count("name='note'") == 1 for q in queries[2:])


def test_copy_stops_after_sixteen_tries_when_drive_keeps_failing(
    mock_drive, mocker
):
    sleep = mocker.patch("time.sleep")
    source = {"name": "payload", "id": "source", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        response({"files": [source]}),
        *[error_response(503, "backendError")] * 16,
    )
    with pytest.raises(ApiRequestError):
        filesystem(drive).cp_file("root/payload", "root/copy")
    assert len(requests) == 17
    waits = [call.args[0] for call in sleep.call_args_list]
    assert len(waits) == 15
    assert waits[0] == 0.5
    assert waits == sorted(waits)
    assert waits[-1] == 20


def test_copy_does_not_retry_a_permission_error(mock_drive, mocker):
    sleep = mocker.patch("time.sleep")
    source = {"name": "payload", "id": "source", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        response({"files": [source]}),
        error_response(403, "insufficientFilePermissions"),
    )
    with pytest.raises(ApiRequestError):
        filesystem(drive).cp_file("root/payload", "root/copy")
    assert len(requests) == 2
    sleep.assert_not_called()


def test_info_and_listing_request_only_required_fields(mock_drive):
    item = {
        "name": "payload",
        "id": "blob",
        "mimeType": "text/plain",
        "size": "3",
        "md5Checksum": "abc",
    }
    drive, requests = mock_drive(response({"files": [item]}))
    assert filesystem(drive).info("root/payload") == {
        "name": "root/payload",
        "type": "file",
        "size": 3,
        "checksum": "abc",
    }
    (lookup,) = requests
    assert query(lookup)["fields"] == [
        (
            "nextPageToken,incompleteSearch,files(id,name,parents,mimeType,"
            "size,md5Checksum,shortcutDetails(targetId,targetMimeType))"
        )
    ]


@pytest.mark.parametrize(
    ("media", "expected"),
    [
        (
            [({"status": "200", "content-length": "3"}, b"xyz")],
            [(3, 0), (3, 2), (3, 3)],
        ),
        ([({"status": "200"}, b"xyz")], [(None, 2), (None, 3)]),
    ],
    ids=["known-total", "unknown-total"],
)
def test_download_progress_uses_media_responses(
    mock_drive, tmp_path, media, expected
):
    source = {
        "name": "payload",
        "id": "file",
        "mimeType": "application/octet-stream",
    }
    drive, requests = mock_drive(response({"files": [source]}), *media)
    updates = []
    callback = Callback(
        hooks={"record": lambda size, value: updates.append((size, value))}
    )
    dest = tmp_path / "result"
    filesystem(drive).get_file(
        "root/payload", dest, callback=callback, block_size=2
    )
    lookup, *downloads = requests
    assert query(lookup)["q"]
    assert len(downloads) == len(media)
    assert all(query(request)["alt"] == ["media"] for request in downloads)
    assert updates == expected
    assert dest.read_bytes() == b"xyz"


TEXT_FILE = {"name": "a.txt", "id": "A", "mimeType": "text/plain"}
DOWNLOAD = ({"status": "200"}, b"data")


class ProgressSteps(Callback):
    """Record every progress value an upload reports."""

    def __init__(self):
        super().__init__()
        self.values = []

    def call(self, *args, **kwargs):
        self.values.append(self.value)


@pytest.mark.parametrize(
    ("connection_lost_at", "attempts"),
    [(None, 1), (1024 * 1024, 2)],
    ids=["one-attempt", "connection-lost-half-way"],
)
def test_upload_progress_goes_up_to_the_file_size(
    mock_drive, mocker, tmp_path, connection_lost_at, attempts
):
    mocker.patch("time.sleep")
    size = 2 * 1024 * 1024
    source = tmp_path / "source"
    source.write_bytes(bytes(size))
    failures = [connection_lost_at]

    def send(request):
        body = request[2]
        if hasattr(body, "read"):
            lost_at = failures.pop() if failures else None
            read = 0
            while chunk := body.read(8192):
                read += len(chunk)
                if read == lost_at:
                    raise ConnectionResetError("connection lost")

    session = (
        {"status": "200", "location": "https://example.test/upload"},
        "",
    )
    drive, _ = mock_drive(
        *[session] * attempts, response({"id": "file"}), on_request=send
    )
    progress = ProgressSteps()
    filesystem(drive).put_file(str(source), "root/source", callback=progress)
    assert progress.values == sorted(progress.values)
    assert (progress.size, progress.value) == (size, size)


@pytest.mark.parametrize("operation", ["get", "copy"])
@pytest.mark.parametrize("source", ["root/a.txt", PurePosixPath("root/a.txt")])
def test_recursive_transfer_of_one_file_keeps_the_first_id(
    mock_drive, mocker, tmp_path, operation, source
):
    drive, requests = mock_drive(
        DOWNLOAD if operation == "get" else response({"id": "copy"})
    )
    fs = filesystem(drive)
    # A second source lookup would return a different file at the same path.
    lookup = mocker.patch.object(
        fs,
        "_query_children",
        side_effect=[[TEXT_FILE], [dict(TEXT_FILE, id="B")]],
    )
    if operation == "get":
        target = tmp_path / "out"
        fs.get(rpath=source, lpath=str(target), recursive=True)
        assert target.read_bytes() == b"data"
        expected = "/drive/v3/files/A"
    else:
        fs.copy(source, ["root/b.txt"], True, None, "raise")
        expected = "/drive/v3/files/A/copy"

    assert urlsplit(requests[-1][0]).path == expected
    lookup.assert_called_once()


def test_transfer_delegates_non_listed_calls_to_the_next_filesystem_in_the_mro(
    mock_drive,
):
    calls = []

    class MeteredFileSystem(AbstractFileSystem):
        def get(self, rpath, lpath, recursive=False, **kwargs):
            calls.append(("get", recursive))
            return super().get(rpath, lpath, recursive=recursive, **kwargs)

        def copy(self, path1, path2, recursive=False, **kwargs):
            calls.append(("copy", recursive))
            return super().copy(path1, path2, recursive=recursive, **kwargs)

    class CombinedFileSystem(GDriveFileSystem, MeteredFileSystem):
        pass

    drive, _ = mock_drive()
    fs = CombinedFileSystem(
        "root", google_auth=drive.auth, skip_instance_cache=True
    )
    fs.get([], [])
    fs.copy([], [], recursive=False)
    assert calls == [("get", False), ("copy", False)]


@pytest.mark.parametrize("operation", ["get", "copy"])
def test_recursive_transfer_with_repeated_slash_transfers_listed_file_once(
    mock_drive, mocker, tmp_path, operation
):
    drive, requests = mock_drive(
        DOWNLOAD if operation == "get" else response({"id": "copy"})
    )
    fs = filesystem(drive)
    lookup = mocker.patch.object(
        fs,
        "_query_children",
        side_effect=[
            [dict(TEXT_FILE, id="FIRST")],
            [dict(TEXT_FILE, id="NEW")],
        ],
    )
    if operation == "get":
        target = tmp_path / "out"
        target.mkdir()
        fs.get("root//a.txt", str(target), recursive=True)
        assert (target / "a.txt").read_bytes() == b"data"
        expected = ["/drive/v3/files/FIRST"]
    else:
        fs.copy("root//a.txt", ["root/b.txt"], recursive=True)
        expected = ["/drive/v3/files/FIRST/copy"]

    assert [urlsplit(uri).path for uri, *_ in requests] == expected
    lookup.assert_called_once()


@pytest.mark.parametrize(
    ("operation", "hook"), [("get", "get_file"), ("copy", "cp_file")]
)
@pytest.mark.parametrize(
    ("source", "recursive"),
    [("root/a.txt", False), ("root/a.txt", True), ("root/*.txt", False)],
)
def test_transfer_uses_the_public_file_method_patched_on_the_class(
    mock_drive, mocker, tmp_path, operation, hook, source, recursive
):
    literal_non_recursive = source == "root/a.txt" and not recursive
    drive, requests = mock_drive(
        DOWNLOAD if operation == "get" else response({"id": "copy"}),
    )
    fs = filesystem(drive)
    lookup = mocker.patch.object(
        fs, "_query_children", return_value=[TEXT_FILE]
    )
    method = mocker.spy(GDriveFileSystem, hook)
    if operation == "get":
        fs.get(source, str(tmp_path / "out"), recursive=recursive)
        dest = tmp_path / "out"
        if source == "root/*.txt":
            dest = dest / "a.txt"
        assert dest.read_bytes() == b"data"
    else:
        fs.copy(source, ["root/b.txt"], recursive=recursive)
    method.assert_called_once()
    assert method.call_args.args[:2] == (fs, "root/a.txt")
    assert len(requests) == 1
    if not literal_non_recursive:
        lookup.assert_called_once()


def test_recursive_get_after_listing_a_name_with_a_slash_looks_it_up(
    mock_drive, tmp_path
):
    slashed = dict(TEXT_FILE, name="a/b.txt", id="E")
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(slashed),
        listing(),
    )
    with pytest.raises(FileNotFoundError):
        filesystem(drive).get(
            "root/source", str(tmp_path / "out"), recursive=True
        )
    assert "name='a'" in query(requests[-1])["q"][0]


def test_cp_file_after_the_source_is_deleted_raises_file_not_found(mock_drive):
    drive, requests = mock_drive(
        listing(TEXT_FILE),
        error_response(404, "copyFailed"),
        error_response(404, "notFound"),
    )
    with pytest.raises(FileNotFoundError) as error:
        filesystem(drive).cp_file("root/a.txt", "root/b.txt")
    assert error.value.__cause__.GetField("reason") == "copyFailed"
    copy, check = (urlsplit(uri).path for uri, *_ in requests[-2:])
    assert (copy, check) == ("/drive/v3/files/A/copy", "/drive/v3/files/A")


def test_cp_file_after_the_destination_folder_is_deleted_raises_drive_error(
    mock_drive,
):
    drive, requests = mock_drive(
        listing(TEXT_FILE),
        error_response(404, "notFound"),
        response({"id": "A"}),
    )
    with pytest.raises(ApiRequestError) as error:
        filesystem(drive).cp_file("root/a.txt", "root/b.txt")
    assert not isinstance(error.value, FileNotFoundError)
    assert error.value.error["code"] == 404
    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/A"


def test_cp_file_propagates_a_refused_source_probe(mock_drive):
    drive, requests = mock_drive(
        listing(TEXT_FILE),
        error_response(404, "notFound"),
        error_response(403, "forbidden"),
    )
    with pytest.raises(ApiRequestError) as error:
        filesystem(drive).cp_file("root/a.txt", "root/b.txt")
    assert error.value.error["code"] == 403
    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/A"


def test_recursive_copy_after_a_listed_file_is_deleted_copies_the_rest(
    mock_drive,
):
    second = dict(TEXT_FILE, name="b.txt", id="B")
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(TEXT_FILE, second),
        response({"mimeType": FOLDER_MIME_TYPE}),
        error_response(404, "notFound"),
        error_response(404, "notFound"),
        response({"id": "copy"}),
    )
    filesystem(drive).copy("root/source/", "root", recursive=True)
    paths = [urlsplit(uri).path for uri, *_ in requests[-3:]]
    assert paths == [
        "/drive/v3/files/A/copy",
        "/drive/v3/files/A",
        "/drive/v3/files/B/copy",
    ]


class ListAndGetBeforeTransfer(Callback):
    """List the folder and download one file through the filesystem first."""

    def __init__(self, fs, path, source, target):
        super().__init__()
        self.fs = fs
        self.path = path
        self.source = source
        self.target = target

    def branched(self, path_1, path_2, **kwargs):
        if path_1 == self.path:
            self.fs.find(self.source)
            self.fs.get_file(self.path, self.target)
        return Callback()


def test_recursive_get_after_a_callback_lists_a_replaced_file_keeps_the_listed_id(
    mock_drive, tmp_path
):
    listed = dict(TEXT_FILE, id="Z")
    replaced = dict(TEXT_FILE, id="B")
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(listed),
        listing(replaced),
        listing(replaced),
        ({"status": "200"}, b"new"),
        DOWNLOAD,
    )
    fs = filesystem(drive)
    callback = ListAndGetBeforeTransfer(
        fs, "root/source/a.txt", "root/source", str(tmp_path / "new.txt")
    )

    fs.get("root/source", str(tmp_path / "out"), True, callback)

    assert (tmp_path / "new.txt").read_bytes() == b"new"
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"data"
    assert "name='a.txt'" in query(requests[3])["q"][0]
    downloads = [urlsplit(uri).path for uri, *_ in requests[-2:]]
    assert downloads == ["/drive/v3/files/B", "/drive/v3/files/Z"]


def test_get_file_after_a_recursive_get_looks_the_path_up_again(
    mock_drive, tmp_path
):
    replaced = dict(TEXT_FILE, id="B")
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(TEXT_FILE),
        DOWNLOAD,
        listing(replaced),
        ({"status": "200"}, b"new"),
    )
    fs = filesystem(drive)
    fs.get("root/source", str(tmp_path / "out"), recursive=True)

    fs.get_file("root/source/a.txt", str(tmp_path / "again.txt"))

    assert (tmp_path / "again.txt").read_bytes() == b"new"
    assert "name='a.txt'" in query(requests[-2])["q"][0]
    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/B"


def test_recursive_get_after_listing_a_file_with_two_parents_looks_it_up(
    mock_drive, tmp_path
):
    shared = dict(TEXT_FILE, parents=["P", "Q"])
    other = dict(TEXT_FILE, id="Z", parents=["Q"])
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(folder("p", "P"), folder("q", "Q")),
        listing(shared, other),
        listing(shared),
        DOWNLOAD,
        listing(shared, other),
        DOWNLOAD,
    )

    filesystem(drive).get("root/source", str(tmp_path / "out"), recursive=True)

    assert (tmp_path / "out" / "q" / "a.txt").read_bytes() == b"data"
    paths = [urlsplit(uri).path for uri, *_ in requests]
    assert paths[4] == paths[6] == "/drive/v3/files/A"


def _text_file(name, item_id, *parents):
    item = {"id": item_id, "name": name, "mimeType": "text/plain"}
    if parents:
        item["parents"] = list(parents)
    return item


def _posted_copy_ops(requests):
    return [
        (urlsplit(uri).path, b["name"], b["parents"], b.get("mimeType"))
        for uri, verb, body, *_ in requests
        if verb == "POST"
        for b in (json.loads(body),)
    ]


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_recursive_copy_prefers_folders_over_lower_id_files(mock_drive, warm):
    sub = dict(folder("sub", "Z2"), parents=["Z"])
    drive, requests = mock_drive(
        listing(_text_file("src", "A"), folder("src", "Z")),
        listing(_text_file("sub", "A2", "Z"), sub),
        listing(_text_file("note", "N", "Z2")),
        listing(),  # isdir("root/dst")
        listing(),  # makedirs("root/dst")
        response({"id": "D"}),
        listing(),  # makedirs("root/dst/sub")
        response({"id": "DS"}),
        response({"id": "CN"}),  # copy("root/src/sub/note")
    )
    fs = filesystem(drive)
    if warm:
        fs.ls("root")
    fs.copy("root/src", "root/dst", recursive=True)

    assert _posted_copy_ops(requests) == [
        ("/drive/v3/files", "dst", ["root"], FOLDER_MIME_TYPE),
        ("/drive/v3/files", "sub", ["D"], FOLDER_MIME_TYPE),
        ("/drive/v3/files/N/copy", "note", ["DS"], None),
    ]


def test_recursive_copy_between_lists_keeps_the_given_pairs(mock_drive):
    drive, requests = mock_drive(
        listing(_text_file("b", "B")),
        response({"id": "X"}),
        listing(_text_file("a", "A")),
        response({"id": "Y"}),
    )
    filesystem(drive).copy(
        ["root/b", "root/a"], ["root/x", "root/y"], recursive=True
    )

    assert _posted_copy_ops(requests) == [
        ("/drive/v3/files/B/copy", "x", ["root"], None),
        ("/drive/v3/files/A/copy", "y", ["root"], None),
    ]


def test_bounded_recursive_copy_filters_start_and_child_folders_beside_lower_id_files(
    mock_drive,
):
    shadow = _text_file("src", "A")
    src = folder("src", "Z")
    child_shadow = _text_file("sub", "A2", "Z")
    child_dir = dict(folder("sub", "Z2"), parents=["Z"])
    note = _text_file("note", "N", "Z")
    extra = _text_file("other", "O", "Z")
    drive, requests = mock_drive(
        listing(shadow, src),
        listing(child_shadow, child_dir, note, extra),
        listing(),  # cp_file creates missing parent "root/dst"
        response({"id": "D"}),
        response({"id": "CN"}),
        response({"id": "CO"}),
    )
    filesystem(drive).copy(
        "root/src/", "root/dst/", recursive=True, maxdepth=1
    )

    assert _posted_copy_ops(requests) == [
        ("/drive/v3/files", "dst", ["root"], FOLDER_MIME_TYPE),
        ("/drive/v3/files/N/copy", "note", ["D"], None),
        ("/drive/v3/files/O/copy", "other", ["D"], None),
    ]


@pytest.mark.parametrize(
    "note_parents",
    [["P", "OUTSIDE"], ["OUTSIDE", "P"]],
    ids=["tree-parent-first", "external-parent-first"],
)
def test_recursive_copy_after_listing_a_file_with_two_parents_keeps_real_folders(
    mock_drive, note_parents
):
    shadow = _text_file("src", "A")
    src = folder("src", "Z")
    sub_shadow = _text_file("sub", "A2", "P")
    sub = dict(folder("sub", "Z2"), parents=["P"])
    deep_shadow = _text_file("deep", "A3", "Z2")
    deep = dict(folder("deep", "Z3"), parents=["Z2"])
    # Second parent outside the copied tree makes the multi-parent batch
    # listing incomplete without introducing a second path under root/src.
    note = _text_file("note", "N", *note_parents)
    other = _text_file("other", "O", "Q")
    drive, requests = mock_drive(
        listing(shadow, src),
        listing(
            dict(folder("p", "P"), parents=["Z"]),
            dict(folder("q", "Q"), parents=["Z"]),
        ),
        # Multi-parent item with an external parent invalidates listed.ids.
        listing(sub_shadow, sub, note, other),
        listing(deep_shadow, deep),  # children of Z2 after invalidation
        listing(),  # children of Z3 (empty)
        listing(),  # isdir("root/dst")
        listing(),  # makedirs("root/dst")
        response({"id": "D"}),
        listing(),  # makedirs("root/dst/p")
        response({"id": "DP"}),
        listing(note),  # fresh lookup for "root/src/p/note" after invalidation
        response({"id": "CNP"}),
        listing(),  # makedirs("root/dst/p/sub")
        response({"id": "DPS"}),
        listing(),  # makedirs("root/dst/p/sub/deep")
        response({"id": "DPSD"}),
        listing(),  # makedirs("root/dst/q")
        response({"id": "DQ"}),
        listing(
            other
        ),  # fresh lookup for "root/src/q/other" after invalidation
        response({"id": "CQO"}),
    )
    filesystem(drive).copy("root/src", "root/dst", recursive=True)

    assert _posted_copy_ops(requests) == [
        ("/drive/v3/files", "dst", ["root"], FOLDER_MIME_TYPE),
        ("/drive/v3/files", "p", ["D"], FOLDER_MIME_TYPE),
        ("/drive/v3/files/N/copy", "note", ["DP"], None),
        ("/drive/v3/files", "sub", ["DP"], FOLDER_MIME_TYPE),
        ("/drive/v3/files", "deep", ["DPS"], FOLDER_MIME_TYPE),
        ("/drive/v3/files", "q", ["D"], FOLDER_MIME_TYPE),
        ("/drive/v3/files/O/copy", "other", ["DQ"], None),
    ]


def test_recursive_copy_from_list_prefers_folders_over_lower_id_files(
    mock_drive,
):
    shadow = _text_file("src", "A")
    src = folder("src", "Z")
    sub_shadow = _text_file("sub", "A2", "Z")
    sub = dict(folder("sub", "Z2"), parents=["Z"])
    note = _text_file("note", "N", "Z2")
    note_new = _text_file("note", "N_NEW", "Z2")
    drive, requests = mock_drive(
        listing(shadow, src),
        listing(sub_shadow, sub),
        listing(note),
        listing(),  # isdir("root/dst")
        listing(),  # makedirs("root/dst/src") -> create "dst"
        response({"id": "D"}),
        listing(),  # create "src" under "dst"
        response({"id": "DSRC"}),
        listing(),  # makedirs("root/dst/sub") -> create "sub" under "dst"
        response({"id": "DSUB"}),
        listing(note_new),  # list copy looks files up fresh
        response({"id": "CN"}),
    )
    filesystem(drive).copy(["root//src"], "root/dst", recursive=True)

    assert _posted_copy_ops(requests) == [
        ("/drive/v3/files", "dst", ["root"], FOLDER_MIME_TYPE),
        ("/drive/v3/files", "src", ["D"], FOLDER_MIME_TYPE),
        ("/drive/v3/files", "sub", ["D"], FOLDER_MIME_TYPE),
        ("/drive/v3/files/N_NEW/copy", "note", ["D"], None),
    ]


def test_recursive_glob_copy_prefers_folders_over_lower_id_files(mock_drive):
    shadow = _text_file("src", "A")
    src = folder("src", "Z")
    sub_shadow = _text_file("sub", "A2", "Z")
    sub = dict(folder("sub", "Z2"), parents=["Z"])
    note = _text_file("note", "N", "Z")
    note_new = _text_file("note", "N_NEW", "Z")
    drive, requests = mock_drive(
        listing(shadow, src),  # glob("root/src*")
        listing(sub_shadow, sub, note),  # find("root/src")
        listing(),  # empty Z2
        listing(),  # isdir("root/dst")
        listing(),  # makedirs("root/dst")
        response({"id": "D"}),
        listing(note_new),  # recursive glob looks files up fresh
        response({"id": "CN"}),
        listing(),  # makedirs("root/dst/sub")
        response({"id": "DS"}),
    )
    filesystem(drive).copy("root/src*", "root/dst", recursive=True)

    assert _posted_copy_ops(requests) == [
        ("/drive/v3/files", "dst", ["root"], FOLDER_MIME_TYPE),
        ("/drive/v3/files/N_NEW/copy", "note", ["D"], None),
        ("/drive/v3/files", "sub", ["D"], FOLDER_MIME_TYPE),
    ]


@pytest.mark.parametrize("pattern", ["root/src/**/", "root/src*/**"])
def test_recursive_glob_copy_includes_a_shadowed_empty_folder(
    mock_drive, pattern
):
    shadow = _text_file("src", "A")
    src = folder("src", "Z")
    drive, requests = mock_drive(
        listing(shadow, src),  # expand the glob
        listing(),  # empty Z during glob
        listing(),  # empty Z during recursive expand_path
        listing(),  # isdir("root/dst")
        listing(),  # makedirs("root/dst/src") -> create "dst"
        response({"id": "D"}),
        listing(),  # create "src" under "dst"
        response({"id": "DS"}),
    )
    filesystem(drive).copy(pattern, "root/dst", recursive=True)

    assert _posted_copy_ops(requests) == [
        ("/drive/v3/files", "dst", ["root"], FOLDER_MIME_TYPE),
        ("/drive/v3/files", "src", ["D"], FOLDER_MIME_TYPE),
    ]


def test_bounded_recursive_glob_copy_filters_shadowed_folders(mock_drive):
    shadow = _text_file("src", "A")
    src = folder("src", "Z")
    sub_shadow = _text_file("sub", "A2", "Z")
    sub = dict(folder("sub", "Z2"), parents=["Z"])
    note = _text_file("note", "N", "Z")
    drive, requests = mock_drive(
        listing(shadow, src),  # glob("root/src*", maxdepth=2)
        listing(sub_shadow, sub, note),  # find("root/src", maxdepth=1)
        listing(note),  # isdir("root/src/note")
        listing(note),  # fresh lookup in cp_file
        listing(),  # create missing parent "root/dst"
        response({"id": "D"}),
        response({"id": "CN"}),
    )
    filesystem(drive).copy(
        "root/src*", "root/dst/", recursive=True, maxdepth=2
    )

    assert _posted_copy_ops(requests) == [
        ("/drive/v3/files", "dst", ["root"], FOLDER_MIME_TYPE),
        ("/drive/v3/files/N/copy", "note", ["D"], None),
    ]


def test_recursive_copy_after_a_listed_destination_file_became_a_folder_copies_into_it(
    mock_drive,
):
    listed = {"name": "out", "id": "O", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(listed),
        listing(folder("out", "D")),
        listing(),
        response({"id": "new-1"}),
        response({"id": "new-2"}),
    )

    filesystem(drive).copy("root/source", "root/source/out", recursive=True)

    posts = [
        (urlsplit(uri).path, json.loads(body))
        for uri, verb, body, *_ in requests
        if verb == "POST"
    ]
    assert len(posts) == 2
    assert (
        posts[0][1]["name"],
        posts[0][1]["parents"],
        posts[0][1]["mimeType"],
    ) == ("source", ["D"], FOLDER_MIME_TYPE)
    assert posts[1][0] == "/drive/v3/files/O/copy"
    assert (posts[1][1]["name"], posts[1][1]["parents"]) == ("out", ["new-1"])


@pytest.mark.parametrize(
    "source,recursive", [("root/dir", True), ("root/dir/*.txt", False)]
)
def test_listed_download_verifies_the_checksum_before_replacing_a_file(
    mock_drive,
    tmp_path,
    source,
    recursive,
):
    file = dict(
        TEXT_FILE, size="4", md5Checksum=hashlib.md5(b"good").hexdigest()
    )
    drive, requests = mock_drive(
        listing(folder("dir", "D")), listing(file), DOWNLOAD
    )
    out = tmp_path / "out"
    out.mkdir()
    # A literal directory copied into an existing directory retains its basename.
    dest = out / "dir" / "a.txt" if recursive else out / "a.txt"
    dest.parent.mkdir(exist_ok=True)
    dest.write_bytes(b"previous")
    with pytest.raises(OSError, match="corrupted") as caught:
        filesystem(drive).get(source, str(out), recursive=recursive)
    assert caught.value.errno == errno.EIO
    assert dest.read_bytes() == b"previous"
    assert "md5Checksum" in query(requests[1])["fields"][0]
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


def test_copy_of_a_glob_to_a_tuple_of_paths_copies_the_match(mock_drive):
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(TEXT_FILE),
        response({"id": "new-1"}),
    )

    filesystem(drive).copy("root/source/*.txt", ("root/b.txt",))

    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/A/copy"
    assert json.loads(requests[-1][2])["name"] == "b.txt"


@pytest.mark.parametrize("operation", ["copy", "get"])
def test_transfer_glob_requests_integrity_fields_only_for_downloads(
    mock_drive, tmp_path, operation
):
    digest = hashlib.md5(b"data").hexdigest()
    file = dict(TEXT_FILE, size="4", md5Checksum=digest)
    candidates = listing(dict(file, name="other.csv", id="B"), file)
    drive, requests = mock_drive(
        candidates,
        DOWNLOAD if operation == "get" else response({"id": "copy"}),
        candidates,
    )
    fs = filesystem(drive)

    if operation == "get":
        fs.get("root/*.txt", str(tmp_path / "out"))
        assert (tmp_path / "out" / "a.txt").read_bytes() == b"data"
    else:
        fs.copy("root/*.txt", ["root/out.txt"])
        assert urlsplit(requests[-1][0]).path == "/drive/v3/files/A/copy"

    fields = query(requests[0])["fields"][0]
    assert "mimeType" in fields
    assert ("size" in fields) == (operation == "get")
    assert ("md5Checksum" in fields) == (operation == "get")
    assert fs.glob("root/*.txt", detail=True) == {
        "root/a.txt": {
            "name": "root/a.txt",
            "type": "file",
            "size": 4,
            "checksum": digest,
        }
    }
    fields = query(requests[-1])["fields"][0]
    assert "size" in fields and "md5Checksum" in fields


@pytest.mark.parametrize("detail", [False, True])
def test_glob_matches_ls_and_find_file_metadata(mock_drive, detail):
    file = TEXT_FILE
    if detail:
        file = dict(
            file, size="4", md5Checksum=hashlib.md5(b"data").hexdigest()
        )
    candidates = listing(file)
    drive, requests = mock_drive(candidates, candidates, candidates)
    fs = filesystem(drive)

    result = fs.glob("root/*.txt", detail=detail)
    assert list(result) == ["root/a.txt"]
    assert result == fs.find("root", detail=detail)
    entries = list(result.values()) if detail else result
    assert entries == fs.ls("root", detail=detail)

    glob, find, ls = requests
    fields = query(glob)["fields"]
    assert fields == query(find)["fields"] == query(ls)["fields"]
    for field in ("size", "md5Checksum", "shortcutDetails"):
        assert (field in fields[0]) == detail


def test_glob_directory_pattern_and_literal_path(mock_drive):
    drive, requests = mock_drive(
        listing(TEXT_FILE, folder("sub", "S")), listing(TEXT_FILE)
    )
    fs = filesystem(drive)

    assert fs.glob("root/*/") == ["root/sub"]
    assert query(requests[0])["fields"] == [_NAME_FIELDS]
    assert fs.glob("root/a.txt") == ["root/a.txt"]


def test_rm_glob_requests_name_fields_only(mock_drive, mocker):
    drive, requests = mock_drive(
        listing(dict(TEXT_FILE, name="other.csv", id="B"), TEXT_FILE)
    )
    fs = filesystem(drive)
    remove = mocker.patch.object(fs, "rm_file")

    fs.rm("root/*.txt")

    remove.assert_called_once_with("root/a.txt")
    (glob_list,) = requests
    assert query(glob_list)["fields"] == [_NAME_FIELDS]


@pytest.mark.parametrize("folder_id", ["0", "Z"])
def test_copy_of_a_glob_checks_the_type_of_the_lowest_same_name_id(
    mock_drive, folder_id
):
    drive, requests = mock_drive(
        listing(folder("a.txt", folder_id), TEXT_FILE),
        response({"id": "copy"}),
    )
    filesystem(drive).copy("root/*.txt", ["root/b.txt"])
    copies = [
        urlsplit(uri).path for uri, method, *_ in requests if method == "POST"
    ]
    assert copies == ([] if folder_id == "0" else ["/drive/v3/files/A/copy"])


class CsvOnlyFileSystem(GDriveFileSystem):
    def glob(self, path, **kwargs):
        matches = super().glob(path, **kwargs)
        return [match for match in matches if match.endswith(".csv")]


def test_get_after_a_subclass_changes_glob_downloads_only_its_matches(
    mock_drive, tmp_path
):
    csv = {"name": "a.csv", "id": "A", "mimeType": "text/csv"}
    text = {"name": "b.txt", "id": "B", "mimeType": "text/plain"}
    drive, requests = mock_drive(listing(csv, text), DOWNLOAD)
    fs = CsvOnlyFileSystem(
        "root", google_auth=drive.auth, skip_instance_cache=True
    )

    fs.get("root/*", str(tmp_path / "out"))

    assert [path.name for path in (tmp_path / "out").iterdir()] == ["a.csv"]
    assert len(requests) == 2


@pytest.mark.parametrize("operation", ["glob", "copy"])
def test_glob_preserves_metadata_for_an_overridden_find(mock_drive, operation):
    class NonemptyFileSystem(GDriveFileSystem):
        def find(self, *args, detail=False, **kwargs):
            paths = super().find(*args, detail=detail, **kwargs)
            if detail:
                return {
                    p: entry for p, entry in paths.items() if entry["size"]
                }
            return paths

    responses = [
        listing(
            dict(TEXT_FILE, size="4"),
            dict(TEXT_FILE, id="B", name="empty", size="0"),
        )
    ]
    if operation == "copy":
        responses.append(response({"id": "copy"}))
    drive, requests = mock_drive(*responses)
    fs = NonemptyFileSystem(
        "root", google_auth=drive.auth, skip_instance_cache=True
    )
    if operation == "glob":
        assert fs.glob("root/*") == ["root/a.txt"]
    else:
        fs.copy("root/*", ["root/out"])
        assert urlsplit(requests[-1][0]).path == "/drive/v3/files/A/copy"
    assert "size" in query(requests[0])["fields"][0]


def test_get_of_a_glob_and_a_path_after_the_path_was_replaced_downloads_the_new_file(
    mock_drive, tmp_path
):
    csv = {"name": "a.csv", "id": "A", "mimeType": "text/csv"}
    old = {"name": "manual.txt", "id": "OLD", "mimeType": "text/plain"}
    new = dict(old, id="NEW")
    drive, requests = mock_drive(
        listing(csv, old),
        listing(csv),
        DOWNLOAD,
        listing(new),
        DOWNLOAD,
    )

    filesystem(drive).get(
        ["root/*.csv", "root/manual.txt"], str(tmp_path / "out") + "/"
    )

    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/NEW"


def test_get_after_replacing_get_file_on_the_instance_calls_it(
    mock_drive, tmp_path
):
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(TEXT_FILE),
        DOWNLOAD,
    )
    fs = filesystem(drive)
    get_file = fs.get_file
    called = []

    def recording_get_file(rpath, lpath, **kwargs):
        called.append(rpath)
        return get_file(rpath, lpath, **kwargs)

    fs.get_file = recording_get_file
    fs.get("root/source", str(tmp_path / "out"), recursive=True)

    assert called == ["root/source", "root/source/a.txt"]
    assert len(requests) == 3


def test_recursive_get_after_a_cached_folder_moved_out_looks_a_shared_file_up(
    mock_drive, tmp_path
):
    shared = dict(TEXT_FILE, parents=["Q", "P"])
    other = dict(TEXT_FILE, id="Z", parents=["P"])
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(folder("p", "P"), folder("q", "Q")),
        # Another client has moved q out of source since the first listing.
        listing(dict(folder("p", "P"), parents=["S"]), shared, other),
        listing(shared, other),
        DOWNLOAD,
    )
    fs = filesystem(drive)
    fs.ls("root/source")

    fs.get("root/source", str(tmp_path / "out"), recursive=True)

    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/A"


def test_recursive_get_after_listing_a_nameless_folder_keeps_the_sibling_id(
    mock_drive, tmp_path
):
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(dict(TEXT_FILE, id="Z"), folder("", "F")),
        listing(TEXT_FILE),
        DOWNLOAD,
    )

    filesystem(drive).get("root/source", str(tmp_path / "out"), recursive=True)

    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/Z"


def test_recursive_get_when_a_nameless_folder_moves_mid_listing_keeps_the_sibling(
    mock_drive, tmp_path
):
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(folder("r", "R"), folder("", "U"), dict(TEXT_FILE, id="Z")),
        listing(
            dict(folder("clean", "U"), parents=["R"]),
            dict(TEXT_FILE, parents=["U"]),
        ),
        DOWNLOAD,
    )
    filesystem(drive).get("root/source", str(tmp_path / "out"), recursive=True)
    assert urlsplit(requests[-1][0]).path.endswith("/files/Z")


def test_recursive_get_keeps_the_reachable_file_when_folder_paths_collide(
    mock_drive, tmp_path
):
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(folder("one/two", "SLASH"), folder("one", "ONE")),
        listing(
            dict(TEXT_FILE, id="A", parents=["SLASH"]),
            dict(folder("two", "TWO"), parents=["ONE"]),
        ),
        listing(dict(TEXT_FILE, id="FIRST")),
        DOWNLOAD,
    )
    fs = filesystem(drive)
    fs.get("root/source", str(tmp_path / "out"), recursive=True)
    assert urlsplit(requests[-1][0]).path.endswith("/files/FIRST")
    assert len(requests) == 5


def test_recursive_get_of_a_glob_after_its_match_was_replaced_downloads_the_new_file(
    mock_drive, tmp_path
):
    replaced = dict(TEXT_FILE, id="B")
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(TEXT_FILE),
        listing(replaced),
        listing(replaced),
        ({"status": "200"}, b"new"),
    )

    filesystem(drive).get(
        "root/source/*.txt", str(tmp_path / "out"), recursive=True
    )

    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/B"


@pytest.mark.parametrize(
    "destination",
    [
        "root/source/out",
        "gdrive://root/source/out",
        "root//source/out",
        PurePosixPath("root/source/out"),
        "gdrive:///source/out",
    ],
)
def test_copy_of_a_glob_after_a_listed_destination_became_a_folder_copies_into_it(
    mock_drive, destination
):
    listed = {"name": "out", "id": "O", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(TEXT_FILE, listed),
        listing(folder("out", "D")),
        response({"id": "new-1"}),
        response({"id": "new-2"}),
    )

    filesystem(drive).copy("root/source/*", destination)
    assert len(requests) == 5

    copies = [
        (urlsplit(uri).path, json.loads(body))
        for uri, method, body, *_ in requests
        if method == "POST"
    ]
    assert [path for path, _ in copies] == [
        "/drive/v3/files/A/copy",
        "/drive/v3/files/O/copy",
    ]
    assert all(body["parents"] == ["D"] for _, body in copies)


def test_recursive_get_after_middle_batch_is_incomplete_looks_all_files_up(
    mock_drive, tmp_path
):
    top = dict(TEXT_FILE, name="top.txt", id="TOP", parents=["S"])
    shared = dict(TEXT_FILE, name="mid.txt", id="MID", parents=["P", "Q"])
    other = dict(TEXT_FILE, name="mid.txt", id="Z", parents=["Q"])
    deep = dict(TEXT_FILE, name="deep.txt", id="DEEP", parents=["D"])
    deep_new = dict(deep, id="DEEP_NEW")
    top_new = dict(top, id="TOP_NEW")
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(top, folder("p", "P"), folder("q", "Q")),
        listing(shared, other, dict(folder("d", "D"), parents=["P"])),
        listing(deep),
        # Incomplete middle batch drops listed IDs for all levels and skips
        # publishing folder D in DirectoryCache.
        listing(folder("d", "D")),
        listing(deep_new),
        DOWNLOAD,
        listing(shared),
        DOWNLOAD,
        listing(shared, other),
        DOWNLOAD,
        listing(top_new),
        DOWNLOAD,
    )

    filesystem(drive).get("root/source", str(tmp_path / "out"), recursive=True)

    downloaded = [
        urlsplit(uri).path for uri, *_ in requests if "alt=media" in uri
    ]
    assert downloaded == [
        "/drive/v3/files/DEEP_NEW",
        "/drive/v3/files/MID",
        "/drive/v3/files/MID",
        "/drive/v3/files/TOP_NEW",
    ]


def test_recursive_get_with_maxdepth_skips_isdir_requests_for_listed_children(
    mock_drive, tmp_path
):
    second = dict(TEXT_FILE, name="b.txt", id="B")
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(TEXT_FILE, second, folder("sub", "SUB")),
        DOWNLOAD,
        DOWNLOAD,
    )

    filesystem(drive).get(
        "root/source", str(tmp_path / "out"), recursive=True, maxdepth=1
    )

    assert (tmp_path / "out" / "a.txt").read_bytes() == b"data"
    assert (tmp_path / "out" / "b.txt").read_bytes() == b"data"
    assert not (tmp_path / "out" / "sub").exists()
    assert len(requests) == 4


class NestedGetOnProgress(Callback):
    """Download the same path again from a chunk-progress update."""

    def __init__(self, fs, path, target):
        super().__init__()
        self.fs = fs
        self.path = path
        self.target = target
        self.ran = False

    def absolute_update(self, value):
        if not self.ran:
            self.ran = True
            self.fs.get_file(self.path, self.target)


def test_download_progress_callback_get_file_looks_up_fresh(
    mock_drive, tmp_path
):
    listed = dict(TEXT_FILE, id="OLD")
    replaced = dict(TEXT_FILE, id="NEW")
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(listed),
        ({"status": "200"}, b"old"),
        listing(replaced),
        ({"status": "200"}, b"new"),
    )
    fs = filesystem(drive)
    child = NestedGetOnProgress(
        fs, "root/source/a.txt", str(tmp_path / "fresh.txt")
    )

    class OuterCallback(Callback):
        def branched(self, path_1, path_2, **kwargs):
            return child if path_1 == "root/source/a.txt" else Callback()

    fs.get(
        "root/source",
        str(tmp_path / "out"),
        recursive=True,
        callback=OuterCallback(),
    )

    assert (tmp_path / "out" / "a.txt").read_bytes() == b"old"
    assert (tmp_path / "fresh.txt").read_bytes() == b"new"
    downloads = [
        urlsplit(uri).path for uri, *_ in requests if "alt=media" in uri
    ]
    assert downloads == ["/drive/v3/files/OLD", "/drive/v3/files/NEW"]


def test_concurrent_recursive_gets_keep_separate_listed_ids(
    mock_drive, tmp_path
):
    first_ready = Event()
    second_listed = Event()
    file_a = dict(
        TEXT_FILE,
        id="FIRST",
        size="5",
        md5Checksum=hashlib.md5(b"first").hexdigest(),
    )
    file_b = dict(
        TEXT_FILE,
        id="SECOND",
        size="6",
        md5Checksum=hashlib.md5(b"second").hexdigest(),
    )

    class BlockingDownload(Callback):
        def __init__(self, signal, wait):
            super().__init__()
            self.signal = signal
            self.wait = wait

        def branched(self, path_1, path_2, **kwargs):
            if path_1 == "root/source/a.txt":
                if self.signal is not None:
                    self.signal.set()
                if self.wait is not None:
                    self.wait.wait(timeout=5)
            return Callback()

    first_drive, first_requests = mock_drive(({"status": "200"}, b"first"))
    second_drive, second_requests = mock_drive(({"status": "200"}, b"second"))
    first_http = first_drive.auth.thread_local.http
    second_http = second_drive.auth.thread_local.http
    first_session = first_drive.auth.thread_local.session
    second_session = second_drive.auth.thread_local.session
    drive, _ = mock_drive()
    fs = filesystem(drive)
    lists = iter([[file_a], [file_b]])
    orig_query = fs._query_children

    def query_children(parents, names=(), *, fields=None):
        if names == ("source",):
            return [folder("source", "S")]
        if parents == ["S"]:
            return next(lists)
        return list(orig_query(parents, names, fields=fields))

    fs._query_children = query_children

    def run_first():
        drive.auth.thread_local.http = first_http
        drive.auth.thread_local.session = first_session
        fs.get(
            "root/source",
            str(tmp_path / "first"),
            recursive=True,
            callback=BlockingDownload(first_ready, second_listed),
        )

    def run_second():
        drive.auth.thread_local.http = second_http
        drive.auth.thread_local.session = second_session
        assert first_ready.wait(timeout=5)
        fs.get(
            "root/source",
            str(tmp_path / "second"),
            recursive=True,
            callback=BlockingDownload(second_listed, None),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_first)
        f2 = pool.submit(run_second)
        f1.result()
        f2.result()

    assert urlsplit(first_requests[-1][0]).path.endswith("/files/FIRST")
    assert urlsplit(second_requests[-1][0]).path.endswith("/files/SECOND")
    assert (tmp_path / "first" / "a.txt").read_bytes() == b"first"
    assert (tmp_path / "second" / "a.txt").read_bytes() == b"second"


def test_find_without_dirs_skips_joining_excluded_folder_paths(
    mock_drive, mocker
):
    drive, _ = mock_drive(
        listing(folder("a", "A"), folder("b", "B"), folder("c", "C"))
    )
    join = mocker.spy(posixpath, "join")

    assert filesystem(drive).find("root", maxdepth=1, withdirs=False) == []
    assert [call.args for call in join.call_args_list] == [("root", "")]


@pytest.mark.parametrize("operation", ["get", "copy"])
def test_wrapped_abstract_transfer_method_does_not_break_fallback(
    mock_drive, mocker, operation
):
    original = getattr(AbstractFileSystem, operation)
    seen = []

    def observed(self, *args, **kwargs):
        seen.append(self)
        return original(self, *args, **kwargs)

    mocker.patch.object(AbstractFileSystem, operation, observed)
    drive, _ = mock_drive()
    fs = filesystem(drive)
    getattr(fs, operation)([], [])
    assert seen == [fs]


def test_recursive_put_uploads_files_and_creates_empty_folders(
    mock_drive, tmp_path
):
    (tmp_path / "source" / "empty").mkdir(parents=True)
    (tmp_path / "source" / "a.txt").write_bytes(b"data")
    drive, requests = mock_drive(
        listing(),
        listing(),
        response({"id": "U"}),
        response({"id": "A"}),
        listing(),
        response({"id": "E"}),
    )
    filesystem(drive).put(str(tmp_path / "source"), "root/up", recursive=True)
    up, upload, empty = (r for r in requests if r[1] == "POST")
    assert json.loads(up[2])["name"] == "up"
    assert b'{"name": "a.txt", "parents": ["U"], "id": "new-2"}' in upload[2]
    assert b"data" in upload[2]
    assert json.loads(empty[2])["parents"] == ["U"]


def test_recursive_copy_puts_the_contents_of_a_folder_into_the_root(
    mock_drive,
):
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(TEXT_FILE),
        response({"mimeType": FOLDER_MIME_TYPE}),
        response({"id": "copy"}),
    )
    filesystem(drive).copy("root/source/", "root", recursive=True)
    assert len(requests) == 4
    copy = requests[-1]
    assert urlsplit(copy[0]).path == "/drive/v3/files/A/copy"
    assert json.loads(copy[2]) == {
        "id": "new-1",
        "name": "a.txt",
        "parents": ["root"],
    }


@pytest.mark.parametrize(
    ("folder_id", "file_id", "is_folder"),
    [("A", "B", True), ("B", "A", False)],
)
def test_get_file_uses_the_lower_id_when_a_file_and_a_folder_share_a_name(
    mock_drive, tmp_path, folder_id, file_id, is_folder
):
    file = {"name": "same", "id": file_id, "mimeType": "text/plain"}
    drive, _ = mock_drive(listing(folder("same", folder_id), file), DOWNLOAD)
    filesystem(drive).get_file("root/same", tmp_path / "same")
    assert (tmp_path / "same").is_dir() is is_folder


def test_partial_reads_and_peek_across_chunks():
    stream = IterStream(iter([b"abc", b"", b"de", b"fghi"]))
    assert stream.read1(0) == b""
    assert stream.readinto(bytearray()) == 0
    assert stream.read1(1) == b"a"
    assert stream.peek(5) == b"bcdef"
    buf = bytearray(2)
    assert stream.readinto1(buf) == 2
    assert buf == b"bc"
    assert stream.peek(2) == b"de"
    assert stream.read() == b"defghi"
    assert stream.read1() == b""
    assert stream.peek(4) == b""


@pytest.mark.parametrize("method", ["peek", "readline"])
def test_partial_data_survives_a_failed_chunk(method):
    first = bytearray(b"ab")
    last = bytearray(b"cd")

    def chunks():
        yield memoryview(first)
        yield memoryview(last)
        raise OSError("download failed")

    with IterStream(chunks()) as stream:
        with pytest.raises(OSError) as error:
            getattr(stream, method)(5)
        # The caller can reuse both source buffers while the traceback is alive.
        first.clear()
        last.clear()
        assert str(error.value) == "download failed"
        assert stream.read1() == b"abcd"
    with pytest.raises(ValueError, match="closed"):
        stream.read1()
    with pytest.raises(ValueError, match="closed"):
        stream.readinto(b"")


def test_readinto_releases_destination_on_download_error():
    def chunks():
        yield b"x"
        raise OSError("download failed")

    dest = bytearray(1)
    with IterStream(chunks()) as stream:
        stream.readinto(dest)
        with pytest.raises(OSError) as error:
            stream.readinto(dest)
        # Keep the download traceback alive while the caller resizes its buffer.
        dest.clear()
        assert str(error.value) == "download failed"


def test_binary_lines_cross_chunks_without_reading_ahead():
    def chunks():
        yield b"hel"
        yield b""
        yield b"lo\n\nwo"
        assert first_line_read
        yield b"rld"
        yield b"\n"
        yield b"last"

    first_line_read = False
    with IterStream(chunks()) as stream:
        assert stream.readline() == b"hello\n"
        first_line_read = True
        assert list(stream) == [b"\n", b"world\n", b"last"]
        assert stream.readline() == b""


def test_readline_limits_and_mixed_reads():
    with IterStream([b"ab", b"cd\nef\ngh", b"ij"]) as stream:
        assert stream.readline(3) == b"abc"
        assert stream.peek(2) == b"d\n"
        assert stream.readline(1) == b"d"
        assert stream.readline(5) == b"\n"
        assert stream.read1(n=1) == b"e"
        assert stream.readline(2) == b"f\n"
        assert stream.readline(None) == b"ghij"
        assert stream.readline(-5) == b""


@pytest.mark.parametrize("method", ["read", "read1", "readline", "peek"])
def test_bad_or_zero_size_does_not_fetch_a_chunk(method):
    pulled = []

    def chunks():
        pulled.append(True)
        yield b"abc\ndef"

    with IterStream(chunks()) as stream:
        read = getattr(stream, method)
        with pytest.raises(TypeError):
            read(1.5)
        assert read(0) == b""
        assert not pulled
        assert stream.read1(n=1) == b"a"
        with pytest.raises(TypeError):
            read(1.5)
        assert stream.read() == b"bc\ndef"

    with pytest.raises(ValueError, match="closed"):
        read(0)


def test_read_and_read1_accept_none():
    with IterStream([b"abc", b"def", b"ghi"]) as stream:
        assert stream.read1(n=0) == b""
        assert stream.read1(n=1) == b"a"
        assert stream.read1(n=None) == b"bc"
        assert stream.read1(None) == b"def"
        assert stream.read(None) == b"ghi"
        assert stream.read(None) == stream.read1(None) == b""

    with pytest.raises(ValueError, match="closed"):
        stream.read(None)
    with pytest.raises(ValueError, match="closed"):
        stream.read1(n=1)


def test_peek_without_a_limit_returns_only_the_current_chunk():
    with IterStream([b"abc", b"def"]) as stream:
        assert stream.peek() == b"abc"
        assert stream.read1(1) == b"a"
        assert stream.peek(0) == b""
        assert stream.peek() == stream.peek(-1) == stream.peek(-10) == b"bc"
        assert stream.read() == b"bcdef"
        assert stream.peek() == b""


def test_close_marks_stream_closed_when_on_close_fails(mocker):
    on_close = mocker.Mock(side_effect=OSError("close failed"))
    stream = IterStream([b"abcdef"], on_close=on_close)
    assert stream.read1(2) == b"ab"
    assert bytes(stream.leftover) == b"cdef"
    with pytest.raises(OSError, match="close failed"):
        stream.close()
    assert stream.closed
    assert not stream.leftover
    stream.close()
    on_close.assert_called_once_with()
    with pytest.raises(ValueError, match="closed"):
        stream.read()


def test_read_after_open_with_a_block_size_returns_one_block_of_one_response(
    mock_drive,
):
    drive, requests = mock_drive(
        ({"status": "200", "content-length": "3"}, b"xyz")
    )
    with filesystem(drive, "FileID").open("FileID", block_size=2) as stream:
        assert stream.read(5) == b"xy"
        assert stream.read() == b"z"
    assert len(requests) == 1
    assert "range" not in requests[0][3]


def test_close_after_a_partial_read_releases_the_response(mock_drive):
    drive, _ = mock_drive(({"status": "200", "content-length": "3"}, b"xyz"))
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    with filesystem(drive, "FileID").open("FileID", block_size=1) as stream:
        assert stream.read(1) == b"x"
        assert not adapter.bodies[0].closed
    assert adapter.bodies[0].closed


@pytest.mark.parametrize("mode", ["wb", "wt"])
def test_flush_then_write_uploads_once_on_close(mock_drive, monkeypatch, mode):
    drive, _ = mock_drive()
    fs = filesystem(drive)
    monkeypatch.setattr(fs, "blocksize", 5)
    rollover_positions = []
    rollover = tempfile.SpooledTemporaryFile.rollover

    def record_rollover(spool):
        rollover_positions.append(spool.tell())
        return rollover(spool)

    monkeypatch.setattr(
        tempfile.SpooledTemporaryFile, "rollover", record_rollover
    )
    uploads = []

    def upload(body, path):
        uploads.append((path, body.read()))

    monkeypatch.setattr(fs, "upload_fobj", upload)
    with fs.open("root/file", mode) as writer:
        value = b"abc" if mode == "wb" else "abc"
        written = writer.write(value)
        assert written == 3
        writer.flush()
        assert not writer.closed
        assert not uploads
        assert not rollover_positions
        written = writer.write(value)
        assert written == 3
    assert rollover_positions == [3]
    writer.close()
    assert uploads == [("root/file", b"abcabc")]


def test_failed_close_releases_spool_and_propagates_error(
    mock_drive, monkeypatch
):
    drive, _ = mock_drive()
    fs = filesystem(drive)
    monkeypatch.setattr(fs, "blocksize", 2)
    attempts = []

    def fail(body, path):
        attempts.append(body)
        assert body.read() == b"data"
        raise OSError("upload failed")

    monkeypatch.setattr(fs, "upload_fobj", fail)
    writer = fs.open("root/file", "wb")
    writer.write(b"data")
    with pytest.raises(OSError, match="upload failed"):
        writer.close()
    assert writer.closed
    writer.close()
    (body,) = attempts
    assert body.closed


def test_large_write_after_close_does_not_open_a_tempfile(mock_drive, mocker):
    drive, _ = mock_drive()
    fs = filesystem(drive)
    mocker.patch.object(fs, "blocksize", 2)
    mocker.patch.object(fs, "upload_fobj")
    backing_file = mocker.spy(tempfile, "TemporaryFile")
    with fs.open("root/file", "wb") as writer:
        writer.write(b"x")
    with pytest.raises(ValueError, match="closed"):
        writer.write(b"too large")
    backing_file.assert_not_called()


def test_makedirs_creates_empty_drive_folders(mock_drive):
    drive, requests = mock_drive(
        response({"driveId": "shared", "mimeType": FOLDER_MIME_TYPE}),
        response({"files": []}),
        response({"id": "A"}),
        response({"files": []}),
        response({"id": "B"}),
    )
    fs = filesystem(drive, "shared")
    fs.makedirs("gdrive://shared/parent/leaf")
    assert [r[1] for r in requests] == ["GET", "GET", "POST", "GET", "POST"]
    cold_requests = len(requests)
    assert fs.exists("shared/parent/leaf")
    fs.makedirs("shared/parent/leaf", exist_ok=True)
    with pytest.raises(FileExistsError):
        fs.makedirs("shared/parent/leaf")
    with pytest.raises(FileExistsError) as error:
        fs.mkdir("shared/parent/leaf")
    assert error.value.errno == errno.EEXIST
    assert error.value.filename == "shared/parent/leaf"
    assert len(requests) == cold_requests
    assert [json.loads(req[2]) for req in requests if req[1] == "POST"] == [
        {
            "id": "new-1",
            "name": "parent",
            "parents": ["shared"],
            "mimeType": FOLDER_MIME_TYPE,
        },
        {
            "id": "new-2",
            "name": "leaf",
            "parents": ["A"],
            "mimeType": FOLDER_MIME_TYPE,
        },
    ]


@pytest.mark.parametrize(
    "path,replies",
    [("root", []), ("root/dir", [listing(folder("dir", "D"))])],
)
def test_mkdir_reports_the_existing_path(mock_drive, path, replies):
    drive, _ = mock_drive(*replies)
    with pytest.raises(FileExistsError) as error:
        filesystem(drive).mkdir(path)
    assert error.value.errno == errno.EEXIST
    assert error.value.strerror == os.strerror(errno.EEXIST)
    assert error.value.filename == path


def test_mkdir_without_missing_parents(mock_drive):
    drive, requests = mock_drive(response({"files": []}))
    with pytest.raises(FileNotFoundError):
        filesystem(drive).mkdir("root/missing/leaf", create_parents=False)
    assert [req[1] for req in requests] == ["GET"]


def test_mkdir_in_existing_parent(mock_drive):
    drive, requests = mock_drive(
        listing(folder("parent", "P")), listing(), response({"id": "leaf"})
    )
    fs = filesystem(drive)
    assert fs.exists("root/parent")
    before = len(requests)
    fs.mkdir("root/parent/leaf", create_parents=False)
    lookup, create = requests[before:]
    assert "'P' in parents" in query(lookup)["q"][0]
    assert create[1] == "POST" and json.loads(create[2])["parents"] == ["P"]
    before = len(requests)
    fs.makedirs("root/parent/leaf", exist_ok=True)
    assert len(requests) == before


@pytest.mark.parametrize(
    "path,expected",
    [("root/blob", FileExistsError), ("root/blob/sub", NotADirectoryError)],
)
def test_makedirs_rejects_file(mock_drive, path, expected):
    drive, requests = mock_drive(
        response(
            {"files": [{"name": "blob", "id": "F", "mimeType": "text/plain"}]}
        )
    )
    with pytest.raises(expected):
        filesystem(drive).makedirs(path, exist_ok=True)
    assert [req[1] for req in requests] == ["GET"]


def test_explicit_bare_folder_check_refreshes_trash_status(mock_drive):
    root = {"driveId": "shared", "mimeType": FOLDER_MIME_TYPE}
    drive, requests = mock_drive(
        response(root), listing(), response(dict(root, trashed=True))
    )
    fs = filesystem(drive, "FolderID")
    fs.makedirs("FolderID", exist_ok=True)
    assert fs.ls("FolderID") == []
    with pytest.raises(FileNotFoundError):
        fs.makedirs("FolderID", exist_ok=True)
    first, children, fresh = requests
    assert first[:2] == fresh[:2]
    assert query(children)["driveId"] == ["shared"]


@pytest.mark.parametrize("operation", ["upload", "copy"])
def test_file_blocking_write_parent_is_not_a_directory(mock_drive, operation):
    from io import BytesIO

    file = {"id": "F", "name": "block", "mimeType": "text/plain"}
    source = [listing(dict(file, name="src"))] if operation == "copy" else []
    drive, requests = mock_drive(*source, listing(file))
    fs = filesystem(drive)
    with pytest.raises(NotADirectoryError, match="block"):
        if operation == "copy":
            fs.cp_file("root/src", "root/block/out")
        else:
            fs.upload_fobj(BytesIO(b"data"), "root/block/out")
    assert [r[1] for r in requests] == ["GET"] * (1 + len(source))


def test_invalidating_root_during_stat_discards_its_result(mock_drive):
    def invalidate(request):
        fs.invalidate_cache("FolderID")

    root = {"mimeType": FOLDER_MIME_TYPE}
    drive, _ = mock_drive(
        response(root),
        response(dict(root, trashed=True)),
        on_request=invalidate,
    )
    fs = filesystem(drive, "FolderID")
    fs.makedirs("FolderID", exist_ok=True)
    with pytest.raises(FileNotFoundError):
        fs.makedirs("FolderID", exist_ok=True)


@pytest.mark.parametrize("operation", ["makedirs", "exists"])
@pytest.mark.parametrize(
    "missing",
    [
        response({"mimeType": FOLDER_MIME_TYPE, "trashed": True}),
        error_response(404, "notFound"),
    ],
    ids=["trashed", "deleted"],
)
def test_missing_mount_discards_cached_children(
    mock_drive, operation, missing
):
    drive, requests = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(folder("sub", "S")),
        missing,
        missing,
    )
    fs = filesystem(drive, "FolderID")
    fs.makedirs("FolderID/sub", exist_ok=True)
    fs.makedirs("FolderID/sub", exist_ok=True)
    assert len(requests) == 2
    if operation == "exists":
        assert not fs.exists("FolderID")
    else:
        with pytest.raises(FileNotFoundError):
            fs.makedirs("FolderID", exist_ok=True)
    with pytest.raises(FileNotFoundError):
        fs.makedirs("FolderID/sub", exist_ok=True)
    assert len(requests) == 4
    assert all("q" not in query(req) for req in requests[2:])


@pytest.mark.parametrize("trash_only", [True, False], ids=["trash", "delete"])
def test_rm_of_a_folder_with_an_item_this_account_cannot_remove_removes_nothing(
    mock_drive, trash_only
):
    capability = "canTrash" if trash_only else "canDelete"
    sub = dict(
        folder("sub", "S"), parents=["D"], capabilities={capability: True}
    )
    theirs = {
        "id": "T",
        "name": "theirs.txt",
        "mimeType": "text/plain",
        "parents": ["S"],
        "capabilities": {capability: False},
    }
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        response({"capabilities": {capability: True}}),
        listing(sub),
        response({"files": [theirs], "nextPageToken": "more"}),
    )
    fs = filesystem(drive, trash_only=trash_only)
    with pytest.raises(PermissionError, match="root/dir/sub/theirs.txt"):
        fs.rm("root/dir", recursive=True)
    assert [r[1] for r in requests] == ["GET"] * 4
    # Deleting for good also deletes what is already in the trash.
    child_queries = [query(r)["q"][0] for r in requests[2:]]
    assert ["trashed=false" in q for q in child_queries] == [trash_only] * 2


def test_rm_checks_every_folder_before_removing_the_first_file(mock_drive):
    drive, requests = mock_drive(
        listing({"id": "A", "name": "a", "mimeType": "text/plain"}),
        listing(folder("b", "B")),
        response({"capabilities": {"canTrash": False}}),
    )
    with pytest.raises(PermissionError):
        filesystem(drive).rm(["root/a", "root/b"], recursive=True)
    assert [request[1] for request in requests] == ["GET"] * 3


def test_rm_file_refuses_two_folders_with_the_same_name(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dup", "A"), folder("dup", "B"))
    )
    with pytest.raises(FileExistsError):
        filesystem(drive).rm_file("root/dup")
    assert [request[1] for request in requests] == ["GET"]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (
            response({"files": [{"id": "child"}], "incompleteSearch": True}),
            OSError,
        ),
        (error_response(403, "insufficientFilePermissions"), ApiRequestError),
    ],
)
def test_bounded_rm_propagates_folder_listing_errors(mock_drive, reply, error):
    drive, requests = mock_drive(listing(folder("dir", "D")), listing(), reply)
    with pytest.raises(error) as exc:
        filesystem(drive).rm("root/dir", recursive=True, maxdepth=1)
    if error is OSError:
        assert exc.value.errno == errno.EIO
    assert all(method == "GET" for _, method, *_ in requests)


def test_bounded_rm_propagates_enotempty_from_the_delete_request(mock_drive):
    def fail_delete(request):
        if request[1] == "PATCH":
            raise OSError(errno.ENOTEMPTY, "delete failed")

    metadata = response({"mimeType": FOLDER_MIME_TYPE, "parents": ["root"]})
    drive, _ = mock_drive(
        metadata, listing(), metadata, listing(), on_request=fail_delete
    )
    fs = filesystem(drive, "FolderID")
    with pytest.raises(OSError, match="delete failed"):
        fs.rm("FolderID", recursive=True, maxdepth=1)


def test_rm_of_a_folder_this_account_cannot_trash_lists_nothing(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        response({"capabilities": {"canTrash": False}}),
    )
    with pytest.raises(PermissionError, match="moved to the trash"):
        filesystem(drive).rm("root/dir", recursive=True)
    assert [r[1] for r in requests] == ["GET", "GET"]


@pytest.mark.parametrize("root", ["root", "appDataFolder"])
def test_rm_of_a_drive_root_raises_before_any_request(mock_drive, root):
    drive, requests = mock_drive()
    fs = filesystem(drive, root)
    with pytest.raises(PermissionError, match="Drive root"):
        fs.rm(root, recursive=True)
    with pytest.raises(PermissionError, match="Drive root"):
        fs.rm(root, recursive=True, maxdepth=1)
    with pytest.raises(PermissionError, match="Drive root"):
        fs.rm([f"{root}/x", root], recursive=True)
    with pytest.raises(PermissionError, match="Drive root"):
        fs.rm(root)
    with pytest.raises(PermissionError, match="Drive root"):
        fs.rm(PurePosixPath(root), recursive=True)
    with pytest.raises(PermissionError, match="Drive root"):
        fs.rm_file(root)
    assert requests == []


def test_rm_of_a_glob_that_matches_the_root_removes_nothing(mock_drive):
    file = {"id": "F", "name": "f", "mimeType": "text/plain"}
    drive, requests = mock_drive(*[listing(file)] * 4)
    with pytest.raises(PermissionError, match="Drive root"):
        filesystem(drive).rm("root/**", recursive=True, maxdepth=1)
    assert {r[1] for r in requests} == {"GET"}


@pytest.mark.parametrize(
    "expanded", [["root/note", "root"], ["gdrive://root", "root/note"]]
)
def test_rm_refuses_root_in_custom_expansion(
    mock_drive, monkeypatch, expanded
):
    drive, requests = mock_drive()
    fs = filesystem(drive)
    monkeypatch.setattr(fs, "expand_path", lambda *args, **kwargs: expanded)
    with pytest.raises(PermissionError, match="Drive root"):
        fs.rm("root/**", recursive=True, maxdepth=1)
    assert requests == []


@pytest.mark.parametrize(
    ("metadata", "alias"),
    [
        ({"driveId": "RootID"}, None),
        ({"spaces": ["drive"]}, "root"),
        ({"spaces": ["appDataFolder"]}, "appDataFolder"),
    ],
    ids=["shared-drive", "my-drive", "app-data"],
)
@pytest.mark.parametrize(
    "remove",
    [
        lambda fs: fs.rm_file("RootID"),
        lambda fs: fs.rm("RootID", recursive=True),
        lambda fs: fs.rm("RootID", recursive=True, maxdepth=1),
        lambda fs: fs.rmdir("RootID"),
    ],
    ids=["rm_file", "recursive", "bounded", "rmdir"],
)
def test_removal_of_a_drive_root_id_raises_after_reading_only_metadata(
    mock_drive, remove, metadata, alias
):
    drive, requests = mock_drive(
        response(dict(metadata, mimeType=FOLDER_MIME_TYPE)),
        response({"id": "RootID"}),
    )
    with pytest.raises(PermissionError, match="Drive root"):
        remove(filesystem(drive, "RootID"))
    assert [name for _, name in sent(requests)] == [
        "RootID",
        *([alias] if alias else []),
    ]


@pytest.mark.parametrize(
    "granted",
    [None, ["https://www.googleapis.com/auth/drive.file"]],
    ids=["unknown", "per-file"],
)
def test_rm_recursive_without_access_to_list_everything_removes_nothing(
    mock_drive, granted
):
    credentials = Credentials(
        "token",
        scopes=["https://www.googleapis.com/auth/drive"],
        granted_scopes=granted,
    )
    drive, requests = mock_drive(
        listing(folder("dir", "D")), credentials=credentials
    )
    with pytest.raises(PermissionError) as error:
        filesystem(drive).rm("root/dir", recursive=True)
    assert error.value.errno == errno.EACCES
    assert [r[1] for r in requests] == ["GET"]


@pytest.mark.parametrize(
    ("replies", "remove"),
    [
        (
            [listing({"id": "F", "name": "f", "mimeType": "text/plain"})],
            lambda fs: fs.rm_file("root/f"),
        ),
        (
            [
                listing(folder("f", "D")),
                response({"capabilities": {"canTrash": True}}),
                listing(),
            ],
            lambda fs: fs.rm("root/f", recursive=True),
        ),
    ],
    ids=["file", "folder"],
)
def test_rm_of_an_item_another_client_removed_raises_file_not_found(
    mock_drive, replies, remove
):
    drive, requests = mock_drive(
        *replies, error_response(404, "notFound"), listing()
    )
    fs = filesystem(drive)
    with pytest.raises(FileNotFoundError):
        remove(fs)
    assert not fs.exists("root/f")
    assert "name='f'" in query(requests[-1])["q"][0]


def test_exists_rechecks_a_trashed_mount_before_using_a_cached_folder(
    mock_drive,
):
    drive, requests = mock_drive(
        listing(folder("mount", "M")),
        listing(folder("other", "O")),
        response({"capabilities": {"canTrash": True}}),
        listing(dict(folder("other", "O"), capabilities={"canTrash": True})),
        listing(),
        response({"trashed": True}),
        listing(),
    )
    fs = filesystem(drive, "root/mount")
    assert fs.exists("root/other")
    fs.rm("root/mount", recursive=True)
    assert not fs.exists("root/other")
    assert "name='mount'" in query(requests[-1])["q"][0]


def test_makedirs_after_trashing_and_restoring_the_mount(mock_drive):
    root = {"mimeType": FOLDER_MIME_TYPE, "parents": ["parent"]}
    drive, requests = mock_drive(
        response(root),
        response(root),  # rm_file refreshes the mount before removing it.
        listing(),  # The folder is empty.
        response({"trashed": True}),
        response(dict(root, trashed=True)),
        response(root),
    )
    fs = filesystem(drive, "FolderID", trash_only=True)
    fs.makedirs("FolderID", exist_ok=True)
    fs.rm_file("FolderID")
    assert [r[1] for r in requests] == ["GET", "GET", "GET", "PATCH"]
    assert query(requests[2])["q"] == [
        "'FolderID' in parents and trashed=false"
    ]
    with pytest.raises(FileNotFoundError):
        fs.makedirs("FolderID", exist_ok=True)
    fs.makedirs("FolderID", exist_ok=True)


@pytest.mark.parametrize(
    "failure, error, code",
    [
        (response({"mimeType": "text/plain"}), FileExistsError, errno.EEXIST),
        (error_response(404, "notFound"), FileNotFoundError, errno.ENOENT),
    ],
)
def test_makedirs_rejects_invalid_mount_id(mock_drive, failure, error, code):
    drive, _ = mock_drive(failure)
    with pytest.raises(error) as caught:
        filesystem(drive, "FolderID").makedirs("FolderID", exist_ok=True)
    assert caught.value.errno == code
    assert caught.value.filename == "FolderID"


@pytest.mark.parametrize(
    "metadata,error",
    [
        ({"mimeType": "text/plain"}, NotADirectoryError),
        ({"mimeType": FOLDER_MIME_TYPE, "trashed": True}, FileNotFoundError),
    ],
)
def test_makedirs_rejects_invalid_parent_id_before_creation(
    mock_drive, metadata, error
):
    drive, requests = mock_drive(
        response(metadata), listing(), response({"id": "sub"})
    )
    with pytest.raises(error):
        filesystem(drive, "DriveID").makedirs("DriveID/sub")
    assert [request[1] for request in requests] == ["GET"]


def test_mkdir_reuses_mount_metadata_for_sibling_directories(mock_drive):
    drive, requests = mock_drive(
        response({"driveId": "shared", "mimeType": FOLDER_MIME_TYPE}),
        listing(),
        listing(),
        response({"id": "A"}),
        listing(),
        response({"id": "B"}),
    )
    fs = filesystem(drive, "FolderID")
    # DVC lists the mount, then creates each missing prefix in turn.
    assert fs.ls("FolderID") == []
    assert sent(requests) == [("GET", "FolderID"), ("GET", "files")]
    requests.clear()

    fs.makedirs("FolderID/ab", exist_ok=True)
    fs.mkdir("FolderID/cd")
    assert sent(requests) == [("GET", "files"), ("POST", "files")] * 2


@pytest.mark.parametrize("path", [None, "FolderID"])
def test_makedirs_rechecks_the_mount_after_invalidation(mock_drive, path):
    root = {"mimeType": FOLDER_MIME_TYPE}
    drive, requests = mock_drive(
        response(root), response(dict(root, trashed=True))
    )
    fs = filesystem(drive, "FolderID")
    fs.makedirs("FolderID", exist_ok=True)
    fs.invalidate_cache(path)
    with pytest.raises(FileNotFoundError):
        fs.makedirs("FolderID/sub")
    assert [request[1] for request in requests] == ["GET", "GET"]


def test_makedirs_bare_root_is_independent_of_named_mount(mock_drive):
    drive, requests = mock_drive(response({"mimeType": FOLDER_MIME_TYPE}))
    filesystem(drive, "FolderID/missing").makedirs("FolderID", exist_ok=True)
    (stat,) = requests
    assert "q" not in query(stat)


def test_makedirs_starts_at_cached_mount(mock_drive):
    drive, requests = mock_drive(
        response({"driveId": "shared", "mimeType": FOLDER_MIME_TYPE}),
        listing(folder("a", "a")),
        listing(folder("b", "b")),
        listing(),
        response({"id": "new"}),
    )
    fs = filesystem(drive, "FolderID/a/b")
    fs.makedirs("FolderID/a/b/new")
    fs.makedirs("FolderID/a/b/new", exist_ok=True)
    assert [query(req)["q"][0] for req in requests if "q" in query(req)] == [
        "('FolderID' in parents) and trashed=false and name='a'",
        "('a' in parents) and trashed=false and name='b'",
        "('b' in parents) and trashed=false and name='new'",
    ]


def test_makedirs_uses_the_matching_folder_during_invalidation(mock_drive):
    def invalidate(request):
        if "name='sub'" in query(request).get("q", [""])[0]:
            fs.invalidate_cache("root/sub")

    drive, requests = mock_drive(
        listing(
            {"name": "sub", "id": "file", "mimeType": "text/plain"},
            folder("Sub", "wrong-case"),
            folder("sub", "folder"),
        ),
        listing(),
        response({"id": "leaf"}),
        listing(),
        on_request=invalidate,
    )
    fs = filesystem(drive)
    fs.makedirs("root/sub/leaf")
    (create,) = [r for r in requests if r[1] == "POST"]
    assert json.loads(create[2])["parents"] == ["folder"]
    assert not fs.exists("root/sub/leaf")


def test_makedirs_rejects_file_at_nested_mount(mock_drive):
    blob = response(
        {"files": [{"name": "blob", "id": "F", "mimeType": "text/plain"}]}
    )
    drive, requests = mock_drive(blob)
    fs = filesystem(drive, "root/blob")
    with pytest.raises(NotADirectoryError):
        fs.makedirs("root/blob/child")
    (lookup,) = requests
    assert "name='blob'" in query(lookup)["q"][0]


NOTE = {
    "name": "note",
    "id": "A",
    "mimeType": "text/plain",
    "size": str(len(DOWNLOAD[1])),
    "md5Checksum": hashlib.md5(DOWNLOAD[1]).hexdigest(),
}


@pytest.mark.parametrize("acknowledge_abuse", [False, True])
@pytest.mark.parametrize("operation", ["open", "get_file", "cat_file_range"])
def test_filesystem_reads_pass_acknowledge_abuse(
    mock_drive, tmp_path, acknowledge_abuse, operation
):
    body = (
        ({"status": "206", "content-range": "bytes 1-2/4"}, b"at")
        if operation == "cat_file_range"
        else DOWNLOAD
    )
    drive, requests = mock_drive(listing(NOTE), body)
    fs = filesystem(drive, acknowledge_abuse=acknowledge_abuse)
    if operation == "open":
        with fs.open("root/note", "rb") as stream:
            assert stream.read() == DOWNLOAD[1]
    elif operation == "get_file":
        dest = tmp_path / "note"
        fs.get_file("root/note", dest)
        assert dest.read_bytes() == DOWNLOAD[1]
    else:
        assert fs.cat_file("root/note", start=1, end=3) == b"at"
        assert requests[-1][3]["Range"] == "bytes=1-2"
    assert query(requests[-1])["acknowledgeAbuse"] == [
        "true" if acknowledge_abuse else "false"
    ]


def test_mkdir_propagates_conflict_without_retrying(mock_drive, mocker):
    sleep = mocker.patch("time.sleep")
    drive, requests = mock_drive(listing(), error_response(409, "conflict"))
    with pytest.raises(ApiRequestError) as caught:
        filesystem(drive).mkdir("root/dir")
    assert caught.value.GetField("reason") == "conflict"
    assert [r[1] for r in requests] == ["GET", "POST"]
    sleep.assert_not_called()


def _app_data_root(mount):
    if mount == "appDataFolder":
        return []
    return [
        response({"mimeType": FOLDER_MIME_TYPE, "spaces": ["appDataFolder"]})
    ]


def _assert_app_data_listings(requests, expected_count):
    listings = [
        query(r)
        for r in requests
        if r[1] == "GET" and urlsplit(r[0]).path.endswith("/files")
    ]
    assert len(listings) == expected_count
    for params in listings:
        assert params["spaces"] == ["appDataFolder"]
        assert params["corpora"] == ["user"]
        assert "driveId" not in params


@pytest.mark.parametrize("mount", ["appDataFolder", "AppSubID"])
def test_app_data_folder_write_updates_the_returned_id(mock_drive, mount):
    parent_id = "canonical-app-data" if mount == "appDataFolder" else mount
    uploaded = {
        "id": "uploaded-id",
        "name": "state.json",
        "mimeType": "application/json",
        "parents": [parent_id],
    }
    drive, requests = mock_drive(
        *_app_data_root(mount),
        response(uploaded),
        response(uploaded),
    )
    fs = filesystem(drive, mount)
    fs.pipe_file(f"{mount}/state.json", b'{"v": 1}')
    fs.pipe_file(f"{mount}/state.json", b'{"v": 2}')

    assert [r[1] for r in requests] == (
        ["POST", "PATCH"]
        if mount == "appDataFolder"
        else ["GET", "POST", "PATCH"]
    )
    create, update = requests[-2:]
    assert f'"parents": ["{mount}"]'.encode() in create[2]
    assert urlsplit(update[0]).path == "/upload/drive/v3/files/uploaded-id"


@pytest.mark.parametrize("mount", ["appDataFolder", "AppSubID"])
def test_app_data_folder_ls_and_cp_file(mock_drive, mount):
    source = dict(NOTE, name="src.txt", parents=[mount])
    drive, requests = mock_drive(
        *_app_data_root(mount),
        listing(source),
        listing(source),
        response({"id": "uploaded-id", "mimeType": "text/plain"}),
    )
    fs = filesystem(drive, mount)
    assert fs.ls(mount) == [f"{mount}/src.txt"]
    fs.cp_file(f"{mount}/src.txt", f"{mount}/dst.txt")

    _assert_app_data_listings(requests, 2)
    copy = requests[-1]
    assert copy[1] == "POST"
    assert urlsplit(copy[0]).path == "/drive/v3/files/A/copy"
    metadata = json.loads(copy[2])
    assert metadata["name"] == "dst.txt"
    assert metadata["parents"] == [mount]


@pytest.mark.parametrize("mount", ["appDataFolder", "AppSubID"])
def test_app_data_folder_mv_and_rm_file(mock_drive, mount):
    old = {
        "id": "F1",
        "name": "old.txt",
        "mimeType": "text/plain",
        "parents": [mount],
    }
    renamed = dict(old, name="new.txt")
    empty = dict(folder("empty", "E1"), parents=[mount])
    creds = Credentials(
        "test-token",
        granted_scopes=["https://www.googleapis.com/auth/drive.appdata"],
    )
    drive, requests = mock_drive(
        *_app_data_root(mount),
        listing(),
        listing(old),
        response(renamed),
        listing(renamed),
        response({"trashed": True}),
        listing(empty),
        listing(),
        response({"trashed": True}),
        credentials=creds,
    )
    fs = filesystem(drive, mount)
    fs.mv(f"{mount}/old.txt", f"{mount}/new.txt")
    fs.rm_file(f"{mount}/new.txt")
    fs.rm_file(f"{mount}/empty")

    _assert_app_data_listings(requests, 5)
    patches = [
        (urlsplit(r[0]).path, json.loads(r[2]))
        for r in requests
        if r[1] == "PATCH"
    ]
    assert patches == [
        ("/drive/v3/files/F1", {"name": "new.txt"}),
        ("/drive/v3/files/F1", {"trashed": True}),
        ("/drive/v3/files/E1", {"trashed": True}),
    ]


@pytest.mark.parametrize("mount", ["appDataFolder", "AppSubID"])
def test_app_data_folder_rm_empty_folder_requires_appdata_scope(
    mock_drive, mount
):
    empty = dict(folder("empty", "E1"), parents=[mount])
    drive, requests = mock_drive(
        *_app_data_root(mount), listing(empty), listing()
    )
    fs = filesystem(drive, mount)
    with pytest.raises(PermissionError, match="OAuth scopes"):
        fs.rm_file(f"{mount}/empty")
    assert all(r[1] == "GET" for r in requests)


def test_mv_accepts_recursive_as_its_third_positional_argument(mock_drive):
    drive, requests = mock_drive(listing(), listing(NOTE), response(NOTE))
    filesystem(drive).mv("root/note", "root/renamed", True)
    rename = requests[-1]
    assert rename[1] == "PATCH"
    assert json.loads(rename[2]) == {"name": "renamed"}


def test_mv_with_a_depth_as_its_third_positional_argument_is_rejected(
    mock_drive,
):
    drive, requests = mock_drive()
    with pytest.raises(NotImplementedError, match="Max depth"):
        filesystem(drive).mv("root/folder", "root/renamed", 2)
    assert not requests


@pytest.mark.parametrize("mode", ["ab", "r+b", "xb"])
def test_open_in_an_unsupported_mode_raises_value_error(mock_drive, mode):
    drive, requests = mock_drive()
    with pytest.raises(ValueError, match="'rb' or 'wb'"):
        filesystem(drive).open("root/note", mode)
    assert not requests


def test_ls_of_a_trashed_file_id_invalidates_it_for_the_next_download(
    mock_drive, tmp_path
):
    trashed = response(dict(NOTE, trashed=True))
    drive, requests = mock_drive(response(NOTE), DOWNLOAD, trashed, trashed)
    fs = filesystem(drive, NOTE["id"])
    fs.get_file(NOTE["id"], tmp_path / "first")
    assert (tmp_path / "first").read_bytes() == DOWNLOAD[1]

    with pytest.raises(FileNotFoundError):
        fs.ls(NOTE["id"])
    with pytest.raises(FileNotFoundError):
        fs.get_file(NOTE["id"], tmp_path / "second")
    assert not (tmp_path / "second").exists()
    assert [query(r)["alt"] for r in requests] == [
        ["json"],
        ["media"],
        ["json"],
        ["json"],
    ]


@pytest.mark.parametrize("path", ["MissingID", "MissingID/sub"])
def test_ls_of_a_missing_bare_id_asks_drive_once(mock_drive, path):
    drive, requests = mock_drive(error_response(404, "notFound"))
    with pytest.raises(PermissionError) as error:
        filesystem(drive, "MissingID").ls(path)
    assert error.value.errno == errno.EACCES
    assert error.value.filename == "MissingID"
    assert len(requests) == 1


def test_ls_reports_the_missing_mount_as_the_filename(mock_drive):
    drive, _ = mock_drive(listing())
    with pytest.raises(FileNotFoundError) as error:
        filesystem(drive, "root/missing").ls("root/missing")
    assert error.value.errno == errno.ENOENT
    assert error.value.filename == "root/missing"


def note_of(content):
    """A listing of the note with the size and MD5 of these bytes."""
    md5 = hashlib.md5(content).hexdigest()
    return listing(dict(NOTE, size=str(len(content)), md5Checksum=md5))


def fail_requests(numbers, failure):
    attempts = []

    def on_request(request):
        attempts.append(request)
        if len(attempts) in numbers:
            raise failure

    return attempts, on_request


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("The read operation timed out"),
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        IncompleteRead(b"partial", 50),
        ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
        ServerNotFoundError("Unable to find the server"),
        TransportError("Unable to reach the token endpoint"),
    ],
    ids=lambda failure: type(failure).__name__,
)
def test_info_repeats_a_request_that_lost_its_connection(
    mock_drive, mocker, failure
):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests({1}, failure)
    drive, _ = mock_drive(listing(NOTE), on_request=on_request)
    assert filesystem(drive).info("root/note")["size"] == len(DOWNLOAD[1])
    assert len(attempts) == 2


@pytest.mark.parametrize("timed_out", [1, 2], ids=["lookup", "download"])
def test_get_file_repeats_a_read_that_timed_out(
    mock_drive, mocker, tmp_path, timed_out
):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        {timed_out}, TimeoutError("The read operation timed out")
    )
    drive, _ = mock_drive(note_of(b"data"), DOWNLOAD, on_request=on_request)
    filesystem(drive).get_file("root/note", tmp_path / "note")
    assert (tmp_path / "note").read_bytes() == b"data"
    assert len(attempts) == 3


CA_BUNDLE_VARIABLES = [
    "HTTPLIB2_CA_CERTS",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
]


@pytest.fixture
def ca_environment(monkeypatch):
    for name in CA_BUNDLE_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@contextmanager
def pydrive2_session(drive):
    """Use the fixture responses for both downloads and token refreshes."""
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    del drive.auth.thread_local.session
    with drive.auth._download_session() as session:
        session.mount("https://", adapter)
        session._refresh_session.mount("https://", adapter)
        yield adapter


@pytest.mark.parametrize(
    "names",
    [
        ["HTTPLIB2_CA_CERTS"],
        ["REQUESTS_CA_BUNDLE"],
        ["CURL_CA_BUNDLE"],
        ["HTTPLIB2_CA_CERTS", "REQUESTS_CA_BUNDLE"],
        ["REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"],
    ],
    ids="+".join,
)
def test_get_file_after_setting_ca_bundles_checks_both_libraries_with_the_first(
    mock_drive, ca_environment, tmp_path, names
):
    for name in names:
        shutil.copyfile(certifi.where(), tmp_path / f"{name}.pem")
        ca_environment.setenv(name, str(tmp_path / f"{name}.pem"))
    first = str(tmp_path / f"{names[0]}.pem")
    drive, _ = mock_drive(note_of(b"data"), DOWNLOAD)
    with pydrive2_session(drive) as adapter:
        filesystem(drive).get_file("root/note", tmp_path / "note")
    assert drive.auth.Get_Http_Object().http.ca_certs == first
    assert adapter.verified == [first]


def test_get_file_after_setting_a_ca_directory_checks_only_requests_with_it(
    mock_drive, ca_environment, tmp_path
):
    ca_environment.setenv("REQUESTS_CA_BUNDLE", str(tmp_path))
    drive, _ = mock_drive(note_of(b"data"), DOWNLOAD)
    with pydrive2_session(drive) as adapter:
        filesystem(drive).get_file("root/note", tmp_path / "note")
    assert drive.auth.Get_Http_Object().http.ca_certs is None
    assert adapter.verified == [str(tmp_path)]


class TokenHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["content-length"]))
        self.answer(b'{"access_token": "fresh", "expires_in": 3600}')

    def do_GET(self):
        self.answer(b"data")

    def answer(self, body):
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def tls_server(tmp_path):
    """An HTTPS server on 127.0.0.1 and a PEM file with its certificate."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                key.public_key()
            ),
            False,
        )
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "server.pem"
    pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file = tmp_path / "server.key"
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(pem, key_file)
    server = ThreadingHTTPServer(("127.0.0.1", 0), TokenHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{server.server_port}", str(pem)
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("timeout", [7, None])
def test_download_session_refresh_uses_http_timeout_and_wraps_errors(
    mocker, timeout
):
    auth = GoogleAuth(settings_file=None, http_timeout=timeout)
    auth.credentials = Credentials(
        None,
        refresh_token="refresh",
        token_uri="https://example.invalid/token",
        client_id="client",
        client_secret="secret",
    )
    bad_grant = RequestsResponse()
    bad_grant.status_code = 400
    bad_grant.headers["content-type"] = "application/json"
    bad_grant.raw = io.BytesIO(
        b'{"error":"invalid_grant","access_token":"secret"}'
    )
    with auth._download_session() as session:
        send = mocker.patch.object(
            session._refresh_session, "request", return_value=bad_grant
        )
        mocker.patch.object(
            session,
            "send",
            side_effect=AssertionError("Unexpected download request"),
        )
        with pytest.raises(RefreshError, match="invalid_grant") as caught:
            session.get("https://example.invalid/file", timeout=timeout)
        assert "secret" not in str(caught.value)
        send.assert_called_once()
        method, url = send.call_args.args[:2]
        assert (method, url) == ("POST", "https://example.invalid/token")
        assert send.call_args.kwargs["timeout"] == timeout


def test_streaming_download_refreshes_and_retries_on_401(mock_drive):
    credentials = Credentials(
        "stale",
        refresh_token="refresh",
        token_uri="https://example.invalid/token",
        client_id="client",
        client_secret="secret",
    )
    drive, requests = mock_drive(
        error_response(401, "authError"),
        response({"access_token": "fresh", "expires_in": 3600}),
        DOWNLOAD,
        credentials=credentials,
    )
    fs = filesystem(drive, "note-id")
    with pydrive2_session(drive), fs.open("note-id", block_size=2) as stream:
        assert stream.read() == DOWNLOAD[1]

    first, refresh, retry = requests
    assert first[:2] == retry[:2]
    assert first[1] == "GET"
    assert urlsplit(first[0]).path == "/drive/v3/files/note-id"
    assert refresh[:2] == (credentials.token_uri, "POST")
    assert first[3]["Authorization"] == "Bearer stale"
    assert retry[3]["Authorization"] == "Bearer fresh"


def test_mock_drive_blocks_real_requests(mock_drive):
    drive, _ = mock_drive()
    auth = drive.auth
    assert auth.http.http is auth.thread_local.http
    url = "https://example.invalid/file"
    with pytest.raises(AssertionError, match="Unexpected real network"):
        auth.Get_Http_Object().request(url)
    with pytest.raises(AssertionError, match="Unexpected real network"):
        auth._download_session().get("http://example.invalid/file")
    del auth.thread_local.session
    with (
        auth._download_session() as session,
        pytest.raises(AssertionError, match="Unexpected real network"),
    ):
        session.get(url)


def test_download_session_after_setting_a_ca_bundle_keeps_refresh_retries(
    ca_environment, tmp_path
):
    shutil.copyfile(certifi.where(), tmp_path / "bundle.pem")
    ca_environment.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "bundle.pem"))
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials("token")
    with auth._download_session() as session:
        refresh = session._auth_request.func.session
        assert refresh.get_adapter("https://").max_retries.total == 3


def test_token_refresh_after_setting_both_ca_bundles_checks_with_the_first(
    ca_environment, tls_server, tmp_path
):
    url, pem = tls_server
    shutil.copyfile(certifi.where(), tmp_path / "other.pem")
    ca_environment.setenv("HTTPLIB2_CA_CERTS", pem)
    ca_environment.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "other.pem"))
    auth = GoogleAuth(settings_file=None)
    auth.credentials = Credentials(
        None,
        refresh_token="refresh",
        token_uri=f"{url}/token",
        client_id="client",
        client_secret="secret",
    )
    with auth._download_session() as session:
        assert session.verify == pem
        assert (
            session.get(f"{url}/file", verify=session.verify).content
            == b"data"
        )
    assert auth.credentials.token == "fresh"


def test_info_repeats_a_metadata_read_that_timed_out(mock_drive, mocker):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        {1}, TimeoutError("The read operation timed out")
    )
    drive, _ = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE}), on_request=on_request
    )
    assert filesystem(drive).info("root")["type"] == "directory"
    assert len(attempts) == 2


def test_open_repeats_a_first_read_that_timed_out(mock_drive, mocker):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        {2}, TimeoutError("The read operation timed out")
    )
    drive, _ = mock_drive(listing(NOTE), DOWNLOAD, on_request=on_request)
    with filesystem(drive).open("root/note") as stream:
        assert stream.read() == b"data"
    assert len(attempts) == 3


@pytest.mark.parametrize("size", [-1, -5, None])
def test_head_with_an_unbounded_size_reads_the_whole_file(mock_drive, size):
    drive, requests = mock_drive(note_of(b"data"), DOWNLOAD)
    assert filesystem(drive).head("root/note", size) == b"data"
    assert "range" not in {name.lower() for name in requests[-1][3]}


@pytest.mark.parametrize("size", [0, 2])
@pytest.mark.parametrize("bare", [False, True])
def test_ranged_shortcut_reads_the_target(mock_drive, size, bare):
    details = {"targetId": "T", "targetMimeType": "text/plain"}
    item = dict(NOTE, mimeType=SHORTCUT_MIME_TYPE, shortcutDetails=details)
    replies = [response(item), response(item)] if bare else [listing(item)]
    drive, requests = mock_drive(
        *replies, *([({"status": "206"}, b"da")] if size else [])
    )
    fs = filesystem(drive, item["id"] if bare else "root")
    path = item["id"] if bare else "root/note"
    if bare:
        fs.info(path)
    assert fs.head(path, size) == b"da"[:size]
    assert len(requests) == len(replies) + bool(size)
    if size:
        assert urlsplit(requests[-1][0]).path.endswith("/files/T")
        assert requests[-1][3]["Range"] == "bytes=0-1"


def test_mixed_range_on_a_shortcut_uses_the_target_size(mock_drive):
    shortcut = dict(
        NOTE,
        mimeType=SHORTCUT_MIME_TYPE,
        shortcutDetails={"targetId": "T", "targetMimeType": "text/plain"},
    )
    drive, requests = mock_drive(
        listing(shortcut),
        response({"size": "10", "md5Checksum": "digest"}),
        ({"status": "206"}, b"78"),
    )
    assert filesystem(drive).cat_file("root/note", -3, 9) == b"78"
    assert query(requests[1])["fields"] == ["size,md5Checksum"]
    assert [urlsplit(r[0]).path for r in requests[1:]] == [
        "/drive/v3/files/T"
    ] * 2
    assert requests[-1][3]["Range"] == "bytes=7-8"


@pytest.mark.parametrize("bare", [False, True])
def test_ranged_doc_reads_its_export_once(mock_drive, bare):
    doc = dict(NOTE, mimeType="application/vnd.google-apps.document")
    drive, requests = mock_drive(
        response(doc) if bare else listing(doc), DOWNLOAD
    )
    fs = filesystem(drive, doc["id"] if bare else "root")
    path = doc["id"] if bare else "root/note"
    if bare:
        fs.info(path)
    assert fs.head(path, 2) == b"da"
    assert len(requests) == 2
    assert urlsplit(requests[-1][0]).path.endswith("/export")
    assert query(requests[-1])["mimeType"] == [DOCX]


@pytest.mark.parametrize("kind", ["document", "shortcut", "binary", "folder"])
def test_refused_cold_id_range_uses_its_type_before_retrying(mock_drive, kind):
    mime = (
        "text/plain"
        if kind == "binary"
        else f"application/vnd.google-apps.{kind}"
    )
    export = [DOWNLOAD] if kind == "document" else []
    if kind == "shortcut":
        export = [
            response(
                {
                    "shortcutDetails": {
                        "targetId": "T",
                        "targetMimeType": "text/plain",
                    }
                }
            ),
            ({"status": "206"}, b"da"),
        ]
    drive, requests = mock_drive(
        error_response(403, "fileNotDownloadable"),
        response({"mimeType": mime}),
        *export,
    )
    fs = filesystem(drive, "I")
    if kind == "document":
        assert fs.head("I", 2) == b"da"
        assert urlsplit(requests[-1][0]).path.endswith("/export")
    elif kind == "shortcut":
        assert fs.head("I", 2) == b"da"
        assert urlsplit(requests[-1][0]).path.endswith("/files/T")
    else:
        error = {
            "folder": IsADirectoryError,
            "binary": ApiRequestError,
        }[kind]
        with pytest.raises(error):
            fs.head("I", 2)
    assert len(requests) == 2 + len(export)


def test_empty_range_reuses_the_bare_file_type_until_invalidated(mock_drive):
    drive, requests = mock_drive(
        response(NOTE), error_response(404, "notFound")
    )
    fs = filesystem(drive, NOTE["id"])
    assert fs.head(NOTE["id"], 0) == b""
    assert fs.tail(NOTE["id"], 0) == b""
    assert len(requests) == 1
    assert "md5Checksum" not in query(requests[0])["fields"][0]
    fs.invalidate_cache()
    with pytest.raises(FileNotFoundError):
        fs.head(NOTE["id"], 0)
    assert len(requests) == 2


def test_trashed_bare_binary_id_reads_consistently(mock_drive):
    trashed = dict(NOTE, trashed=True)
    drive, requests = mock_drive(
        DOWNLOAD,
        DOWNLOAD,
        ({"status": "206"}, b"da"),
        response(trashed),
        response(trashed),
        response(trashed),
        response(trashed),
        ({"status": "206"}, b"at"),
    )
    fs = filesystem(drive, NOTE["id"])
    with fs.open(NOTE["id"], "rb") as stream:
        assert stream.read() == b"data"
    assert fs.cat_file(NOTE["id"]) == b"data"
    assert fs.head(NOTE["id"], 2) == b"da"
    assert fs.head(NOTE["id"], 0) == b""
    assert fs.tail(NOTE["id"], 0) == b""
    assert fs.cat_file(NOTE["id"], 0, 0) == b""
    assert fs.cat_file(NOTE["id"], -3, 3) == b"at"
    assert requests[-1][3]["Range"] == "bytes=1-2"


@pytest.mark.parametrize("kind", ["document", "shortcut"])
def test_trashed_bare_doc_and_shortcut_id_reads_consistently(mock_drive, kind):
    if kind == "document":
        item = {
            "id": "I",
            "name": "doc",
            "mimeType": "application/vnd.google-apps.document",
            "trashed": True,
        }
        resolve = [response(item)]
        full = [*resolve, DOWNLOAD]
        ranged = [*resolve, DOWNLOAD]
        mixed = [*resolve, DOWNLOAD]
    else:
        item = {
            "id": "I",
            "name": "link",
            "mimeType": SHORTCUT_MIME_TYPE,
            "trashed": True,
        }
        details = response(
            {
                "shortcutDetails": {
                    "targetId": "T",
                    "targetMimeType": "text/plain",
                }
            }
        )
        resolve = [response(item), details]
        full = [*resolve, DOWNLOAD]
        ranged = [*resolve, ({"status": "206"}, b"da")]
        mixed = [
            *resolve,
            response({"size": "4", "md5Checksum": NOTE["md5Checksum"]}),
            ({"status": "206"}, b"at"),
        ]

    refused = error_response(403, "fileNotDownloadable")
    drive, _ = mock_drive(
        refused,
        *full,
        refused,
        *full,
        refused,
        *ranged,
        refused,
        *ranged,
        *resolve,
        *mixed,
    )
    fs = filesystem(drive, "I")
    with fs.open("I", "rb") as stream:
        assert stream.read() == b"data"
    assert fs.cat_file("I") == b"data"
    assert fs.head("I", 2) == b"da"
    assert fs.cat_file("I", 0, 2) == b"da"
    assert fs.head("I", 0) == b""
    assert fs.cat_file("I", -3, 3) == b"at"


def test_trashed_bare_folder_id_still_raises_file_not_found(mock_drive):
    trashed_folder = response(dict(folder("dir", "D"), trashed=True))
    refused = error_response(403, "fileNotDownloadable")
    drive, _ = mock_drive(
        refused,
        trashed_folder,
        refused,
        trashed_folder,
        refused,
        trashed_folder,
        refused,
        trashed_folder,
        trashed_folder,
        trashed_folder,
        trashed_folder,
        trashed_folder,
    )
    fs = filesystem(drive, "D")
    for call in (
        lambda: fs.open("D", "rb"),
        lambda: fs.cat_file("D"),
        lambda: fs.head("D", 2),
        lambda: fs.cat_file("D", 0, 2),
        lambda: fs.head("D", 0),
        lambda: fs.tail("D", 0),
        lambda: fs.cat_file("D", 0, 0),
        lambda: fs.cat_file("D", -3, 2),
    ):
        with pytest.raises(FileNotFoundError):
            call()


def test_trashed_file_remains_readable_by_id_but_not_by_old_name(mock_drive):
    trashed = dict(NOTE, trashed=True)
    drive, requests = mock_drive(
        listing(NOTE),
        response(trashed),
        DOWNLOAD,
        DOWNLOAD,
        ({"status": "206"}, b"da"),
        response(trashed),
        ({"status": "206"}, b"at"),
        listing(),
        listing(),
        listing(),
        listing(),
    )
    filesystem(drive).rm_file("root/note")

    by_id = filesystem(drive, NOTE["id"])
    with by_id.open(NOTE["id"], "rb") as stream:
        assert stream.read() == b"data"
    assert by_id.cat_file(NOTE["id"]) == b"data"
    assert by_id.cat_file(NOTE["id"], 0, 2) == b"da"
    assert by_id.cat_file(NOTE["id"], -3, 3) == b"at"

    by_path = filesystem(drive)
    for call in (
        lambda: by_path.open("root/note", "rb"),
        lambda: by_path.cat_file("root/note"),
        lambda: by_path.cat_file("root/note", 0, 2),
        lambda: by_path.cat_file("root/note", -3, 3),
    ):
        with pytest.raises(FileNotFoundError):
            call()

    path_lookups = requests[-4:]
    assert all(
        "name='note'" in query(req)["q"][0]
        and "trashed=false" in query(req)["q"][0]
        for req in path_lookups
    )


def test_ranged_binary_refusal_is_preserved(mock_drive):
    drive, requests = mock_drive(
        listing(NOTE), error_response(403, "fileNotDownloadable")
    )
    with pytest.raises(ApiRequestError) as caught:
        filesystem(drive).head("root/note", 2)
    assert caught.value.GetField("reason") == "fileNotDownloadable"
    assert len(requests) == 2


# The answer ends early, as when the connection drops during the body.
CUT_ANSWER = ({"status": "200", "content-length": "3"}, b"xy")
REST = ({"status": "206", "content-range": "bytes 2-2/3"}, b"z")


def test_get_file_of_2_mib_after_1_byte_holds_under_512_kib_more(
    mock_drive, tmp_path
):
    def peak(size):
        data = b"x" * size
        item = dict(
            NOTE, size=str(size), md5Checksum=hashlib.md5(data).hexdigest()
        )
        drive, _ = mock_drive(listing(item), ({"status": "200"}, data))
        fs = filesystem(drive)
        tracemalloc.start()
        try:
            fs.get_file("root/note", tmp_path / "note", block_size=64 * 1024)
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    small = peak(1)
    large = peak(2 * 1024 * 1024)
    assert large - small < 512 * 1024, (small, large)


def test_get_file_after_a_dropped_connection_resumes_at_the_next_byte(
    mock_drive, mocker, tmp_path
):
    mocker.patch("time.sleep")
    drive, requests = mock_drive(note_of(b"xyz"), CUT_ANSWER, REST)
    filesystem(drive).get_file("root/note", tmp_path / "note", block_size=2)
    assert (tmp_path / "note").read_bytes() == b"xyz"
    assert [request[3].get("range") for request in requests[1:]] == [
        None,
        "bytes=2-",
    ]


def test_resume_learns_the_size_of_a_chunked_download(mock_drive, mocker):
    mocker.patch("time.sleep")
    drive, requests = mock_drive(
        listing(NOTE), ({"status": "200"}, b"xy"), REST
    )
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    send = adapter.send

    def interrupted(request, **kwargs):
        answer = send(request, **kwargs)
        if answer.status_code == 200:

            def pieces(size):
                yield b"xy"
                raise ChunkedEncodingError("connection closed")

            answer.iter_content = pieces
        return answer

    mocker.patch.object(adapter, "send", side_effect=interrupted)
    with filesystem(drive).open("root/note", block_size=2) as stream:
        assert stream.read() == b"xyz"
    assert requests[-1][3]["range"] == "bytes=2-"


def test_read_after_a_dropped_connection_resumes_at_the_next_byte(
    mock_drive, mocker
):
    mocker.patch("time.sleep")
    drive, requests = mock_drive(listing(NOTE), CUT_ANSWER, REST)
    with filesystem(drive).open("root/note", block_size=2) as stream:
        assert stream.read() == b"xyz"
    assert [request[3].get("range") for request in requests[1:]] == [
        None,
        "bytes=2-",
    ]


@pytest.mark.parametrize(
    "answer",
    [
        ({"status": "200", "content-length": "3"}, b"xyz"),
        ({"status": "206", "content-range": "bytes 2-3/4"}, b"zw"),
        error_response(404, "notFound"),
        error_response(410, "gone"),
        error_response(416, "rangeNotSatisfiable"),
    ],
    ids=["from-the-start", "another-size", "deleted", "gone", "shorter"],
)
def test_read_after_a_dropped_connection_raises_if_drive_cannot_resume(
    mock_drive, mocker, answer
):
    mocker.patch("time.sleep")
    drive, _ = mock_drive(listing(NOTE), CUT_ANSWER, answer)
    with filesystem(drive).open("root/note", block_size=2) as stream:
        assert stream.read(2) == b"xy"
        with pytest.raises(OSError, match="cannot continue this download"):
            stream.read()


@pytest.mark.parametrize(
    "failure",
    [
        RequestsConnectionError("Connection aborted."),
        ChunkedEncodingError("Connection broken: IncompleteRead"),
        ReadTimeout("Read timed out."),
    ],
    ids=lambda failure: type(failure).__name__,
)
def test_open_after_a_lost_connection_repeats_the_request(
    mock_drive, mocker, failure
):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests({2}, failure)
    drive, _ = mock_drive(listing(NOTE), DOWNLOAD, on_request=on_request)
    with filesystem(drive).open("root/note") as stream:
        assert stream.read() == b"data"
    assert len(attempts) == 3


def test_open_after_a_wrapped_certificate_failure_does_not_repeat_it(
    mock_drive, mocker, tls_server
):
    sleep = mocker.patch("time.sleep")
    url, _ = tls_server
    with pytest.raises(RequestsSSLError) as caught:
        request_get(url, timeout=3)
    failure = caught.value
    attempts, on_request = fail_requests({2}, failure)
    drive, _ = mock_drive(listing(NOTE), on_request=on_request)
    with pytest.raises(RequestsSSLError):
        filesystem(drive).open("root/note")
    assert len(attempts) == 2
    sleep.assert_not_called()


def test_get_file_does_not_download_again_when_the_callback_fails(
    mock_drive, mocker, tmp_path
):
    sleep = mocker.patch("time.sleep")
    dest = tmp_path / "note"
    dest.write_bytes(b"previous")

    def fail(size, value):
        if value:
            assert dest.read_bytes() == b"previous"
            raise TimeoutError("The progress report timed out")

    drive, requests = mock_drive(listing(NOTE), DOWNLOAD)
    with pytest.raises(TimeoutError, match="progress report"):
        filesystem(drive).get_file(
            "root/note",
            dest,
            callback=Callback(hooks={"f": fail}),
            block_size=2,
        )
    assert dest.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [dest]
    assert len(requests) == 2
    sleep.assert_not_called()


def test_rmdir_repeats_an_emptiness_check_that_timed_out(mock_drive, mocker):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        {2}, TimeoutError("The read operation timed out")
    )
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(),
        response({}),
        on_request=on_request,
    )
    filesystem(drive).rmdir("root/dir")
    assert len(attempts) == 4
    assert requests[-1][1] == "PATCH"


MOVED_NOTE = dict(NOTE, parents=["S"])
PARENTS_READ = response({"parents": ["S"]})
ROOT_ID_READ = response({"id": "RealRoot"})


@pytest.mark.parametrize(
    ("target", "lookups", "reads", "timed_out", "added"),
    [
        (
            "root/dst/note",
            [listing(folder("dst", "D")), listing()],
            [PARENTS_READ],
            "/files/A?fields=parents",
            "D",
        ),
        (
            "root/note",
            [listing()],
            [PARENTS_READ, ROOT_ID_READ],
            "/files/A?fields=parents",
            "RealRoot",
        ),
        (
            "root/note",
            [listing()],
            [PARENTS_READ, ROOT_ID_READ],
            "/files/root?",
            "RealRoot",
        ),
    ],
    ids=["parents read", "parents read, into the root", "root ID read"],
)
def test_mv_between_folders_repeats_a_read_that_timed_out_and_moves_once(
    mock_drive, mocker, target, lookups, reads, timed_out, added
):
    mocker.patch("time.sleep")
    failed = []

    def time_out_once(request):
        if timed_out in request[0] and not failed:
            failed.append(request)
            raise TimeoutError("The read operation timed out")

    drive, requests = mock_drive(
        *lookups,
        listing(folder("src", "S")),
        listing(MOVED_NOTE),
        *reads,
        response(dict(NOTE, parents=[added])),
        on_request=time_out_once,
    )
    filesystem(drive).mv("root/src/note", target)
    assert failed
    (move,) = [request for request in requests if request[1] == "PATCH"]
    assert query(move)["addParents"] == [added]
    assert query(move)["removeParents"] == ["S"]


def test_info_of_a_bare_id_repeats_a_read_that_timed_out(mock_drive, mocker):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        {1}, TimeoutError("The read operation timed out")
    )
    file = {"mimeType": "text/plain", "size": "5"}
    drive, _ = mock_drive(response(file), on_request=on_request)
    assert filesystem(drive, "FileID").info("FileID")["size"] == 5
    assert len(attempts) == 2


def test_a_read_stops_after_three_retries_when_the_connection_keeps_failing(
    mock_drive, mocker
):
    sleep = mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        range(1, 100), TimeoutError("The read operation timed out")
    )
    drive, _ = mock_drive(on_request=on_request)
    with pytest.raises(TimeoutError):
        filesystem(drive).info("root/note")
    assert len(attempts) == 4
    assert sleep.call_count == 3


def test_a_read_repeats_a_timeout_after_fifteen_drive_errors(
    mock_drive, mocker
):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        {16}, TimeoutError("The read operation timed out")
    )
    file = {"mimeType": "text/plain", "size": "5"}
    drive, _ = mock_drive(
        *[error_response(503, "backendError")] * 15,
        response(file),
        on_request=on_request,
    )
    assert filesystem(drive, "FileID").info("FileID")["size"] == 5
    assert len(attempts) == 17


def test_a_read_stops_after_sixteen_drive_errors_and_three_timeouts(
    mock_drive, mocker
):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        {1, 2, 3}, TimeoutError("The read operation timed out")
    )
    drive, _ = mock_drive(
        *[error_response(503, "backendError")] * 16, on_request=on_request
    )
    with pytest.raises(ApiRequestError):
        filesystem(drive, "FileID").info("FileID")
    assert len(attempts) == 19


def test_a_read_does_not_repeat_a_certificate_failure(mock_drive, mocker):
    sleep = mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        {1}, ssl.SSLCertVerificationError("certificate verify failed")
    )
    drive, _ = mock_drive(on_request=on_request)
    with pytest.raises(ssl.SSLCertVerificationError):
        filesystem(drive).info("root/note")
    assert len(attempts) == 1
    sleep.assert_not_called()


def test_mv_that_keeps_getting_a_server_error_sends_its_change_sixteen_times(
    mock_drive, mocker
):
    mocker.patch("time.sleep")
    drive, requests = mock_drive(
        listing(), listing(NOTE), *[error_response(503, "backendError")] * 16
    )
    with pytest.raises(ApiRequestError):
        filesystem(drive).mv("root/note", "root/renamed")
    assert [request[1] for request in requests] == ["GET", "GET"] + [
        "PATCH"
    ] * 16


def test_copy_without_an_id_of_ours_is_not_repeated_after_a_server_error(
    mock_drive, mocker
):
    mocker.patch("time.sleep")
    drive, requests = mock_drive(
        listing(NOTE),
        error_response(403, "generatedIdNotSupported"),
        error_response(503, "backendError"),
    )
    with pytest.raises(ApiRequestError):
        filesystem(drive).cp_file("root/note", "root/copy")
    copies = [json.loads(request[2]) for request in requests[1:]]
    assert copies == [
        {"id": "new-1", "name": "copy", "parents": ["root"]},
        {"name": "copy", "parents": ["root"]},
    ]


def test_copy_without_an_id_of_ours_is_repeated_after_a_rate_limit(
    mock_drive, mocker
):
    mocker.patch("time.sleep")
    drive, requests = mock_drive(
        listing(NOTE),
        error_response(403, "generatedIdNotSupported"),
        error_response(429, "rateLimitExceeded"),
        response({"id": "copy"}),
    )
    filesystem(drive).cp_file("root/note", "root/copy")
    copies = [json.loads(request[2]) for request in requests[1:]]
    assert copies == [
        {"id": "new-1", "name": "copy", "parents": ["root"]},
        {"name": "copy", "parents": ["root"]},
        {"name": "copy", "parents": ["root"]},
    ]


def test_upload_is_not_tried_again_when_the_callback_fails(mock_drive, mocker):
    sleep = mocker.patch("time.sleep")
    reports = []

    def fail(size, value):
        reports.append(value)
        raise TimeoutError("The progress report timed out")

    drive, requests = mock_drive()
    with pytest.raises(TimeoutError, match="progress report"):
        filesystem(drive).upload_fobj(
            io.BytesIO(b"data"),
            "root/new",
            callback=Callback(hooks={"f": fail}),
        )
    assert reports == [4]
    assert requests == []
    sleep.assert_not_called()


def test_rmdir_whose_emptiness_check_keeps_timing_out_reads_it_four_times(
    mock_drive, mocker
):
    mocker.patch("time.sleep")
    attempts, on_request = fail_requests(
        range(2, 100), TimeoutError("The read operation timed out")
    )
    drive, _ = mock_drive(listing(folder("dir", "D")), on_request=on_request)
    with pytest.raises(TimeoutError):
        filesystem(drive).rmdir("root/dir")
    assert [request[1] for request in attempts] == ["GET"] * 5


@pytest.mark.skipif(sys.platform != "linux", reason="forks the test process")
def test_mkdir_in_a_forked_child_does_not_send_an_id_the_parent_holds(
    mock_drive, request
):
    drive, requests = mock_drive(*[listing(), response({"id": "made"})] * 2)
    fs = filesystem(drive)
    fs.mkdir("root/first")
    fork = multiprocessing.get_context("fork")
    sent_by_child = fork.SimpleQueue()

    def make_a_folder():
        fs.mkdir("root/second")
        sent_by_child.put(json.loads(requests[-1][2])["id"])

    child = fork.Process(target=make_a_folder)
    child.start()
    request.addfinalizer(child.kill)
    child.join(timeout=60)
    assert child.exitcode == 0
    fs.mkdir("root/second")
    assert sent_by_child.get() != json.loads(requests[-1][2])["id"]


def test_one_request_for_ids_covers_many_new_folders(mock_drive):
    asked = []
    drive, _ = mock_drive(
        *[listing(), response({"id": "made"})] * 3,
        on_request=lambda request: asked.append(
            urlsplit(request[0]).path.endswith("/generateIds")
        ),
    )
    fs = filesystem(drive)
    fs.mkdir("root/a")
    fs.mkdir("root/b")
    fs.mkdir("root/c")
    assert asked.count(True) == 1


GOOGLE_DOC = {
    "id": "doc-ID",
    "name": "doc",
    "mimeType": "application/vnd.google-apps.document",
}
DOCX = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)


def folder_link(name, target):
    return {
        "id": "shortcut-" + name,
        "name": name,
        "mimeType": "application/vnd.google-apps.shortcut",
        "shortcutDetails": {
            "targetId": target,
            "targetMimeType": FOLDER_MIME_TYPE,
        },
    }


@pytest.mark.parametrize("maxdepth", [1, None])
def test_recursive_get_from_a_folder_shortcut_uses_its_target_drive(
    mock_drive, tmp_path, maxdepth
):
    replies = [
        listing(folder_link("portal", "A")),
        response({"mimeType": FOLDER_MIME_TYPE, "driveId": "other-drive"}),
        listing(GOOGLE_DOC, folder("sub", "B")),
    ]
    if maxdepth is None:
        replies.append(listing(NOTE))
    replies.append(({"status": "200"}, b"PK"))
    if maxdepth is None:
        replies.append(DOWNLOAD)
    drive, requests = mock_drive(*replies)
    out = tmp_path / "out"
    filesystem(drive).get(
        "root/portal", str(out) + "/", recursive=True, maxdepth=maxdepth
    )
    destination = out / "portal"
    assert (destination / "doc.docx").read_bytes() == b"PK"
    if maxdepth is None:
        assert (destination / "sub" / "note").read_bytes() == DOWNLOAD[1]
    else:
        assert not (destination / "sub").exists()
    child_listings = [q for r in requests if (q := query(r)).get("driveId")]
    assert len(child_listings) == (2 if maxdepth is None else 1)
    assert all(q["driveId"] == ["other-drive"] for q in child_listings)


@pytest.mark.parametrize("root", ["root", "appDataFolder"])
def test_recursive_get_cuts_a_shortcut_cycle_at_the_canonical_root(
    mock_drive, tmp_path, caplog, root
):
    portal = folder_link("portal", "A")
    drive, _ = mock_drive(
        listing(portal),
        response({"id": "real-root"}),
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(folder_link("back", "real-root"), NOTE),
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive, root).get(root, str(out), recursive=True)
    assert (out / "portal" / "note").read_bytes() == DOWNLOAD[1]
    assert not (out / "portal" / "back").exists()
    assert caplog.messages == [
        f"Skipping {root}/portal/back: folder shortcut points to an ancestor"
    ]


def test_explicit_missing_folder_shortcut_raises(mock_drive, tmp_path):
    drive, _ = mock_drive(
        listing(folder_link("portal", "missing")),
        error_response(404, "notFound"),
    )
    with pytest.raises(FileNotDownloadableError, match=r"root/portal.*gone"):
        filesystem(drive).get("root/portal", str(tmp_path), recursive=True)


def test_recursive_get_from_a_bare_folder_shortcut_id(mock_drive, tmp_path):
    drive, requests = mock_drive(
        response(folder_link("portal", "A")),
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(NOTE),
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive, "shortcut-portal").get(
        "shortcut-portal", str(out), recursive=True
    )
    assert "'A' in parents" in query(requests[2])["q"][0]
    assert (out / "note").read_bytes() == DOWNLOAD[1]


def test_recursive_get_omits_a_missing_folder_shortcut_and_finishes(
    mock_drive, tmp_path, caplog
):
    drive, _ = mock_drive(
        listing(folder_link("portal", "missing"), NOTE),
        response({"id": "real-root"}),
        error_response(404, "notFound"),
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive).get("root", str(out), recursive=True)
    assert os.listdir(out) == ["note"]
    assert any(
        "Skipping root/portal" in message for message in caplog.messages
    )


@pytest.mark.parametrize(
    ("local", "expected"),
    [("/", "doc.docx"), ("/doc", "doc.docx"), ("/notes", "notes")],
)
def test_get_after_a_google_doc_writes_docx_under_the_local_name(
    mock_drive, tmp_path, local, expected
):
    drive, requests = mock_drive(
        listing(GOOGLE_DOC),
        listing(GOOGLE_DOC),
        ({"status": "200"}, b"PK"),
    )
    filesystem(drive).get("root/doc", f"{tmp_path}{local}")
    assert os.listdir(tmp_path) == [expected]
    assert (tmp_path / expected).read_bytes() == b"PK"
    export = requests[-1]
    assert urlsplit(export[0]).path.endswith("/files/doc-ID/export")
    assert query(export)["mimeType"] == [DOCX]


def test_get_keeps_an_existing_export_extension(mock_drive, tmp_path):
    doc = dict(GOOGLE_DOC, name="report.DOCX")
    drive, _ = mock_drive(listing(doc), ({"status": "200"}, b"PK"))
    filesystem(drive).get(["root/report.DOCX"], f"{tmp_path}/")
    assert (tmp_path / "report.DOCX").read_bytes() == b"PK"


def test_get_skips_a_doc_export_when_a_binary_already_has_the_local_name(
    mock_drive, tmp_path, caplog
):
    stored = {"id": "file-ID", "name": "doc.docx", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(stored), DOWNLOAD, listing(GOOGLE_DOC)
    )
    # Giving both lists preserves the input order through fsspec.
    saved = tmp_path / "doc.docx"
    filesystem(drive).get(
        ["root/doc.docx", "root/doc"], [str(saved), str(tmp_path / "doc")]
    )
    assert list(tmp_path.iterdir()) == [saved]
    assert saved.read_bytes() == DOWNLOAD[1]
    assert len(requests) == 3
    (warning,) = caplog.messages
    assert warning.replace("\\", "/") == (
        f"Skipping root/doc: another item was saved as {saved.as_posix()}"
    )


def _patch_case_insensitive_lstat(monkeypatch):
    real_lstat = os.lstat

    def case_insensitive_lstat(path, *args, **kwargs):
        try:
            return real_lstat(path, *args, **kwargs)
        except FileNotFoundError:
            parent, name = os.path.split(os.fspath(path))
            if parent and os.path.isdir(parent):
                for entry in os.listdir(parent):
                    if entry.casefold() == name.casefold():
                        return real_lstat(
                            os.path.join(parent, entry), *args, **kwargs
                        )
            raise

    monkeypatch.setattr(os.path, "normcase", lambda p: p)
    monkeypatch.setattr(os, "lstat", case_insensitive_lstat)


def test_recursive_get_skips_folder_and_descendants_colliding_with_doc_export(
    mock_drive, tmp_path, caplog
):
    report = dict(GOOGLE_DOC, name="report", parents=["root"])
    colliding = dict(folder("report.docx", "D"), parents=["root"])
    nested = dict(folder("nested", "N"), parents=["D"])
    child = dict(TEXT_FILE, id="C", name="child.txt", parents=["D"])
    leaf = dict(TEXT_FILE, id="L", name="leaf.txt", parents=["N"])
    drive, requests = mock_drive(
        listing(
            report,
            colliding,
            dict(TEXT_FILE, name="summary", parents=["root"]),
        ),
        listing(child, nested),
        listing(leaf),
        ({"status": "200"}, b"PK"),
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive).get("root", str(out), recursive=True)

    saved = out / "report.docx"
    assert saved.read_bytes() == b"PK"
    assert (out / "summary").read_bytes() == DOWNLOAD[1]
    assert [urlsplit(r[0]).path for r in requests[3:]] == [
        "/drive/v3/files/doc-ID/export",
        "/drive/v3/files/A",
    ]
    (warning,) = caplog.messages
    assert warning.replace("\\", "/") == (
        f"Skipping root/report.docx: another item was saved as {saved.as_posix()}"
        ", so nothing is saved below it"
    )


def test_get_skips_doc_export_colliding_with_explicit_folder(
    mock_drive, tmp_path, caplog
):
    report = dict(GOOGLE_DOC, name="report")
    colliding = folder("report.docx", "D")
    drive, requests = mock_drive(listing(colliding), listing(report))
    out = tmp_path / "out"
    saved = out / "report.docx"
    filesystem(drive).get(
        ["root/report.docx", "root/report"],
        [str(saved), str(out / "report")],
    )

    assert saved.is_dir()
    assert len(requests) == 2
    (warning,) = caplog.messages
    assert warning.replace("\\", "/") == (
        f"Skipping root/report: another item was saved as {saved.as_posix()}"
    )


@pytest.mark.parametrize("mode", ["inode", "normcase"])
@pytest.mark.parametrize("folder_first", [False, True])
def test_recursive_get_keeps_first_case_insensitive_name(
    mock_drive, tmp_path, caplog, monkeypatch, mode, folder_first
):
    if mode == "inode":
        _patch_case_insensitive_lstat(monkeypatch)
    else:
        monkeypatch.setattr(os.path, "normcase", str.lower)
    directory, filename = (
        ("Note", "note") if folder_first else ("note", "Note")
    )
    parent = dict(folder(directory, "D"), parents=["root"])
    child = dict(TEXT_FILE, id="C", name="child.txt", parents=["D"])
    file = dict(NOTE, name=filename, parents=["root"])
    drive, requests = mock_drive(
        listing(parent, file), listing(child), DOWNLOAD
    )
    out = tmp_path / "out"
    filesystem(drive).get("root", str(out), recursive=True)

    saved = out / "Note"
    if folder_first:
        saved /= "child.txt"
    assert saved.read_bytes() == DOWNLOAD[1]
    assert len(requests) == 3
    (warning,) = caplog.messages
    assert "Skipping root/note:" in warning


@pytest.mark.parametrize(
    ("doc_name", "windows_ci"),
    [("report", False), ("Report", True)],
    ids=["exact", "windows-case-insensitive"],
)
def test_get_explicit_descendant_under_colliding_file_skips_cleanly(
    mock_drive, tmp_path, caplog, monkeypatch, doc_name, windows_ci
):
    if windows_ci:
        _patch_windows_not_a_directory(monkeypatch)
        _patch_case_insensitive_lstat(monkeypatch)
    report = dict(GOOGLE_DOC, name=doc_name)
    colliding = folder("report.docx", "D")
    child = dict(TEXT_FILE, id="C", name="child.txt")
    drive, requests = mock_drive(
        listing(report),
        ({"status": "200"}, b"PK"),
        listing(colliding),
        listing(child),
    )
    out = tmp_path / "out"
    child_dest = out / "report.docx" / "child.txt"
    filesystem(drive).get(
        [f"root/{doc_name}", "root/report.docx/child.txt"],
        [str(out / doc_name), str(child_dest)],
    )

    assert (out / f"{doc_name}.docx").read_bytes() == b"PK"
    assert len(requests) == 4
    (warning,) = caplog.messages
    assert warning.replace("\\", "/") == (
        "Skipping root/report.docx/child.txt: "
        f"another item was saved as {child_dest.parent.resolve().as_posix()}"
        ", so nothing is saved below it"
    )


def _patch_windows_not_a_directory(monkeypatch):
    real = os.lstat

    def wrapped(path, *args, **kwargs):
        try:
            return real(path, *args, **kwargs)
        except NotADirectoryError:
            raise FileNotFoundError(
                errno.ENOENT, os.strerror(errno.ENOENT), path
            ) from None

    monkeypatch.setattr(os, "lstat", wrapped)


@pytest.mark.parametrize("windows_lstat", [False, True])
@pytest.mark.parametrize("relative", ["child.txt", "sub/child.txt"])
def test_get_raises_not_a_directory_before_download_for_preexisting_file(
    mock_drive, tmp_path, monkeypatch, windows_lstat, relative
):
    if windows_lstat:
        _patch_windows_not_a_directory(monkeypatch)
    existing = tmp_path / "blocker"
    existing.write_bytes(b"preexisting")
    drive, requests = mock_drive(
        listing(NOTE),
        DOWNLOAD,
        listing(folder("dir", "D")),
        listing(dict(TEXT_FILE, id="C", name="child.txt")),
    )
    with pytest.raises(NotADirectoryError):
        filesystem(drive).get(
            ["root/note", "root/dir/child.txt"],
            [str(tmp_path / "note"), str(existing / relative)],
        )
    assert len(requests) == 4
    assert existing.read_bytes() == b"preexisting"

    direct_drive, direct_requests = mock_drive(listing(NOTE))
    with pytest.raises(NotADirectoryError):
        filesystem(direct_drive).get_file(
            "root/note", str(existing / relative)
        )
    assert len(direct_requests) == 1


def test_get_file_uses_resolved_parent_for_a_new_directory(
    mock_drive, tmp_path
):
    link = tmp_path / "link"
    target = tmp_path / "real" / "nested"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")
    drive, _ = mock_drive(listing(NOTE), DOWNLOAD)
    filesystem(drive).get_file("root/note", str(link / "note"))
    assert (target / "note").read_bytes() == DOWNLOAD[1]


def test_bounded_get_warns_once_for_a_blocked_parent(
    mock_drive, tmp_path, caplog
):
    report = dict(GOOGLE_DOC, name="report", parents=["root"])
    parent = dict(folder("report.docx", "D"), parents=["root"])
    drive, requests = mock_drive(
        listing(report, parent),
        listing(
            *(
                dict(TEXT_FILE, id=i, name=i, parents=["D"])
                for i in ("one", "two")
            )
        ),
        ({"status": "200"}, b"PK"),
    )
    out = tmp_path / "out"
    filesystem(drive).get("root/", str(out), recursive=True, maxdepth=2)
    assert len(requests) == 3
    (warning,) = caplog.messages
    assert warning.endswith(
        f"{(out / 'report.docx').resolve()}, so nothing is saved below it"
    )


def test_get_validates_symlink_ancestors_before_download(
    mock_drive, tmp_path, monkeypatch
):
    _patch_windows_not_a_directory(monkeypatch)
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"preexisting")
    link_file = tmp_path / "link_file"
    try:
        link_file.symlink_to(blocker)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")
    drive, requests = mock_drive(listing(NOTE))
    with pytest.raises(NotADirectoryError):
        filesystem(drive).get_file("root/note", str(link_file / "child.txt"))
    assert len(requests) == 1
    assert blocker.read_bytes() == b"preexisting"


def test_recursive_get_into_symlinked_directory_downloads_all_files(
    mock_drive, tmp_path, caplog
):
    real_out = tmp_path / "real_out"
    link_out = tmp_path / "link_out"
    try:
        link_out.symlink_to(real_out, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")

    first = dict(TEXT_FILE, id="A", name="a.txt", parents=["root"])
    second = dict(TEXT_FILE, id="B", name="b.txt", parents=["root"])
    sub = dict(folder("sub", "S"), parents=["root"])
    nested = dict(TEXT_FILE, id="C", name="c.txt", parents=["S"])
    drive, _ = mock_drive(
        listing(first, second, sub),
        listing(nested),
        DOWNLOAD,
        DOWNLOAD,
        DOWNLOAD,
    )
    filesystem(drive).get("root/", str(link_out), recursive=True)

    assert (real_out / "a.txt").read_bytes() == DOWNLOAD[1]
    assert (real_out / "b.txt").read_bytes() == DOWNLOAD[1]
    assert (real_out / "sub" / "c.txt").read_bytes() == DOWNLOAD[1]
    assert caplog.messages == []


@pytest.mark.parametrize("home_path", [False, True])
def test_get_skips_file_colliding_with_implicitly_created_parent_dir(
    mock_drive, tmp_path, caplog, monkeypatch, home_path
):
    _patch_case_insensitive_lstat(monkeypatch)
    colliding = dict(folder("Report.docx", "D"), parents=["root"])
    child = dict(TEXT_FILE, id="C", name="child.txt", parents=["D"])
    report = dict(GOOGLE_DOC, name="report", parents=["root"])
    out = tmp_path / "out"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    target = "~/out" if home_path else str(out)
    for source in ("root", "root/"):
        caplog.clear()
        drive, requests = mock_drive(
            listing(colliding, report),
            listing(child),
            DOWNLOAD,
        )
        filesystem(drive).get(source, target, recursive=True, maxdepth=2)
        assert (out / "Report.docx" / "child.txt").read_bytes() == DOWNLOAD[1]
        assert len(requests) == 3
        (warning,) = caplog.messages
        expected = (out / "report.docx").as_posix()
        assert warning.replace("\\", "/") == (
            f"Skipping root/report: another item was saved as {expected}"
        )


def test_get_repeated_list_keeps_the_first_downloaded_child(
    mock_drive, tmp_path, caplog
):
    for _ in range(2):
        caplog.clear()
        explicit_out = tmp_path / "explicit"
        drive, requests = mock_drive(
            listing(folder("report.docx", "D")),
            listing(dict(TEXT_FILE, id="C", name="child.txt")),
            DOWNLOAD,
            listing(dict(GOOGLE_DOC, name="report")),
        )
        filesystem(drive).get(
            ["root/report.docx/child.txt", "root/report"],
            [
                str(explicit_out / "report.docx" / "child.txt"),
                str(explicit_out / "report"),
            ],
        )
        assert (
            explicit_out / "report.docx" / "child.txt"
        ).read_bytes() == DOWNLOAD[1]
        assert len(requests) == 4
        (warning,) = caplog.messages
        expected = (explicit_out / "report.docx").as_posix()
        assert warning.replace("\\", "/") == (
            f"Skipping root/report: another item was saved as {expected}"
        )


def test_get_flattened_list_downloads_child_when_folder_name_collides(
    mock_drive, tmp_path, caplog
):
    report = dict(GOOGLE_DOC, name="report")
    colliding = folder("report.docx", "D")
    child = dict(TEXT_FILE, id="C", name="child.txt", parents=["D"])
    drive, _ = mock_drive(
        listing(report),
        listing(colliding),
        listing(child),
        listing(report),
        ({"status": "200"}, b"PK"),
        listing(child),
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive).get(
        ["root/report", "root/report.docx"], str(out), recursive=True
    )

    assert (out / "report.docx").read_bytes() == b"PK"
    assert (out / "child.txt").read_bytes() == DOWNLOAD[1]
    (warning,) = caplog.messages
    expected = (out / "report.docx").as_posix()
    assert warning.replace("\\", "/") == (
        f"Skipping root/report.docx: another item was saved as {expected}"
        ", so nothing is saved below it"
    )


def test_get_rejects_an_unrelated_existing_directory(mock_drive, tmp_path):
    other = dict(TEXT_FILE, id="O", name="other")
    drive, requests = mock_drive(listing(NOTE), DOWNLOAD, listing(other))
    taken = tmp_path / "taken"
    taken.mkdir()
    with pytest.raises(IsADirectoryError):
        filesystem(drive).get(
            ["root/note", "root/other"],
            [str(tmp_path / "note"), str(taken)],
        )
    assert len(requests) == 3
    assert (tmp_path / "note").read_bytes() == DOWNLOAD[1]


def test_get_skips_a_directory_beneath_a_saved_file(
    mock_drive, tmp_path, caplog
):
    drive, requests = mock_drive(
        listing(NOTE), DOWNLOAD, listing(folder("sub", "S"))
    )
    out = tmp_path / "out"
    filesystem(drive).get(
        ["root/note", "root/sub"], [str(out), str(out / "sub")]
    )
    assert out.read_bytes() == DOWNLOAD[1]
    assert len(requests) == 3
    assert len(caplog.messages) == 1
    assert "nothing is saved below it" in caplog.messages[0]


def test_recursive_get_after_a_dangling_shortcut_saves_a_file_of_its_name(
    mock_drive, tmp_path
):
    shortcut = {
        "id": "link-ID",
        "name": "doc",
        "mimeType": "application/vnd.google-apps.shortcut",
        "shortcutDetails": {
            "targetId": "gone",
            "targetMimeType": GOOGLE_DOC["mimeType"],
        },
    }
    stored = {"id": "file-ID", "name": "doc.docx", "mimeType": "text/plain"}
    drive, _ = mock_drive(
        listing(shortcut, stored),
        error_response(404, "notFound"),
        ({"status": "200"}, b"stored"),
    )
    filesystem(drive).get("root", str(tmp_path / "out"), recursive=True)
    assert os.listdir(tmp_path / "out") == ["doc.docx"]
    assert (tmp_path / "out" / "doc.docx").read_bytes() == b"stored"


def test_open_after_the_root_is_a_google_doc_exports_docx(mock_drive):
    drive, requests = mock_drive(
        error_response(403, "fileNotDownloadable"),
        response({"mimeType": GOOGLE_DOC["mimeType"]}),
        ({"status": "200"}, b"PK"),
        ({"status": "200"}, b"PK"),
    )
    fs = filesystem(drive, "doc-ID")
    for _ in range(2):
        with fs.open("doc-ID") as stream:
            assert stream.read() == b"PK"
    media, metadata, first, second = requests
    assert query(media)["alt"] == ["media"]
    assert "mimeType" in query(metadata)["fields"][0]
    for export in (first, second):
        assert urlsplit(export[0]).path.endswith("/files/doc-ID/export")
        assert query(export)["mimeType"] == [DOCX]


@pytest.mark.parametrize(
    ("code", "reason"),
    [(403, "insufficientFilePermissions"), (400, "fileNotDownloadable")],
)
def test_open_by_id_propagates_other_media_errors(mock_drive, code, reason):
    drive, requests = mock_drive(error_response(code, reason))
    with pytest.raises(ApiRequestError) as exc:
        filesystem(drive, "FileID").open("FileID")
    assert exc.value.GetField("reason") == reason
    (media,) = requests
    assert query(media)["alt"] == ["media"]


def test_open_by_id_preserves_refusal_for_an_uploaded_file(mock_drive):
    drive, requests = mock_drive(
        error_response(403, "fileNotDownloadable"),
        response({"mimeType": "application/pdf"}),
    )
    with pytest.raises(ApiRequestError) as exc:
        filesystem(drive, "FileID").open("FileID")
    assert exc.value.GetField("reason") == "fileNotDownloadable"
    assert [query(r)["alt"] for r in requests] == [["media"], ["json"]]


def test_open_by_id_does_not_switch_formats_after_returning_bytes(
    mock_drive, mocker
):
    mocker.patch("time.sleep")
    drive, requests = mock_drive(
        ({"status": "200", "content-length": "4"}, b"ab"),
        error_response(403, "fileNotDownloadable"),
    )
    with filesystem(drive, "FileID").open("FileID", block_size=2) as stream:
        assert stream.read(2) == b"ab"
        with pytest.raises(ApiRequestError) as exc:
            stream.read()
    assert exc.value.GetField("reason") == "fileNotDownloadable"
    assert [query(r)["alt"] for r in requests] == [["media"], ["media"]]


def test_cat_file_after_the_shortcut_target_is_gone_raises(mock_drive):
    shortcut = {
        "id": "link-ID",
        "name": "link",
        "mimeType": "application/vnd.google-apps.shortcut",
        "shortcutDetails": {
            "targetId": "gone",
            "targetMimeType": "text/plain",
        },
    }
    drive, _ = mock_drive(listing(shortcut), error_response(404, "notFound"))
    with pytest.raises(FileNotDownloadableError, match="gone or not shared"):
        filesystem(drive).cat_file("root/link")


def test_get_callback_can_download_an_independent_file(mock_drive, tmp_path):
    drive, _ = mock_drive(
        listing(GOOGLE_DOC),
        ({"status": "200"}, b"nested"),
        listing(GOOGLE_DOC),
        ({"status": "200"}, b"outer"),
    )
    fs = filesystem(drive)

    class DownloadInCallback(Callback):
        def branched(self, *args, **kwargs):
            fs.get_file("root/doc", tmp_path / "doc")
            return Callback()

    fs.get(
        ["root/doc"],
        [str(tmp_path / "outer")],
        False,
        DownloadInCallback(),
        None,
    )
    assert (tmp_path / "doc").read_bytes() == b"nested"
    assert (tmp_path / "outer").read_bytes() == b"outer"


@pytest.mark.parametrize("path", ["root/doc", "root//doc", "gdrive:///doc"])
def test_recursive_get_raises_for_an_explicit_form(mock_drive, tmp_path, path):
    form = dict(GOOGLE_DOC, mimeType="application/vnd.google-apps.form")
    drive, _ = mock_drive(listing(form))
    with pytest.raises(FileNotDownloadableError):
        filesystem(drive).get(
            iter([path]), [str(tmp_path / "doc")], recursive=True
        )


@pytest.mark.parametrize(
    "link", [os.link, os.symlink], ids=["hardlink", "symlink"]
)
def test_exports_replace_distinct_link_names(mock_drive, tmp_path, link):
    first, second = (tmp_path / n for n in ("first", "second"))
    first.write_bytes(b"old")
    try:
        link(first, second)
    except OSError as error:
        pytest.skip(f"links unavailable: {error}")
    drive, _ = mock_drive(
        listing(GOOGLE_DOC),
        ({"status": "200"}, b"first"),
        listing(GOOGLE_DOC),
        ({"status": "200"}, b"second"),
    )
    filesystem(drive).get(["root/doc", "root/doc"], [str(first), str(second)])
    assert first.read_bytes() == b"first"
    assert second.read_bytes() == b"second"
    assert not second.is_symlink()


@pytest.mark.parametrize("ignore", [False, True])
def test_recursive_get_finishes_after_refused_exports(
    mock_drive, mocker, tmp_path, caplog, ignore
):
    mocker.patch("time.sleep")
    large = dict(GOOGLE_DOC, name="large")
    locked = dict(GOOGLE_DOC, name="locked", id="locked-id")
    drive, _ = mock_drive(
        listing(large, locked, NOTE),
        CUT_ANSWER,
        error_response(403, "exportSizeLimitExceeded"),
        error_response(403, "cannotDownloadFile"),
        DOWNLOAD,
    )
    fs = filesystem(drive)
    out = str(tmp_path / "out")
    if ignore:
        fs.get("root", out, recursive=True, on_error="ignore")
    else:
        with pytest.raises(FileNotDownloadableError) as exc:
            fs.get("root", out, recursive=True)
        assert re.search(
            r"root/large.*exportSizeLimitExceeded", str(exc.value)
        )
        assert re.search(r"root/locked.*cannotDownloadFile", str(exc.value))
    assert os.listdir(out) == ["note"]
    assert (tmp_path / "out" / "note").read_bytes() == DOWNLOAD[1]
    assert any(
        "root/large" in msg and "exportSizeLimitExceeded" in msg
        for msg in caplog.messages
    )
    assert any(
        "root/locked" in msg and "cannotDownloadFile" in msg
        for msg in caplog.messages
    )


def test_failed_export_preserves_existing_local_file(
    mock_drive, mocker, tmp_path
):
    mocker.patch("time.sleep")
    drive, _ = mock_drive(
        listing(GOOGLE_DOC),
        CUT_ANSWER,
        error_response(403, "cannotExportFile"),
    )
    old = tmp_path / "doc.docx"
    old.write_bytes(b"previous export")
    with pytest.raises(
        FileNotDownloadableError, match=r"root/doc.*cannotExportFile"
    ) as exc:
        filesystem(drive).get(
            ["root/doc"], [str(old)], recursive=True, on_error="ignore"
        )
    assert isinstance(exc.value.__cause__, ApiRequestError)
    assert old.read_bytes() == b"previous export"
    assert os.listdir(tmp_path) == ["doc.docx"]


@pytest.mark.parametrize(
    "reason",
    ["conversionUnsupported", "exportFormatNotFound", "fileNotExportable"],
)
def test_read_translates_refused_exports_after_open(
    mock_drive, mocker, reason
):
    mocker.patch("time.sleep")
    drive, _ = mock_drive(
        listing(GOOGLE_DOC), CUT_ANSWER, error_response(400, reason)
    )
    with filesystem(drive).open("root/doc", block_size=2) as stream:
        assert stream.read(2) == b"xy"
        with pytest.raises(FileNotDownloadableError, match=reason) as exc:
            stream.read()
    assert isinstance(exc.value.__cause__, ApiRequestError)


@pytest.mark.parametrize(
    "reason, attempts",
    [("insufficientPermissions", 1), ("rateLimitExceeded", 16)],
)
def test_recursive_ignore_propagates_other_drive_errors(
    mock_drive, mocker, tmp_path, reason, attempts
):
    mocker.patch("time.sleep")
    drive, _ = mock_drive(
        listing(GOOGLE_DOC),
        *[error_response(403, reason)] * attempts,
    )
    with pytest.raises(ApiRequestError) as exc:
        filesystem(drive).get(
            "root", str(tmp_path / "out"), recursive=True, on_error="ignore"
        )
    assert exc.value.GetField("reason") == reason


def test_get_rejects_unknown_error_policy_before_download(
    mock_drive, tmp_path
):
    drive, requests = mock_drive()
    with pytest.raises(ValueError, match="on_error"):
        filesystem(drive).get(
            "root", str(tmp_path), recursive=True, on_error="typo"
        )
    assert not requests


def test_recursive_ignore_still_raises_for_a_refused_binary_download(
    mock_drive, tmp_path
):
    drive, _ = mock_drive(
        listing(NOTE), error_response(403, "cannotDownloadFile")
    )
    with pytest.raises(ApiRequestError) as exc:
        filesystem(drive).get(
            "root", str(tmp_path / "out"), recursive=True, on_error="ignore"
        )
    assert exc.value.GetField("reason") == "cannotDownloadFile"


def test_recursive_get_below_shortcut_reads_both_same_name_folders(
    mock_drive, tmp_path
):
    shadow = dict(NOTE, id="0", name="sub")
    drive, _ = mock_drive(
        listing(folder_link("portal", "A")),
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(shadow, folder("sub", "B"), folder("sub", "C")),
        listing(
            dict(NOTE, id="c", name="right", parents=["C"]),
            dict(NOTE, id="b", name="left", parents=["B"]),
        ),
        DOWNLOAD,
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive).get("root/portal/sub", str(out), recursive=True)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == {
        "left": DOWNLOAD[1],
        "right": DOWNLOAD[1],
    }


def test_binary_download_replaces_a_distinct_destination_symlink(
    mock_drive, tmp_path
):
    first, alias = tmp_path / "first", tmp_path / "alias"
    try:
        alias.symlink_to(first)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")
    drive, requests = mock_drive(
        listing(NOTE), DOWNLOAD, note_of(b"new"), ({"status": "200"}, b"new")
    )
    filesystem(drive).get(["root/note", "root/note"], [str(first), str(alias)])
    assert first.read_bytes() == DOWNLOAD[1]
    assert not alias.is_symlink()
    assert alias.read_bytes() == b"new"
    assert len(requests) == 4


@pytest.mark.parametrize(
    "size,checksum",
    [(4, "wrong"), (5, hashlib.md5(b"data").hexdigest()), (5, None)],
)
@pytest.mark.parametrize("existing", [False, True])
def test_get_file_compares_listed_size_and_checksum_when_available(
    mock_drive, tmp_path, size, checksum, existing
):
    file = dict(NOTE, size=str(size))
    if checksum is None:
        file.pop("md5Checksum", None)
    else:
        file["md5Checksum"] = checksum
    drive, _ = mock_drive(listing(file), ({"status": "200"}, b"data"))
    dest = tmp_path / "note"
    if existing:
        dest.write_bytes(b"previous")
    fs = filesystem(drive)
    if checksum is None:
        fs.get_file("root/note", dest)
        assert dest.read_bytes() == b"data"
    else:
        with pytest.raises(OSError) as error:
            fs.get_file("root/note", dest)
        assert error.value.errno == errno.EIO
        if existing:
            assert dest.read_bytes() == b"previous"
        assert list(tmp_path.iterdir()) == ([dest] if existing else [])


@pytest.mark.parametrize("link", ["symlink", "dangling", "hardlink"])
def test_get_file_replaces_only_the_named_link(mock_drive, tmp_path, link):
    dest = tmp_path / "download"
    other = tmp_path / "other"
    if link != "dangling":
        other.write_bytes(b"previous")
    try:
        if link == "hardlink":
            dest.hardlink_to(other)
        else:
            dest.symlink_to(other.name)
    except OSError as error:
        pytest.skip(f"{link} unavailable: {error}")
    drive, _ = mock_drive(note_of(b"data"), DOWNLOAD)
    filesystem(drive).get_file("root/note", dest)
    assert not dest.is_symlink()
    assert dest.read_bytes() == b"data"
    if link == "dangling":
        assert not other.exists()
    else:
        assert other.read_bytes() == b"previous"


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_get_file_keeps_existing_permissions_and_uses_creation_defaults(
    mock_drive, tmp_path
):
    control = tmp_path / "control"
    control.touch()
    new = tmp_path / "new"
    existing = tmp_path / "existing"
    existing.touch()
    existing.chmod(0o600)
    drive, _ = mock_drive(
        note_of(b"data"), DOWNLOAD, note_of(b"data"), DOWNLOAD
    )
    fs = filesystem(drive)
    fs.get_file("root/note", existing)
    fs.get_file("root/note", new)
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600
    assert stat.S_IMODE(new.stat().st_mode) == stat.S_IMODE(
        control.stat().st_mode
    )


def test_get_file_keeps_old_copy_if_replace_fails(
    mock_drive, tmp_path, mocker
):
    dest = tmp_path / "note"
    dest.write_bytes(b"previous")
    drive, _ = mock_drive(note_of(b"data"), DOWNLOAD)
    mocker.patch(
        "os.replace", side_effect=PermissionError("destination is busy")
    )
    with pytest.raises(PermissionError, match="destination is busy"):
        filesystem(drive).get_file("root/note", dest)
    assert dest.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [dest]


def test_failed_download_keeps_another_download_that_finished_first(
    mock_drive, tmp_path
):
    dest = tmp_path / "note"
    dest.write_bytes(b"previous")
    outer, _ = mock_drive(note_of(b"wrong checksum"), DOWNLOAD)
    inner, _ = mock_drive(note_of(b"new"), ({"status": "200"}, b"new"))

    def download_again(size, value):
        if value:
            filesystem(inner).get_file("root/note", dest)

    with pytest.raises(OSError) as error:
        filesystem(outer).get_file(
            "root/note",
            dest,
            callback=Callback(hooks={"again": download_again}),
        )
    assert error.value.errno == errno.EIO
    assert dest.read_bytes() == b"new"
    assert list(tmp_path.iterdir()) == [dest]


@pytest.mark.parametrize("kind", ["directory", "trailing", "empty", ".", ".."])
def test_invalid_download_destination_requests_no_content(
    mock_drive, tmp_path, kind
):
    drive, requests = mock_drive(listing(NOTE))
    dest = {
        "directory": str(tmp_path),
        "trailing": str(tmp_path / "missing") + os.sep,
        "empty": "",
        ".": os.path.join(tmp_path, "missing", "."),
        "..": os.path.join(tmp_path, "missing", ".."),
    }[kind]
    with pytest.raises(
        FileNotFoundError if kind == "empty" else IsADirectoryError
    ):
        filesystem(drive).get_file("root/note", dest)
    assert len(requests) == 1
    assert not (tmp_path / "missing").exists()


def test_get_glob_honors_subclass_directory_types(mock_drive, tmp_path):
    class PackagesFileSystem(GDriveFileSystem):
        def info(self, path, **kwargs):
            if path.endswith(".pkg"):
                return {"name": path, "type": "directory", "size": 0}
            return super().info(path, **kwargs)

    drive, calls = mock_drive(listing(dict(TEXT_FILE, name="bundle.pkg")))
    fs = PackagesFileSystem(
        "root", google_auth=drive.auth, skip_instance_cache=True
    )
    fs.get("root/*.pkg", str(tmp_path))
    assert list(tmp_path.iterdir()) == []
    assert len(calls) == 1


@pytest.mark.parametrize("operation", ["get", "copy"])
@pytest.mark.parametrize(
    "source,recursive,depth,existing",
    [
        ("root/dir", True, None, False),
        ("root/dir/", True, None, True),
        ("root/dir/*", False, None, True),
        (PurePosixPath("root/dir"), True, 1, False),
    ],
)
def test_transfer_destinations_match_installed_fsspec(
    mock_drive,
    tmp_path,
    monkeypatch,
    operation,
    source,
    recursive,
    depth,
    existing,
):
    drive, _ = mock_drive()
    fs = filesystem(drive)
    target = str(tmp_path / "out") if operation == "get" else "root/out"
    if existing and operation == "get":
        (tmp_path / "out").mkdir()
    candidates = ["root/dir/sub", "root/dir/sub/x", "root/dir/y"]
    if recursive:
        candidates.insert(0, "root/dir")
    monkeypatch.setattr(
        fs, "expand_path", lambda *args, **kwargs: candidates.copy()
    )
    monkeypatch.setattr(
        fs,
        "isdir",
        lambda p: (
            p in {"root/dir", "root/dir/sub"} or (p == target and existing)
        ),
    )
    pairs = []
    monkeypatch.setattr(
        fs,
        "get_file" if operation == "get" else "cp_file",
        lambda a, b, **kwargs: pairs.append((a, b)),
    )
    getattr(AbstractFileSystem, operation)(
        fs, os.fspath(source), target, recursive=recursive, maxdepth=depth
    )
    expected = pairs.copy()
    pairs.clear()
    getattr(fs, operation)(source, target, recursive=recursive, maxdepth=depth)
    assert pairs == expected


@pytest.mark.parametrize("source_id,expected", [("0", "0"), ("Z", "B")])
def test_write_after_mv_finds_the_lowest_survivor_when_the_old_target_disappears(
    mock_drive, source_id, expected, caplog
):
    first = {
        "id": "A",
        "name": "dest",
        "mimeType": "text/plain",
        "parents": ["root"],
    }
    second = dict(first, id="B")
    source = dict(first, id=source_id, name="source")
    drive, requests = mock_drive(
        listing(first, second),
        listing(source),
        response(dict(source, name="dest")),
        error_response(404, "notFound"),
        response(dict(first, id=expected, parents=["RealRoot"])),
        response({"id": "RealRoot"}),
    )
    fs = filesystem(drive)
    fs.mv("root/source", "root/dest")
    assert not caplog.records
    fs.pipe_file("root/dest", b"new")
    assert sent(requests[2:]) == [
        ("PATCH", source_id),
        ("PATCH", "A"),
        ("PATCH", expected),
        ("GET", "root"),
    ]


def test_refused_replacement_keeps_the_known_file(mock_drive):
    file = {
        "id": "A",
        "name": "item",
        "mimeType": "text/plain",
        "parents": ["root"],
    }
    drive, requests = mock_drive(
        listing(file),
        error_response(403, "insufficientFilePermissions"),
        error_response(403, "forbidden"),
    )
    fs = filesystem(drive)
    assert fs.exists("root/item")
    for _ in range(2):
        with pytest.raises(PermissionError) as error:
            fs.pipe_file("root/item", b"new")
        assert error.value.errno == errno.EACCES
    assert [r[1] for r in requests] == ["GET", "PATCH", "PATCH"]


def test_stale_write_rechecks_other_known_parents(mock_drive):
    first = dict(TEXT_FILE, id="A", parents=["P"])
    second = dict(first, id="B", parents=["Q"])
    drive, requests = mock_drive(
        listing(folder("dup", "P"), folder("dup", "Q")),
        listing(first, second),
        error_response(404, "notFound"),
        response(second),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dup/a.txt")
    fs.pipe_file("root/dup/a.txt", b"new")
    assert [
        urlsplit(r[0]).path.rsplit("/", 1)[1]
        for r in requests
        if r[1] == "PATCH"
    ] == ["A", "B"]
    assert len(requests) == 4


def test_stale_write_refuses_a_surviving_known_folder(mock_drive):
    drive, requests = mock_drive(
        listing(TEXT_FILE, folder("a.txt", "Z")),
        error_response(404, "notFound"),
    )
    fs = filesystem(drive)
    assert fs.exists("root/a.txt")
    with pytest.raises(IsADirectoryError):
        fs.pipe_file("root/a.txt", b"new")
    assert [r[1] for r in requests] == ["GET", "PATCH"]


def test_move_to_own_folder_skips_update(mock_drive):
    drive, requests = mock_drive(listing(WRITTEN_FILE))
    filesystem(drive).mv("root/item", "root")
    assert [r[1] for r in requests] == ["GET"]


@pytest.mark.parametrize("existing", [[], [dict(WRITTEN_FILE, id="B")]])
def test_move_into_folder_refuses_child_directory(mock_drive, existing):
    # B sorts before the folder. Replacing it with a later ID would hide the file.
    drive, requests = mock_drive(
        listing(folder("dest", "D")),
        listing(dict(WRITTEN_FILE, id="Z")),
        listing(folder("item", "F"), *existing),
    )
    with pytest.raises(IsADirectoryError) as exc:
        filesystem(drive).mv("root/item", "root/dest")
    assert (exc.value.errno, exc.value.filename) == (
        errno.EISDIR,
        "root/dest/item",
    )
    assert all(r[1] == "GET" for r in requests)


def test_writes_recheck_an_unplaced_parent_only_once(mock_drive):
    file = dict(WRITTEN_FILE, parents=["Q"])
    drive, requests = mock_drive(listing(file))
    fs = filesystem(drive)
    fs._dirs.known_files.require_lookup(["Q"], "dup/q/item")
    for _ in range(2):
        target, _ = fs._write_target(["Q"], ["Q"], "dup/q", "item")
        assert target == ("A", "text/plain", "Q")
    assert sent(requests) == [("GET", "files")]


@pytest.mark.parametrize("folder_id", ["0", "Z"])
def test_recursive_rm_refuses_a_file_and_folder_with_one_name(
    mock_drive, folder_id
):
    drive, requests = mock_drive(
        listing(dict(TEXT_FILE, name="dup"), folder("dup", folder_id))
    )
    with pytest.raises(FileExistsError):
        filesystem(drive).rm("root/dup", recursive=True)
    assert [r[1] for r in requests] == ["GET"]


def test_recursive_rm_evicts_a_folder_trashed_by_another_client(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        response({"trashed": True, "capabilities": {"canDelete": True}}),
        listing(),
    )
    fs = filesystem(drive, trash_only=False)
    fs.ls("root")
    with pytest.raises(FileNotFoundError):
        fs.rm("root/dir", recursive=True)
    assert not fs.exists("root/dir")
    assert all(r[1] == "GET" for r in requests)


def test_recursive_rm_coalesces_alternate_spellings(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        response({"capabilities": {"canDelete": True}}),
        listing(),
        response({}),
    )
    filesystem(drive, trash_only=False).rm(
        ["gdrive:///dir", "root//dir", "root/dir/a.txt"], recursive=True
    )
    assert [r[1] for r in requests] == ["GET", "GET", "GET", "DELETE"]


def test_cat_file_of_a_named_folder_stops_after_the_lookup(mock_drive):
    drive, requests = mock_drive(listing(folder("dir", "D")))
    with pytest.raises(IsADirectoryError):
        filesystem(drive).cat_file("root/dir")
    assert len(requests) == 1


@pytest.mark.parametrize("root", ["root", "appDataFolder"])
def test_open_root_alias_is_a_directory_without_requests(mock_drive, root):
    drive, requests = mock_drive()
    with pytest.raises(IsADirectoryError):
        filesystem(drive, root).open(root)
    assert not requests


@pytest.mark.parametrize("operation", ["cat_file", "get_file"])
@pytest.mark.parametrize("kind", ["shortcut", "document", "spreadsheet"])
def test_named_read_uses_the_listed_mime_type(
    mock_drive, tmp_path, operation, kind
):
    item = {
        "id": "I",
        "name": "item",
        "mimeType": f"application/vnd.google-apps.{kind}",
    }
    responses = [listing(item)]
    if kind == "document":
        responses.append(DOWNLOAD)
    elif kind == "spreadsheet":
        responses.append(error_response(400, "conversionUnsupported"))
    drive, requests = mock_drive(*responses)
    fs = filesystem(drive)
    dest = tmp_path / "new" / "out"
    args = ("root/item", dest) if operation == "get_file" else ("root/item",)
    if kind == "document":
        result = getattr(fs, operation)(*args)
        assert (
            dest.read_bytes() if operation == "get_file" else result
        ) == b"data"
    else:
        with pytest.raises(FileNotDownloadableError):
            getattr(fs, operation)(*args)
        assert not dest.parent.exists()
    assert len(requests) == len(responses)
    if kind != "shortcut":
        assert urlsplit(requests[-1][0]).path.endswith("/I/export")


@pytest.mark.parametrize("trashed", [False, True])
@pytest.mark.parametrize("mount", ["D", "D/sub"])
def test_cold_bare_folder_read_checks_the_root(mock_drive, trashed, mount):
    root = dict(folder("folder", "D"), trashed=trashed)
    replies = (
        error_response(403, "fileNotDownloadable"),
        response(root),
    )
    drive, requests = mock_drive(*replies, *replies)
    fs = filesystem(drive, mount)
    error = FileNotFoundError if trashed else IsADirectoryError
    for attempt in (1, 2):
        with pytest.raises(error) as cold:
            fs.cat_file("D/")
        assert cold.value.filename == "D"
        if not trashed:
            with pytest.raises(IsADirectoryError) as warm:
                fs.open("gdrive://D", "rb")
            assert warm.value.filename == cold.value.filename
        assert len(requests) == attempt * len(replies)
        fs.invalidate_cache()


@pytest.mark.parametrize("timeout", [False, True], ids=["503", "timeout"])
def test_cold_metadata_failure_uses_one_retry_budget(
    mock_drive, mocker, timeout
):
    mocker.patch("time.sleep")
    attempts = 4 if timeout else 16
    requests, on_request = fail_requests(
        range(2, 2 + attempts) if timeout else (), TimeoutError("timeout")
    )
    drive, _ = mock_drive(
        error_response(403, "fileNotDownloadable"),
        *[error_response(503, "backendError")] * attempts,
        on_request=on_request,
    )
    with pytest.raises(TimeoutError if timeout else ApiRequestError) as caught:
        filesystem(drive, "D").cat_file("D")
    if not timeout:
        assert caught.value.GetField("reason") == "backendError"
        assert caught.value.__cause__.resp.status == 503
    assert len(requests) == 1 + attempts
    assert all("mimeType" in query(req)["fields"][0] for req in requests[1:])


@pytest.mark.parametrize("kind", ["shortcut", "spreadsheet"])
def test_bare_workspace_refusals_reuse_root_type(mock_drive, tmp_path, kind):
    meta = response({"mimeType": f"application/vnd.google-apps.{kind}"})
    refusal = error_response(403, "fileNotExportable")
    # Sheets are exported. A broken shortcut needs its target metadata.
    follow = refusal if kind == "spreadsheet" else response({})
    drive, requests = mock_drive(
        error_response(403, "fileNotDownloadable"), meta, follow, follow
    )
    fs = filesystem(drive, "I")
    with pytest.raises(FileNotDownloadableError):
        fs.cat_file("I")
    assert len(requests) == 3
    with pytest.raises(FileNotDownloadableError):
        fs.cat_file("I")
    assert len(requests) == 4
    drive, requests = mock_drive(meta, follow)
    with pytest.raises(FileNotDownloadableError):
        filesystem(drive, "I").get_file("I", tmp_path / "new" / "file")
    assert len(requests) == 2
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize(
    "root,path,reply,expected",
    [
        (
            "I",
            "I",
            response({"mimeType": "text/plain", "size": "7"}),
            {"I": 7},
        ),
        ("I", "I", response({"mimeType": SHORTCUT_MIME_TYPE}), {"I": 0}),
        ("root", "root/absent", listing(), {}),
        ("I", "I", response(dict(folder("dir", "I"), trashed=True)), {}),
    ],
)
@pytest.mark.parametrize("total", [False, True])
def test_du_of_a_bare_file_or_missing_path(
    mock_drive, root, path, reply, expected, total
):
    drive, requests = mock_drive(reply)
    result = filesystem(drive, root).du(path, total=total)
    assert result == (sum(expected.values()) if total else expected)
    assert len(requests) == 1


def test_recursive_get_keeps_all_real_folders_beside_a_folder_shortcut(
    mock_drive, tmp_path
):
    link = dict(folder_link("dup", "missing"), id="0")
    drive, _ = mock_drive(
        listing(folder_link("portal", "A")),
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(folder("dup", "B"), folder("dup", "C"), link),
        listing(
            dict(NOTE, name="left", parents=["B"]),
            dict(NOTE, id="R", name="right", parents=["C"]),
        ),
        DOWNLOAD,
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive).get("root/portal", str(out), recursive=True)
    assert {p.name for p in (out / "dup").iterdir()} == {"left", "right"}


@pytest.mark.parametrize("explicit", [True, False])
def test_recursive_get_keeps_an_empty_real_folder_beside_a_lower_id_shortcut(
    mock_drive, tmp_path, caplog, explicit
):
    siblings = listing(
        folder("dup", "B"), dict(folder_link("dup", "missing"), id="0")
    )
    drive, requests = mock_drive(siblings, listing())
    out = tmp_path / "out"
    filesystem(drive).get(
        "root/dup" if explicit else "root", str(out), recursive=True
    )
    assert (out if explicit else out / "dup").is_dir()
    assert "Skipping" not in caplog.text
    assert len(requests) == 2


def test_bounded_get_filters_a_real_folder_with_a_lower_id_shortcut(
    mock_drive, tmp_path
):
    siblings = listing(
        folder("dup", "B"), dict(folder_link("dup", "missing"), id="0"), NOTE
    )
    drive, _ = mock_drive(siblings, DOWNLOAD)
    out = tmp_path / "out"
    filesystem(drive).get("root", str(out) + "/", recursive=True, maxdepth=1)
    assert (out / "note").read_bytes() == DOWNLOAD[1]
    assert not (out / "dup").exists()


@pytest.mark.parametrize(
    "source,warm", [("root/dup", False), ("root/dup", True), ("root", False)]
)
def test_recursive_get_traverses_a_real_folder_beside_a_lower_id_file(
    mock_drive, tmp_path, source, warm
):
    siblings = listing(dict(NOTE, name="dup", id="0"), folder("dup", "B"))
    drive, requests = mock_drive(siblings, listing(NOTE), DOWNLOAD)
    fs = filesystem(drive)
    if warm:
        fs.ls("root")
    out = tmp_path / "out"
    fs.get(source, str(out), recursive=True)
    dest = out / "dup" if source == "root" else out
    assert (dest / "note").read_bytes() == DOWNLOAD[1]
    assert urlsplit(requests[-1][0]).path.endswith("/files/" + NOTE["id"])


def test_directory_glob_includes_empty_real_folder_beside_shortcut(
    mock_drive, tmp_path
):
    siblings = listing(
        folder("dup", "B"), dict(folder_link("dup", "missing"), id="0")
    )
    drive, _ = mock_drive(siblings, listing(), listing())
    out = tmp_path / "out"
    filesystem(drive).get("root/dup/**/", str(out), recursive=True)
    assert out.is_dir()


@pytest.mark.parametrize("nested", [False, True])
def test_folder_shortcut_only_takes_precedence_before_the_last_segment(
    mock_drive, tmp_path, nested
):
    file = dict(NOTE, name="item", id="0")
    shortcut = dict(folder_link("item", "B"), id="1")
    drive, requests = mock_drive(
        listing(folder_link("portal", "A")),
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(file, shortcut),
        *(
            [response({"mimeType": FOLDER_MIME_TYPE}), listing(NOTE)]
            if nested
            else []
        ),
        DOWNLOAD,
    )
    path = "root/portal/item" + ("/note" if nested else "")
    out = tmp_path / "out"
    filesystem(drive).get(path, str(out), recursive=True)
    assert out.read_bytes() == DOWNLOAD[1]
    assert urlsplit(requests[-1][0]).path.endswith(
        "/files/" + (NOTE["id"] if nested else "0")
    )


@pytest.mark.parametrize("descendant_first", [False, True])
def test_recursive_get_selects_each_explicit_shortcut_path_independently(
    mock_drive,
    tmp_path,
    descendant_first,
):
    siblings = listing(
        dict(NOTE, name="portal", id="0"),
        dict(folder_link("portal", "A"), id="1"),
    )
    through_shortcut = [
        siblings,
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(NOTE),
    ]
    prefix, nested = "root/portal", "root/portal/note"
    if descendant_first:
        sources = [nested, prefix]
        lookups = [*through_shortcut, siblings]
    else:
        sources = [prefix, nested]
        lookups = [siblings, *through_shortcut]
    drive, requests = mock_drive(*lookups, siblings, DOWNLOAD, DOWNLOAD)
    filesystem(drive).get(sources, str(tmp_path), recursive=True)
    assert (tmp_path / "portal").read_bytes() == DOWNLOAD[1]
    assert (tmp_path / "note").read_bytes() == DOWNLOAD[1]
    assert [
        urlsplit(r[0]).path.rsplit("/", 1)[-1]
        for r in requests
        if query(r).get("alt") == ["media"]
    ] == ["0", NOTE["id"]]


def test_missing_intermediate_shortcut_keeps_the_explicit_file(
    mock_drive, tmp_path, caplog
):
    siblings = listing(
        dict(NOTE, name="portal", id="0"),
        dict(folder_link("portal", "gone"), id="1"),
    )
    drive, requests = mock_drive(
        siblings,
        siblings,
        error_response(404, "notFound"),
        siblings,
        siblings,
        DOWNLOAD,
    )
    filesystem(drive).get(
        ["root/portal", "root/portal/note"], str(tmp_path), recursive=True
    )
    assert (tmp_path / "portal").read_bytes() == DOWNLOAD[1]
    assert not (tmp_path / "note").exists()
    assert "Skipping root/portal" in caplog.text
    assert urlsplit(requests[-1][0]).path.endswith("/files/0")


def test_recursive_get_of_a_pathlike_file_into_a_directory_keeps_its_name(
    mock_drive, tmp_path
):
    drive, _ = mock_drive(listing(NOTE), DOWNLOAD)
    filesystem(drive).get(
        PurePosixPath("root/note"), str(tmp_path), recursive=True
    )
    assert (tmp_path / "note").read_bytes() == DOWNLOAD[1]


@pytest.mark.parametrize("name", ["", "directory", "new/", "new/.", "new/.."])
def test_invalid_export_destination_does_not_request_content(
    mock_drive, tmp_path, name
):
    (tmp_path / "directory").mkdir()
    out = str(tmp_path) + os.sep + name if name else ""
    drive, requests = mock_drive(listing(GOOGLE_DOC))
    with pytest.raises(IsADirectoryError if name else FileNotFoundError):
        filesystem(drive).get_file("root/doc", out)
    assert len(requests) == 1
    assert not (tmp_path / "new").exists()


def test_exists_learns_file_beside_a_listed_folder(mock_drive):
    file = dict(WRITTEN_FILE, parents=["P"])
    left = folder("item", "Z")
    drive, requests = mock_drive(
        listing(folder("dir", "P")),
        listing(file, left),
        listing(file, left),
        response(file),
    )
    fs = filesystem(drive)
    fs.ls("root/dir")
    assert fs.exists("root/dir/item")
    fs.pipe_file("root/dir/item", b"new")
    assert requests[-1][1] == "PATCH"
    assert urlsplit(requests[-1][0]).path.endswith("/files/A")


@pytest.mark.parametrize(
    ("source", "destination"),
    [("root/gone", "root/new"), (["root/gone"], ["root/new"])],
    ids=["path", "pairs"],
)
def test_copy_of_a_missing_file_raises_by_default(
    mock_drive, source, destination
):
    drive, _ = mock_drive(*[listing()] * 3)
    with pytest.raises(FileNotFoundError):
        filesystem(drive).copy(source, destination)


@pytest.mark.parametrize(
    ("source", "destination", "type_reply", "expected"),
    [
        (
            "root",
            "root/out/",
            response(folder("My Drive", "root")),
            "root/out/src/note",
        ),
        ("root/src", ["root/new"], None, "root/new"),
        ("root/s*", "root/out/", listing(NOTE), "root/out/note"),
    ],
    ids=["root", "destination-list", "glob"],
)
def test_bounded_recursive_copy_of_one_nested_file_copies_only_the_file(
    mock_drive, mocker, source, destination, type_reply, expected
):
    drive, _ = mock_drive(
        listing(folder("src", "S")),
        listing(dict(NOTE, parents=["S"])),
        type_reply,
    )
    fs = filesystem(drive)
    copy = mocker.patch.object(fs, "cp_file")
    fs.copy(source, destination, recursive=True, maxdepth=2)
    assert [call.args for call in copy.call_args_list] == [
        ("root/src/note", expected)
    ]


@pytest.mark.parametrize(
    ("source", "destination", "recursive", "replies", "count"),
    [
        (
            "root/dir",
            "root/out/",
            True,
            [
                listing(folder("dir", "D")),
                listing(TEXT_FILE, dict(TEXT_FILE, name="b.txt", id="B")),
            ],
            3,
        ),
        (
            "root/dir/*",
            "root/out/",
            False,
            [
                listing(folder("dir", "D")),
                listing(TEXT_FILE, dict(TEXT_FILE, name="b.txt", id="B")),
            ],
            2,
        ),
        ("root/a.txt", "root/out/", False, [listing(TEXT_FILE)], 1),
        (["root/a", "root/b"], ["root/c", "root/d"], False, [], 2),
        ([], [], False, [], 0),
    ],
    ids=["recursive", "glob", "one-file", "pairs", "no-pairs"],
)
def test_copy_reports_each_path_to_the_callback(
    mock_drive, mocker, source, destination, recursive, replies, count
):
    drive, _ = mock_drive(*replies)
    fs = filesystem(drive)
    mocker.patch.object(fs, "cp_file")
    updates = []
    progress = Callback(hooks={"record": lambda *step: updates.append(step)})
    fs.copy(source, destination, recursive=recursive, callback=progress)
    assert updates == [(count, done) for done in range(count + 1)]


def test_copy_without_progress_accepts_a_mixin_without_callback(mock_drive):
    class OtherFS(AbstractFileSystem):
        def copy(
            self, path1, path2, recursive=False, maxdepth=None, on_error=None
        ):
            return path1, path2

    class CombinedFS(GDriveFileSystem, OtherFS):
        pass

    drive, _ = mock_drive()
    fs = CombinedFS("root", google_auth=drive.auth, skip_instance_cache=True)
    assert fs.copy("root/a", "root/b") == ("root/a", "root/b")


def test_copy_fallback_forwards_callback_to_mro_mixin(mock_drive):
    seen = []

    class RecordingCopyFS(AbstractFileSystem):
        def copy(self, path1, path2, recursive=False, **kwargs):
            seen.append(kwargs.get("callback"))
            return super().copy(path1, path2, recursive=recursive, **kwargs)

    class CombinedFileSystem(GDriveFileSystem, RecordingCopyFS):
        pass

    drive, _ = mock_drive(
        listing(TEXT_FILE),
        response({"id": "copy-1"}),
        listing(TEXT_FILE),
        listing(),
        listing(TEXT_FILE),
        response({"id": "copy-2"}),
    )
    fs = CombinedFileSystem(
        "root", google_auth=drive.auth, skip_instance_cache=True
    )
    empty_progress = Callback()
    fs.copy([], [], callback=empty_progress)
    one_progress = Callback()
    fs.copy(["root/a.txt"], ["root/b.txt"], callback=one_progress)
    pathlike_progress = Callback()
    fs.copy(
        PurePosixPath("root/a.txt"),
        PurePosixPath("root/c.txt"),
        callback=pathlike_progress,
    )
    assert seen == [empty_progress, one_progress, pathlike_progress]
    assert (empty_progress.size, empty_progress.value) == (0, 0)
    assert (one_progress.size, one_progress.value) == (1, 1)
    assert (pathlike_progress.size, pathlike_progress.value) == (1, 1)

    class CallbackAwareCopyFS(AbstractFileSystem):
        def copy(self, path1, path2, recursive=False, **kwargs):
            cb = kwargs["callback"]
            cb.set_size(len(path1))
            for p1, p2 in cb.wrap(zip(path1, path2)):
                self.cp_file(p1, p2, **kwargs)

    class CombinedAwareFS(GDriveFileSystem, CallbackAwareCopyFS):
        pass

    drive, _ = mock_drive(listing(TEXT_FILE), response({"id": "copy-3"}))
    aware_fs = CombinedAwareFS(
        "root", google_auth=drive.auth, skip_instance_cache=True
    )
    aware_progress = Callback()
    aware_fs.copy(["root/a.txt"], ["root/b.txt"], callback=aware_progress)
    assert (aware_progress.size, aware_progress.value) == (1, 1)


def test_copy_mixin_reporting_after_each_file_is_counted_once(mock_drive):
    class ReportingFS(AbstractFileSystem):
        def copy(self, path1, path2, recursive=False, **kwargs):
            for src, dst in zip(path1, path2, strict=True):
                self.cp_file(src, dst, **kwargs)
                kwargs["callback"].relative_update(1)

    class CombinedFS(GDriveFileSystem, ReportingFS):
        pass

    drive, _ = mock_drive(listing(TEXT_FILE), response({"id": "copied"}))
    fs = CombinedFS("root", google_auth=drive.auth, skip_instance_cache=True)
    progress = Callback()
    fs.copy(["root/a.txt"], ["root/b.txt"], callback=progress)
    assert progress.value == 1


def test_pathlike_recursive_get_preserves_subdirectories(mock_drive, tmp_path):
    nested = dict(TEXT_FILE, name="nested.txt", id="N", parents=["SUB"])
    top = dict(TEXT_FILE, name="top.txt", id="T", parents=["S"])
    drive, _ = mock_drive(
        listing(folder("source", "S")),
        listing(folder("sub", "SUB"), top),
        listing(nested),
        DOWNLOAD,
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive).get(
        PurePosixPath("root/source"), str(out), recursive=True
    )
    assert (out / "sub" / "nested.txt").read_bytes() == b"data"
    assert (out / "top.txt").read_bytes() == b"data"


def test_pathlike_recursive_copy_preserves_subdirectories(mock_drive):
    nested = dict(TEXT_FILE, name="nested.txt", id="N", parents=["SUB"])
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(folder("sub", "SUB")),
        listing(nested),
        listing(),
        listing(),
        response({"id": "D", "mimeType": FOLDER_MIME_TYPE}),
        listing(),
        response({"id": "D_SUB", "mimeType": FOLDER_MIME_TYPE}),
        response({"id": "copy-n"}),
    )
    filesystem(drive).copy(
        PurePosixPath("root/source"), "root/dest", recursive=True
    )
    posts = [
        (urlsplit(uri).path, json.loads(body))
        for uri, method, body, *_ in requests
        if method == "POST"
    ]
    assert posts[-1][0] == "/drive/v3/files/N/copy"
    assert (posts[-1][1]["parents"], posts[-1][1]["name"]) == (
        ["D_SUB"],
        "nested.txt",
    )


def test_pathlike_glob_copy_skips_directories(mock_drive):
    top = dict(TEXT_FILE, name="top.txt", id="T", parents=["S"])
    drive, requests = mock_drive(
        listing(folder("source", "S")),
        listing(folder("sub", "SUB"), top),
        listing(folder("dest", "D")),
        response({"id": "copy-top"}),
    )
    filesystem(drive).copy(PurePosixPath("root/source/*"), "root/dest")
    glob_copies = [
        (urlsplit(uri).path, json.loads(body))
        for uri, method, body, *_ in requests
        if method == "POST"
    ]
    assert len(glob_copies) == 1
    assert glob_copies[0][0] == "/drive/v3/files/T/copy"
    assert (glob_copies[0][1]["parents"], glob_copies[0][1]["name"]) == (
        ["D"],
        "top.txt",
    )


def test_pathlike_literal_get_and_copy(mock_drive, tmp_path):
    drive, _ = mock_drive(listing(TEXT_FILE), listing(TEXT_FILE), DOWNLOAD)
    target = tmp_path / "single"
    filesystem(drive).get(PurePosixPath("root/a.txt"), str(target))
    assert target.read_bytes() == b"data"

    drive, requests = mock_drive(
        listing(TEXT_FILE),
        listing(),
        listing(TEXT_FILE),
        response({"id": "copy-b"}),
    )
    filesystem(drive).copy(PurePosixPath("root/a.txt"), "root/b.txt")
    assert json.loads(requests[-1][2])["name"] == "b.txt"


class _SlashPathLike(os.PathLike):
    def __init__(self, value: str):
        self._value = value

    def __fspath__(self) -> str:
        return self._value


def test_bounded_copy_from_a_list_includes_directories(mock_drive, mocker):
    drive, _ = mock_drive(
        listing(folder("src", "S")),
        listing(
            dict(folder("empty", "E"), parents=["S"]),
            dict(NOTE, parents=["S"]),
        ),
    )
    fs = filesystem(drive)
    copy = mocker.patch.object(fs, "cp_file")
    fs.copy(["root/src"], "root/out/", recursive=True, maxdepth=1)
    assert [call.args[0] for call in copy.call_args_list] == [
        "root/src",
        "root/src/empty",
        "root/src/note",
    ]


@pytest.mark.parametrize(
    ("source", "destination", "nested_dir"),
    [
        ("root/tree", "root/out", False),
        (PurePosixPath("root/tree"), "root/out", False),
        ("root/tree/", "root/out", False),
        ("gdrive://root/tree", "root/out", False),
        ("root/tree", "root/out/", True),
        (PurePosixPath("root/tree"), "root/out/", True),
        ("root/tree/", "root/out/", False),
        (_SlashPathLike("root/tree/"), "root/out/", False),
    ],
    ids=[
        "new-dest-str",
        "new-dest-pathlike",
        "new-dest-trailing-src",
        "new-dest-protocol",
        "dir-dest-str",
        "dir-dest-pathlike",
        "dir-dest-trailing-src",
        "dir-dest-trailing-pathlike",
    ],
)
def test_bounded_recursive_copy_single_file_anchors_destination(
    mock_drive, source, destination, nested_dir
):
    one = dict(TEXT_FILE, id="ONE", name="one.txt", parents=["T"])
    replies = [listing(folder("tree", "T")), listing(one)]
    if not destination.endswith("/"):
        replies.append(listing())  # isdir("root/out")
    replies.extend(
        [
            listing(),  # makedirs "root/out"
            response({"id": "OUT", "mimeType": FOLDER_MIME_TYPE}),
        ]
    )
    expected_posts = [("/drive/v3/files", "out", ["root"], FOLDER_MIME_TYPE)]
    parent_id = "OUT"
    if nested_dir:
        replies.extend(
            [
                listing(),  # makedirs "root/out/tree"
                response({"id": "OUT_TREE", "mimeType": FOLDER_MIME_TYPE}),
            ]
        )
        expected_posts.append(
            ("/drive/v3/files", "tree", ["OUT"], FOLDER_MIME_TYPE)
        )
        parent_id = "OUT_TREE"
    replies.append(response({"id": "COPY"}))
    expected_posts.append(
        ("/drive/v3/files/ONE/copy", "one.txt", [parent_id], None)
    )
    drive, requests = mock_drive(*replies)
    filesystem(drive).copy(source, destination, recursive=True, maxdepth=1)
    posts = [
        (urlsplit(uri).path, json.loads(body))
        for uri, method, body, *_ in requests
        if method == "POST"
    ]
    assert [
        (path, body["name"], body["parents"], body.get("mimeType"))
        for path, body in posts
    ] == expected_posts


def test_copy_refuses_a_bare_mount_trashed_after_source_lookup(mock_drive):
    def invalidate_mount(request):
        if "q" in query(request):
            fs.invalidate_cache("D")

    drive, requests = mock_drive(
        response(folder("dir", "D")),
        listing(NOTE),
        response(dict(folder("dir", "D"), trashed=True)),
        on_request=invalidate_mount,
    )
    fs = filesystem(drive, "D")
    with pytest.raises(FileNotFoundError):
        fs.cp_file("D/note", "D/copy")
    assert sent(requests) == [("GET", "D"), ("GET", "files"), ("GET", "D")]


def test_write_after_upload_overlaps_rename_rechecks_the_lower_id(mock_drive):
    old = dict(WRITTEN_FILE, id="B", parents=["D"])
    moved = dict(old, id="A")
    created = dict(old, id="Z")
    mover, _ = mock_drive(
        listing(old),
        listing(dict(moved, name="source")),
        response(moved),
        response({}),
    )
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(old),
        error_response(404, "notFound"),
        response(created),
        listing(moved, created),
        response(moved),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir/item")
    threads = drive.auth.thread_local
    writer_http = threads.http

    def rename_before_update_reply(request):
        if request[1] == "PATCH" and urlsplit(request[0]).path.endswith(
            "/files/B"
        ):
            threads.http = mover.auth.thread_local.http
            try:
                fs.mv("root/dir/source", "root/dir/item")
            finally:
                threads.http = writer_http

    writer_http.on_request = rename_before_update_reply
    fs.pipe_file("root/dir/item", b"first")
    before = len(requests)
    fs.pipe_file("root/dir/item", b"second")
    assert sent(requests[before:]) == [("GET", "files"), ("PATCH", "A")]


def test_copy_beside_a_cached_folder_rechecks_the_previous_file(mock_drive):
    old = dict(WRITTEN_FILE, id="A", parents=["D"])
    copied = dict(old, id="C")
    directory = folder("item", "Z")
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(old),
        listing(directory),
        listing(dict(old, name="source", id="S")),
        response(copied),
        listing(directory, copied),
        response(copied),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir/item")
    fs.ls("root/dir")
    fs.cp_file("root/dir/source", "root/dir/item")
    before = len(requests)
    fs.pipe_file("root/dir/item", b"update")
    assert sent(requests[before:]) == [("GET", "files"), ("PATCH", "C")]


@pytest.mark.parametrize("read_first", [False, True])
@pytest.mark.parametrize("old_ids", [(), ("B",), ("B", "C")])
def test_write_after_rename_with_hidden_parent_rechecks_the_surviving_id(
    mock_drive,
    read_first,
    old_ids,
):
    source = dict(WRITTEN_FILE, name="source", id="A")
    old = [dict(WRITTEN_FILE, id=i, parents=["P"]) for i in old_ids]
    moved = dict(source, name="item")
    placed = dict(moved, parents=["Q"])
    drive, requests = mock_drive(
        listing(folder("dup", "P"), folder("dup", "Q")),
        listing(*old),
        listing(source),
        response(moved),
        *([response(dict(old[0], trashed=True))] if old else []),
        *([listing(moved, *old[1:])] if read_first else []),
        listing(placed, *old[1:]),
        response(placed),
    )
    fs = filesystem(drive)
    fs.mv("root/dup/source", "root/dup/item")
    if read_first:
        assert fs.exists("root/dup/item")
    before = len(requests)
    fs.pipe_file("root/dup/item", b"write")
    assert sent(requests[before:]) == [("GET", "files"), ("PATCH", "A")]


@pytest.mark.parametrize("recursive", [False, True])
def test_rm_with_two_spellings_of_a_file_deletes_it_once(
    mock_drive, recursive
):
    lookups = [listing(NOTE)] * (2 if recursive else 1)
    drive, requests = mock_drive(*lookups, response({}))
    fs = filesystem(drive)
    fs.rm(
        ["gdrive:///note", "root//note"],
        recursive=recursive,
        maxdepth=1 if recursive else None,
    )
    assert sent(requests) == [("GET", "files")] * len(lookups) + [
        ("PATCH", NOTE["id"])
    ]


@pytest.mark.parametrize(
    ("recursive", "maxdepth"),
    [(False, None), (True, 1), (True, None)],
    ids=["non-recursive", "bounded", "unbounded"],
)
def test_rm_refreshes_a_glob_expanded_mount_before_deleting_children(
    mock_drive, recursive, maxdepth
):
    drive, requests = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE, "parents": ["root"]}),
        listing(NOTE),  # Refuse removal of a non-empty folder.
        response({"mimeType": FOLDER_MIME_TYPE, "parents": ["root"]}),
        listing(NOTE),
        response(
            {
                "trashed": True,
                "mimeType": FOLDER_MIME_TYPE,
                "parents": ["root"],
            }
        ),
    )
    fs = filesystem(drive, "D", trash_only=False)
    with pytest.raises(OSError) as caught:
        fs.rm_file("D")
    assert caught.value.errno == errno.ENOTEMPTY
    with pytest.raises(FileNotFoundError):
        fs.rm("D/**", recursive=recursive, maxdepth=maxdepth)
    assert sent(requests) == [
        ("GET", "D"),
        ("GET", "files"),
        ("GET", "D"),
        ("GET", "files"),
        ("GET", "D"),
    ]


def test_rm_of_a_sibling_checks_that_a_file_mount_exists(mock_drive):
    drive, requests = mock_drive(
        listing(dict(NOTE, name="data.csv", id="A")),
        listing(dict(NOTE, name="other", id="B")),
        response({}),
    )
    filesystem(drive, "root/data.csv").rm("root/other")
    assert sent(requests)[-1] == ("PATCH", "B")


def test_rm_allows_orphaned_non_root_folder_after_canonical_root_check(
    mock_drive,
):
    drive, requests = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE, "spaces": ["drive"]}),
        response({"id": "0ACanonicalRoot"}),
        listing(),
        response({}),
    )
    filesystem(drive, "SharedWithMeID", trash_only=False).rm_file(
        "SharedWithMeID"
    )
    assert [r[1] for r in requests] == ["GET", "GET", "GET", "DELETE"]


@pytest.mark.parametrize(
    "custom_expand", [False, True], ids=["default-glob", "custom-expand"]
)
def test_rm_glob_rejects_trashed_bare_file_id(
    mock_drive, monkeypatch, custom_expand
):
    file_meta = {"mimeType": "text/plain", "parents": ["root"]}
    drive, requests = mock_drive(
        response(file_meta),
        response(dict(file_meta, trashed=True)),
    )
    fs = filesystem(drive, "FileID", trash_only=False)
    assert fs.exists("FileID")
    if custom_expand:
        monkeypatch.setattr(
            fs, "expand_path", lambda *args, **kwargs: ["FileID"]
        )
    with pytest.raises(FileNotFoundError):
        fs.rm("FileID/**", recursive=True)
    assert [r[1] for r in requests] == ["GET", "GET"]


@pytest.mark.parametrize("disappeared", [False, True])
def test_bounded_rm_refuses_ambiguous_or_missing_child(
    mock_drive, disappeared
):
    parent = listing(folder("dir", "D"))
    children = listing(
        *(dict(folder("sub", i), parents=["D"]) for i in ("A", "B"))
    )
    drive, requests = mock_drive(
        parent, children, listing() if disappeared else children
    )
    error = FileNotFoundError if disappeared else FileExistsError
    with pytest.raises(error) as caught:
        filesystem(drive).rm("root/dir", recursive=True, maxdepth=1)
    assert caught.value.filename == "root/dir/sub"
    if not disappeared:
        assert "Ambiguous Drive path" in str(caught.value)
    assert sent(requests) == [("GET", "files")] * 3


def test_bounded_rm_100_files_reuses_verified_listed_children(mock_drive):
    files = [
        {
            "id": f"F{i:03d}",
            "name": f"file-{i:03d}.txt",
            "mimeType": "text/plain",
            "parents": ["D"],
        }
        for i in range(100)
    ]
    drive, requests = mock_drive(
        listing(folder("dir", "D")),  # expand_path resolves dir
        listing(*files),  # expand_path lists all 100 children in one call
        *[response({}) for _ in range(100)],  # 100 child removals
        listing(),  # _check_empty_folder on D
        response({}),  # remove D
    )
    filesystem(drive).rm("root/dir", recursive=True, maxdepth=1)
    list_requests = [
        req for req in requests if req[1] == "GET" and "q" in query(req)
    ]
    patch_requests = [req for req in requests if req[1] == "PATCH"]
    assert len(list_requests) == 3
    assert len(patch_requests) == 101
    assert len(requests) == 104


def test_bounded_rm_looks_up_each_child_after_an_incomplete_listing(
    mock_drive,
):
    note = dict(NOTE, parents=["D"])
    # A folder with two parents makes the listing incomplete.
    sub = dict(folder("sub", "S"), parents=["D", "OTHER"])
    parent = listing(folder("dir", "D"))
    drive, requests = mock_drive(
        parent,
        listing(sub, note),
        listing(note),
        listing(sub),
        response({}),
        listing(),
        response({}),
        listing(),
        response({}),
    )
    filesystem(drive).rm("root/dir", recursive=True, maxdepth=1)
    assert [path for method, path in sent(requests) if method == "PATCH"] == [
        "S",
        NOTE["id"],
        "D",
    ]


def test_write_after_bounded_rm_creates_a_new_file(mock_drive):
    parent = listing(folder("dir", "D"))
    note = dict(NOTE, parents=["D"])
    sub = dict(folder("sub", "S"), parents=["D"])
    drive, requests = mock_drive(
        parent,
        listing(note),
        listing(note, sub),
        listing({"id": "deep"}),  # sub is not empty, so dir stays.
        response({}),
        listing(sub),
        response(dict(NOTE, id="C")),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir/note")
    fs.rm("root/dir", recursive=True, maxdepth=1)
    fs.pipe_file("root/dir/note", b"new")
    assert [r for r in sent(requests) if r[0] != "GET"] == [
        ("PATCH", "A"),
        ("POST", "files"),
    ]


def test_bounded_rm_of_a_glob_and_a_name_removes_both_same_name_files(
    mock_drive,
):
    both = listing(*(dict(NOTE, id=i, parents=["D"]) for i in "AB"))
    parent = listing(folder("dir", "D"))
    drive, requests = mock_drive(
        parent,  # The glob.
        both,
        both,
        response({}),
        response({}),
        listing(),
        response({}),
    )
    filesystem(drive).rm(
        ["root/d*", "root/dir/note"], recursive=True, maxdepth=1
    )
    assert sent(requests)[3:5] == [("PATCH", "B"), ("PATCH", "A")]


def test_write_after_failed_rm_overtaken_by_first_write_replaces_file(
    mock_drive,
):
    written = dict(WRITTEN_FILE, parents=["D"])
    first_request = iter([True])

    def write_first(request):
        if next(first_request, False):
            fs.pipe_file("root/dir/item", b"first")

    drive, requests = mock_drive(
        listing(),  # The write finds no "dir".
        response(folder("dir", "D")),
        response(written),
        listing(),  # The late answer to the lookup made by rm().
        response(written),
        on_request=write_first,
    )
    fs = filesystem(drive)
    with pytest.raises(FileNotFoundError):
        fs.rm("root/dir/old")

    fs.pipe_file("root/dir/item", b"second")

    assert sent(requests)[-1] == ("PATCH", "A")


@pytest.mark.parametrize("replacement_is_folder", [False, True])
def test_write_after_removing_replacement_does_not_overwrite_renamed_file(
    mock_drive, replacement_is_folder
):
    replacement = (
        folder("note", "B")
        if replacement_is_folder
        else dict(NOTE, id="B", parents=["root"])
    )
    drive, requests = mock_drive(
        response(dict(NOTE, parents=["root"])),
        listing(replacement),
        *([listing()] if replacement_is_folder else []),  # Check emptiness.
        response({}),
        *([] if replacement_is_folder else [listing()]),  # Recheck the name.
        response(dict(NOTE, id="C")),
    )
    fs = filesystem(drive)
    fs.pipe_file("root/note", b"old")
    if replacement_is_folder:
        fs.rmdir("root/note")
    else:
        fs.rm("root/n*")
    fs.pipe_file("root/note", b"new")
    assert [r for r in sent(requests) if r[0] != "GET"] == [
        ("POST", "files"),
        ("PATCH", "B"),
        ("POST", "files"),
    ]


def _drive_file(name, item_id, *parents, mime_type="text/plain"):
    item = {"id": item_id, "name": name, "mimeType": mime_type}
    if parents:
        item["parents"] = list(parents)
    return item


@pytest.mark.parametrize(
    "operand", ["D/a.txt", "D/*.txt", ["D/a.txt", "D/b.txt"]]
)
def test_rm_cannot_select_children_of_a_trashed_mount(mock_drive, operand):
    drive, requests = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE}),
        response({"mimeType": FOLDER_MIME_TYPE, "trashed": True}),
    )
    fs = filesystem(drive, "D", trash_only=False)
    assert fs.isdir("D")
    with pytest.raises(FileNotFoundError):
        fs.rm(operand)
    assert sent(requests) == [("GET", "D"), ("GET", "D")]


@pytest.mark.parametrize(
    "operand", ["root/dir/*", ["root/dir/a", "root/dir/b"]]
)
@pytest.mark.parametrize("trash_only", [True, False])
def test_rm_follows_selected_id_when_file_moves(
    mock_drive, operand, trash_only
):
    live = {"A": "dir/a", "B": "dir/b"}

    def move_and_replace(request):
        if request[1] in {"PATCH", "DELETE"}:
            item_id = urlsplit(request[0]).path.rsplit("/", 1)[-1]
            del live[item_id]
            if item_id == "B":
                live["A"] = "archive/a"
                live["replacement"] = "dir/a"

    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(_drive_file("a", "A", "D"), _drive_file("b", "B", "D")),
        response({}),
        response({}),
        on_request=move_and_replace,
    )
    filesystem(drive, trash_only=trash_only).rm(operand)
    method = "PATCH" if trash_only else "DELETE"
    assert sent(requests) == [
        ("GET", "files"),
        ("GET", "files"),
        (method, "B"),
        (method, "A"),
    ]
    assert live == {"replacement": "dir/a"}


def test_rm_names_below_two_folders_of_one_name_removes_the_lowest_ids(
    mock_drive,
):
    folders = listing(folder("dir", "D2"), folder("dir", "D1"))
    a1, a2 = _drive_file("a", "A1", "D1"), _drive_file("a", "A2", "D2")
    drive, requests = mock_drive(
        folders,
        listing(_drive_file("b", "B", "D1")),
        response({}),
        listing(a2, a1),
        response({}),
    )
    filesystem(drive).rm(["root/dir/a", "root/dir/b"])
    assert sent(requests)[2::2] == [("PATCH", "B"), ("PATCH", "A1")]


def test_rm_list_skips_a_sibling_that_differs_only_in_case(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(*(_drive_file(n, f"ID-{n}", "D") for n in "aAb")),
        response({}),
        response({}),
    )
    filesystem(drive).rm(["root/dir/a", "root/dir/b"])
    assert sent(requests)[2:] == [("PATCH", "ID-b"), ("PATCH", "ID-a")]


def test_rm_batch_reuses_listed_folders_but_selects_current_files(mock_drive):
    # DVC lists a remote before passing a list of unused objects to rm().
    mount = response({"mimeType": FOLDER_MIME_TYPE, "parents": ["root"]})
    drive, requests = mock_drive(
        mount,
        listing(folder("files", "P")),
        listing(folder("md5", "M")),
        listing(folder("aa", "A"), folder("bb", "B")),
        listing(_drive_file("x", "old", "A"), _drive_file("y", "Y", "B")),
        mount,
        listing(_drive_file("x", "new", "A")),
        listing(_drive_file("y", "Y", "B")),
        response({}),
        response({}),
    )
    fs = filesystem(drive, "D")
    paths = fs.find("D/files/md5")
    before = len(requests)
    fs.rm(paths)
    assert sent(requests[before:]) == [
        ("GET", "D"),
        ("GET", "files"),
        ("GET", "files"),
        ("PATCH", "Y"),
        ("PATCH", "new"),
    ]
    for req, parent in zip(requests[before + 1 : before + 3], "AB"):
        assert f"'{parent}' in parents" in query(req)["q"][0]


def test_rm_glob_respects_explicit_parent_invalidation(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dir", "old")),
        listing(folder("dir", "new")),
        listing(_drive_file("note", "N", "new")),
        response({}),
    )
    fs = filesystem(drive)
    assert fs.isdir("root/dir")
    fs.invalidate_cache("root/dir")
    fs.rm("root/dir/*")
    assert "'new' in parents" in query(requests[2])["q"][0]
    assert sent(requests)[3:] == [("PATCH", "N")]


def test_rm_batch_shares_cached_ancestors_and_splits_long_queries(
    mock_drive,
):
    files = [_drive_file(f"f{i:02d}", f"F{i}", "A") for i in range(51)]
    drive, requests = mock_drive(
        listing(folder("files", "P")),
        listing(folder("md5", "M")),
        listing(folder("aa", "A")),
        listing(*files[:50]),
        listing(*files[50:]),
        listing(folder("bb", "B")),
        listing(_drive_file("other", "Z", "B")),
        *[response({}) for _ in range(52)],
    )
    paths = [f"root/files/md5/aa/{f['name']}" for f in files]
    filesystem(drive).rm([*paths, "root/files/md5/bb/other"])
    queries = [query(req)["q"][0] for req in requests[:7]]
    assert [q.count("name=") for q in queries] == [1, 1, 1, 50, 1, 1, 1]
    assert "'M' in parents" in queries[2] and "'M' in parents" in queries[5]
    assert sent(requests[7:]) == [
        ("PATCH", "Z"),
        *(("PATCH", f["id"]) for f in reversed(files)),
    ]


def test_rm_batches_literal_siblings_alongside_a_glob(mock_drive):
    drive, requests = mock_drive(
        listing(folder("other", "O")),
        listing(_drive_file("x", "X", "O")),
        listing(folder("dir", "D")),
        listing(_drive_file("a", "A", "D"), _drive_file("b", "B", "D")),
        response({}),
        response({}),
        response({}),
    )
    filesystem(drive).rm(["root/dir/a", "root/dir/b", "root/other/x*"])
    assert sent(requests) == [("GET", "files")] * 4 + [
        ("PATCH", "X"),
        ("PATCH", "B"),
        ("PATCH", "A"),
    ]
    lookup = query(requests[3])["q"][0]
    assert "name='a'" in lookup and "name='b'" in lookup


@pytest.mark.parametrize(
    "target", ["root/dir/*", ["root/dir/a", "root/dir/keep"]]
)
def test_rm_honors_custom_rm_file(mock_drive, target):
    class ProtectedFS(GDriveFileSystem):
        def rm_file(self, path):
            if path == "root/dir/keep":
                raise PermissionError(path)
            super().rm_file(path)

    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(_drive_file("a", "A", "D"), _drive_file("keep", "K", "D")),
    )
    fs = ProtectedFS("root", google_auth=drive.auth, skip_instance_cache=True)
    with pytest.raises(PermissionError, match="root/dir/keep"):
        fs.rm(target)
    assert all(method == "GET" for _, method, *_ in requests)


@pytest.mark.parametrize(
    ("existing", "exc_type", "expected_errno"),
    [
        pytest.param(
            [dict(WRITTEN_FILE, name="dir", id="A")],
            NotADirectoryError,
            errno.ENOTDIR,
            id="file-only",
        ),
        pytest.param(
            [dict(WRITTEN_FILE, name="dir", id="A"), folder("dir", "Z")],
            FileExistsError,
            errno.EEXIST,
            id="file-sorts-first",
        ),
        pytest.param(
            [folder("dir", "E")],
            FileExistsError,
            errno.EEXIST,
            id="folder-only",
        ),
        pytest.param(
            [folder("dir", "B"), dict(WRITTEN_FILE, name="dir", id="F")],
            FileExistsError,
            errno.EEXIST,
            id="folder-sorts-first",
        ),
    ],
)
def test_mv_folder_into_dir_with_existing_target_raises(
    mock_drive, existing, exc_type, expected_errno
):
    drive, requests = mock_drive(
        listing(folder("dst", "DST")),
        listing(folder("dir", "SRC")),
        listing(*existing),
    )
    with pytest.raises(exc_type) as error:
        filesystem(drive).mv("root/dir", "root/dst")
    assert (error.value.errno, error.value.filename) == (
        expected_errno,
        "root/dst/dir",
    )
    assert all(method == "GET" for _, method, *_ in requests)


@pytest.mark.parametrize("target", ["root/dir2", "root/dir2/"])
def test_mv_of_a_folder_to_a_longer_name_renames_it(mock_drive, target):
    drive, requests = mock_drive(
        listing(), listing(folder("dir", "D")), response(folder("dir2", "D"))
    )
    filesystem(drive).mv("root/dir", target)
    assert sent(requests)[-1] == ("PATCH", "D")


def test_write_after_an_interrupted_mv_looks_the_old_path_up(mock_drive):
    def interrupt(request):
        if request[1] == "PATCH":
            raise KeyboardInterrupt

    drive, requests = mock_drive(
        listing(),
        listing(TEXT_FILE),
        listing(),
        response(TEXT_FILE),
        on_request=interrupt,
    )
    fs = filesystem(drive)
    with pytest.raises(KeyboardInterrupt):
        fs.mv("root/a.txt", "root/b.txt")
    fs.pipe_file("root/a.txt", b"new")
    assert sent(requests)[2:] == [("GET", "files"), ("POST", "files")]


@pytest.mark.parametrize("trash_only", [True, False])
def test_mv_of_a_file_trashed_after_its_lookup_keeps_the_old_target(
    mock_drive, trash_only
):
    drive, requests = mock_drive(
        listing(dict(TEXT_FILE, id="B", name="b.txt")),
        listing(TEXT_FILE),
        response(dict(TEXT_FILE, name="b.txt", trashed=True)),
    )
    fs = filesystem(drive, trash_only=trash_only)
    with pytest.raises(FileNotFoundError, match="trash"):
        fs.mv("root/a.txt", "root/b.txt")
    assert sent(requests)[2:] == [("PATCH", "A")]


@pytest.mark.parametrize("depth", [1, 2])
def test_mv_into_a_deleted_cached_folder_looks_it_up_again(mock_drive, depth):
    path = "root" + "/dir" * depth
    folders = [listing(folder("dir", f"D{i}")) for i in range(depth)]
    drive, _ = mock_drive(
        *folders,
        listing(TEXT_FILE),
        error_response(404, "notFound"),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.exists(path)
    with pytest.raises(FileNotFoundError):
        fs.mv("root/a.txt", path)
    assert not fs.exists(path)


def test_mv_does_not_remove_a_file_from_a_replaced_folder(mock_drive):
    def replace_folder(request):
        if "name='a.txt'" in query(request).get("q", [""])[0]:
            fs.invalidate_cache("root/dir")

    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(dict(WRITTEN_FILE, id="old", parents=["D"])),
        listing(dict(TEXT_FILE, id="source")),
        listing(folder("dir", "N")),
        response({"parents": ["RealRoot"]}),
        response(dict(WRITTEN_FILE, id="source", parents=["N"])),
        response({}),
        on_request=replace_folder,
    )
    fs = filesystem(drive)
    fs.mv("root/a.txt", "root/dir/item")
    assert [(m, p) for m, p in sent(requests) if m != "GET"] == [
        ("PATCH", "source")
    ]


def test_mv_of_a_missing_path_onto_itself_raises_file_not_found(mock_drive):
    drive, requests = mock_drive(listing())
    with pytest.raises(FileNotFoundError) as error:
        filesystem(drive).mv("root/missing", "root/missing")
    assert (error.value.errno, error.value.filename) == (
        errno.ENOENT,
        "root/missing",
    )
    assert sent(requests) == [("GET", "files")]


def test_mv_of_a_bare_file_id_onto_itself_changes_nothing(mock_drive):
    drive, requests = mock_drive(
        response({"id": "FileID", "mimeType": "text/plain"})
    )
    filesystem(drive, "FileID").mv("FileID", "FileID")
    assert sent(requests) == [("GET", "FileID")]


def test_mv_to_a_bare_file_id_with_trailing_slash_refuses_self_move(
    mock_drive,
):
    drive, requests = mock_drive(
        response({"id": "FileID", "mimeType": "text/plain"})
    )
    with pytest.raises(NotADirectoryError) as exc:
        filesystem(drive, "FileID").mv("FileID", "FileID/")
    assert exc.value.filename == "FileID"
    assert sent(requests) == [("GET", "FileID")]


def test_mv_of_a_missing_bare_file_id_onto_itself_raises_file_not_found(
    mock_drive,
):
    drive, requests = mock_drive(error_response(404, "notFound"))
    with pytest.raises(FileNotFoundError) as error:
        filesystem(drive, "FileID").mv("FileID", "FileID")
    assert (error.value.errno, error.value.filename) == (
        errno.ENOENT,
        "FileID",
    )
    assert sent(requests) == [("GET", "FileID")]


@pytest.mark.parametrize(
    ("mount_id", "mime_type", "exc_type", "expected_errno", "filename"),
    [
        pytest.param(
            "FileID",
            "text/plain",
            NotADirectoryError,
            errno.ENOTDIR,
            "FileID",
            id="bare-file-mount",
        ),
        pytest.param(
            "FolderID",
            FOLDER_MIME_TYPE,
            OSError,
            errno.EINVAL,
            "FolderID/sub",
            id="bare-folder-mount",
        ),
    ],
)
def test_mv_of_bare_mount_into_child_path_raises(
    mock_drive, mount_id, mime_type, exc_type, expected_errno, filename
):
    drive, requests = mock_drive(
        response({"id": mount_id, "mimeType": mime_type, "parents": ["P"]})
    )
    with pytest.raises(exc_type) as error:
        filesystem(drive, mount_id).mv(mount_id, f"{mount_id}/sub")
    assert (error.value.errno, error.value.filename) == (
        expected_errno,
        filename,
    )
    assert sent(requests) == [("GET", mount_id)]


def test_mv_into_bare_folder_id(mock_drive):
    drive, requests = mock_drive(
        response({"id": "FolderID", "mimeType": FOLDER_MIME_TYPE}),
        listing(folder("sub", "D")),
        listing(dict(NOTE, id="N", parents=["D"])),
        listing(),
        response({"parents": ["D"]}),
        response({"id": "N", "name": "note", "parents": ["FolderID"]}),
    )
    filesystem(drive, "FolderID").mv("FolderID/sub/note", "FolderID")
    assert sent(requests)[-1] == ("PATCH", "N")
    assert query(requests[-1])["addParents"] == ["FolderID"]


def test_mv_between_paths_to_the_same_file_never_deletes_it(mock_drive):
    shared = dict(TEXT_FILE, parents=["P", "Q"])
    drive, requests = mock_drive(
        listing(folder("b", "Q")),
        listing(shared),
        listing(folder("a", "P")),
        listing(shared),
    )
    filesystem(drive, trash_only=False).mv("root/a/a.txt", "root/b/a.txt")
    assert sent(requests) == [("GET", "files")] * 4


@pytest.mark.parametrize("target", ["root/a.txt/", "root/b.txt/"])
def test_mv_trailing_slash_refuses_file_destination(mock_drive, target):
    drive, requests = mock_drive(
        listing(dict(TEXT_FILE, name=target.split("/")[1]))
    )
    with pytest.raises(NotADirectoryError) as exc:
        filesystem(drive, trash_only=False).mv("root/a.txt", target)
    assert exc.value.filename == target.rstrip("/")
    assert sent(requests) == [("GET", "files")]


def test_mv_file_to_missing_directory_with_slash_keeps_source(mock_drive):
    drive, requests = mock_drive(listing(), listing(TEXT_FILE))
    with pytest.raises(NotADirectoryError) as exc:
        filesystem(drive).mv("root/a.txt", "root/new/")
    assert exc.value.filename == "root/new"
    assert sent(requests) == [("GET", "files"), ("GET", "files")]


def test_mv_to_bare_file_id_raises_not_a_directory(mock_drive):
    drive, requests = mock_drive(
        response({"id": "FileID", "mimeType": "text/plain"})
    )
    with pytest.raises(NotADirectoryError) as error:
        filesystem(drive, "FileID").mv("FileID/child", "FileID")
    assert (error.value.errno, error.value.filename) == (
        errno.ENOTDIR,
        "FileID",
    )
    assert sent(requests) == [("GET", "FileID")]


@pytest.mark.parametrize("root", ["root", "appDataFolder"])
def test_mv_of_a_drive_root_raises_before_any_request(mock_drive, root):
    drive, requests = mock_drive()
    fs = filesystem(drive, root)
    for target in (f"{root}/sub", root):
        with pytest.raises(PermissionError, match="Drive root") as error:
            fs.mv(root, target)
        assert (error.value.errno, error.value.filename) == (errno.EPERM, root)
    assert not requests


def test_mv_of_a_shared_drive_root_raises_permission_error(mock_drive):
    drive, requests = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE, "driveId": "SharedID"})
    )
    with pytest.raises(PermissionError, match="Drive root") as error:
        filesystem(drive, "SharedID").mv("SharedID", "SharedID/sub")
    assert (error.value.errno, error.value.filename) == (
        errno.EPERM,
        "SharedID",
    )
    assert sent(requests) == [("GET", "SharedID")]


@pytest.mark.parametrize(
    "dest", ["root/dir/sub", "root/dir/a/b", "gdrive:///dir/sub/"]
)
def test_mv_folder_into_descendant_raises_einval(mock_drive, dest):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(),
    )
    with pytest.raises(OSError) as error:
        filesystem(drive).mv("root/dir", dest)
    assert error.value.errno == errno.EINVAL
    assert all(method == "GET" for _, method, *_ in requests)


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
def test_mv_folder_into_existing_descendant_folder_raises_einval(
    mock_drive, warm
):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(dict(folder("sub", "S"), parents=["D"])),
    )
    fs = filesystem(drive)
    before = None
    if warm:
        assert fs.exists("root/dir/sub")
        before = len(requests)
    with pytest.raises(OSError) as error:
        fs.mv("root/dir", "root/dir/sub")
    assert error.value.errno == errno.EINVAL
    if before is not None:
        assert len(requests) == before
    assert all(method == "GET" for _, method, *_ in requests)


def test_mv_missing_source_into_descendant_raises_file_not_found(mock_drive):
    drive, requests = mock_drive(listing(), listing())
    with pytest.raises(FileNotFoundError) as error:
        filesystem(drive).mv("root/a", "root/a/b")
    assert (error.value.errno, error.value.filename) == (
        errno.ENOENT,
        "root/a",
    )
    assert all(method == "GET" for _, method, *_ in requests)


@pytest.mark.parametrize(
    ("dest", "existing_sub", "expected_name", "expected_parent"),
    [
        pytest.param("root/a/b", None, "b", "Z", id="rename-inside-folder"),
        pytest.param(
            "root/a/sub",
            dict(folder("sub", "S"), parents=["Z"]),
            "a",
            "S",
            id="move-into-subfolder",
        ),
    ],
)
def test_mv_lower_id_file_sharing_name_with_folder_into_descendant_succeeds(
    mock_drive, dest, existing_sub, expected_name, expected_parent
):
    a_file = dict(WRITTEN_FILE, name="a", id="A", parents=["root"])
    a_dir = folder("a", "Z")
    moved = dict(a_file, name=expected_name, parents=[expected_parent])
    responses = [
        listing(a_file, a_dir),
        listing(existing_sub) if existing_sub is not None else listing(),
        listing(a_file, a_dir),
        *([listing()] if existing_sub is not None else []),
        response({"parents": ["RealRoot"]}),
        response(moved),
    ]
    drive, requests = mock_drive(*responses)
    filesystem(drive).mv("root/a", dest)
    patches = [
        (urlsplit(uri).path, json.loads(body))
        for uri, method, body, _ in requests
        if method == "PATCH"
    ]
    assert len(patches) == 1
    assert patches[0][0].endswith("/files/A")
    if expected_name != "a":
        assert patches[0][1]["name"] == expected_name
    assert query(requests[-1])["addParents"] == [expected_parent]


def test_mv_file_into_own_path_prefix_without_folder_raises_not_a_directory(
    mock_drive,
):
    a_file = dict(WRITTEN_FILE, name="a", id="A", parents=["root"])
    drive, requests = mock_drive(
        listing(a_file),
        listing(a_file),
        listing(a_file),
    )
    with pytest.raises(NotADirectoryError) as error:
        filesystem(drive).mv("root/a", "root/a/b")
    assert (error.value.errno, error.value.filename) == (
        errno.ENOTDIR,
        "root/a",
    )
    assert all(method == "GET" for _, method, *_ in requests)


INTO_SUB = [listing(folder("sub", "D")), listing(TEXT_FILE), listing()]


@pytest.mark.parametrize(
    ("target", "answers"),
    [
        ("root/b.txt", [listing(), listing(TEXT_FILE)]),
        ("root/sub", INTO_SUB),
        (
            "root/sub",
            # The last 404 answers the check that the source still exists.
            [
                *INTO_SUB,
                response({"parents": ["P"]}),
                error_response(404, "notFound"),
            ],
        ),
    ],
    ids=["rename", "parents read", "move"],
)
def test_mv_of_a_source_removed_after_its_lookup_raises_file_not_found(
    mock_drive, target, answers
):
    drive, requests = mock_drive(*answers, error_response(404, "notFound"))
    with pytest.raises(FileNotFoundError) as error:
        filesystem(drive).mv("root/a.txt", target)
    assert (error.value.errno, error.value.filename) == (
        errno.ENOENT,
        "root/a.txt",
    )
    assert len(requests) == len(answers) + 1


def test_mv_404_for_missing_destination_parent_rechecks_the_folder(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(TEXT_FILE),
        listing(),
        response({"parents": ["canonical-root"]}),
        error_response(404, "notFound"),
        response({"id": "A"}),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir")
    with pytest.raises(FileNotFoundError) as exc:
        fs.mv("root/a.txt", "root/dir")
    assert exc.value.filename == "root/dir"
    assert not fs.exists("root/dir")
    assert sent(requests)[-3:] == [
        ("PATCH", "A"),
        ("GET", "A"),
        ("GET", "files"),
    ]


def test_mv_404_on_retry_rechecks_source_before_next_write(
    mock_drive, monkeypatch
):
    monkeypatch.setattr("time.sleep", lambda _: None)
    drive, requests = mock_drive(
        *INTO_SUB,
        response({"parents": ["canonical-root"]}),
        error_response(500, "backendError"),
        error_response(404, "notFound"),
        response({"id": "A"}),
        listing(),
        response(dict(TEXT_FILE, id="new")),
    )
    fs = filesystem(drive)
    with pytest.raises(FileNotFoundError):
        fs.mv("root/a.txt", "root/sub")
    fs.pipe_file("root/a.txt", b"new")
    assert sent(requests)[-2:] == [("GET", "files"), ("POST", "files")]


def test_mv_404_on_cached_folder_evicts_stale_directory_cache(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(),
        error_response(404, "notFound"),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir")
    with pytest.raises(FileNotFoundError) as error:
        fs.mv("root/dir", "root/renamed")
    assert (error.value.errno, error.value.filename) == (
        errno.ENOENT,
        "root/dir",
    )
    assert not fs.exists("root/dir")
    assert len(requests) == 4


class _StatefulDriveHttp:
    """Minimal thread-safe Drive HTTP backend for concurrent move/cleanup tests."""

    def __init__(self, items, *, copy_id="C", on_request=None):
        self.lock = Lock()
        self.items = {item_id: dict(item) for item_id, item in items.items()}
        self.next_ids = [copy_id, "N1", "N2", "N3"]
        self.on_request = on_request
        self.requests: list[tuple[str, str, dict | None]] = []

    def request(self, uri, method="GET", body=None, headers=None, **kwargs):
        url = urlsplit(uri)
        path = url.path
        if path.endswith("/files/generateIds"):
            with self.lock:
                ids = list(self.next_ids)
                self.next_ids.clear()
            return Response({"status": "200"}), json.dumps({"ids": ids})
        payload = None
        if isinstance(body, (bytes, str)):
            text = body.decode() if isinstance(body, bytes) else body
            stripped = text.strip()
            if stripped.startswith("{"):
                payload = json.loads(stripped)
            elif method == "POST" and path.endswith("/files"):
                match = re.search(r"\{[^\r\n]+\}", text)
                if match is not None:
                    payload = json.loads(match.group(0))
        if self.on_request is not None:
            override = self.on_request(method, path, payload)
            if override is not None:
                return override
        with self.lock:
            self.requests.append((method, path, payload))
            if method == "GET" and path.endswith("/files"):
                q = parse_qs(url.query).get("q", [""])[0]
                parents = set(re.findall(r"'([^']+)' in parents", q))
                names = set(re.findall(r"name='([^']+)'", q))
                matched = [
                    dict(item)
                    for item in self.items.values()
                    if not item.get("trashed")
                    and (not parents or bool(parents & set(item["parents"])))
                    and (not names or item["name"] in names)
                ]
                return Response({"status": "200"}), json.dumps(
                    {"files": matched}
                )
            if method == "POST" and path.endswith(("/copy", "/files")):
                new_id = payload.get("id") or self.next_ids.pop(0)
                new_item = {
                    "id": new_id,
                    "name": payload["name"],
                    "mimeType": "text/plain",
                    "parents": list(payload["parents"]),
                }
                self.items[new_id] = new_item
                return Response({"status": "200"}), json.dumps(dict(new_item))
            item_id = path.rsplit("/", 1)[-1]
            if method == "DELETE":
                if item_id not in self.items:
                    status, err_body = error_response(404, "notFound")
                    return Response(status), err_body.encode()
                del self.items[item_id]
                return Response({"status": "200"}), "{}"
            if method == "PATCH":
                item = self.items.get(item_id)
                if item is None:
                    status, err_body = error_response(404, "notFound")
                    return Response(status), err_body.encode()
                if payload:
                    if "name" in payload:
                        item["name"] = payload["name"]
                    if "trashed" in payload:
                        item["trashed"] = payload["trashed"]
                return Response({"status": "200"}), json.dumps(dict(item))
        raise AssertionError(f"Unexpected request: {method} {uri}")


def _stateful_fs(
    mock_drive,
    *,
    src_id="B",
    dst_id="A",
    copy_id="C",
    trash_only=True,
    on_request=None,
):
    http = _StatefulDriveHttp(
        {
            "D": dict(folder("dir", "D"), parents=["root"]),
            dst_id: dict(WRITTEN_FILE, name="dst", id=dst_id, parents=["D"]),
            src_id: dict(WRITTEN_FILE, name="src", id=src_id, parents=["D"]),
        },
        copy_id=copy_id,
        on_request=on_request,
    )
    drive, _ = mock_drive()
    drive.auth.thread_local.http = http
    fs = filesystem(drive, trash_only=trash_only)
    assert fs.exists("root/dir/dst")
    return fs, drive, http


def _run_during_replacement_cleanup(
    fs, drive, http, monkeypatch, operation, during_cleanup
):
    request = http.request

    def run_concurrent():
        drive.auth.thread_local.http = http
        during_cleanup()

    def pause_after_write(uri, method="GET", **kwargs):
        result = request(uri, method, **kwargs)
        if (
            method in {"POST", "PATCH"}
            and json.loads(result[1]).get("name") == "dst"
        ):
            # Drive has accepted the replacement but the caller has not
            # received the reply. A competing move can still save the old ID.
            monkeypatch.setattr(http, "request", request)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(run_concurrent).result(timeout=5)
        return result

    monkeypatch.setattr(http, "request", pause_after_write)
    getattr(fs, operation)("root/dir/src", "root/dir/dst")


@pytest.mark.parametrize("operation", ["mv", "cp_file"])
def test_replacement_in_a_different_parent_preserves_old_target(
    mock_drive, monkeypatch, operation
):
    fs, _, http = _stateful_fs(mock_drive, trash_only=False)
    lookup = fs._lookup_replacement

    def replace_parent(path):
        # mv looks up the target first. cp_file selects the parent first.
        if operation == "mv":
            match = lookup(path)
        fs.invalidate_cache("root/dir")
        http.items["D"]["name"] = "former"
        http.items["N"] = dict(folder("dir", "N"), parents=["root"])
        http.items["S"] = dict(WRITTEN_FILE, name="src", id="S", parents=["N"])
        http.items["T"] = dict(WRITTEN_FILE, name="dst", id="T", parents=["N"])
        return match if operation == "mv" else lookup(path)

    monkeypatch.setattr(fs, "_lookup_replacement", replace_parent)
    getattr(fs, operation)("root/dir/src", "root/dir/dst")
    assert "A" in http.items and "T" in http.items


@pytest.mark.parametrize("operation", ["mv", "cp_file"])
@pytest.mark.parametrize("trash_only", [True, False])
@pytest.mark.parametrize("rename_parent", [False, True])
def test_replacement_cleanup_coordinates_with_concurrent_move_of_old_target(
    mock_drive, monkeypatch, operation, trash_only, rename_parent
):
    fs, drive, http = _stateful_fs(mock_drive, trash_only=trash_only)
    parent = "root/renamed" if rename_parent else "root/dir"

    def save_old_target():
        if rename_parent:
            fs.mv("root/dir", parent)
        fs.mv(f"{parent}/dst", f"{parent}/saved")

    _run_during_replacement_cleanup(
        fs,
        drive,
        http,
        monkeypatch,
        operation,
        save_old_target,
    )

    # The moved file A must survive under its new name and never be deleted.
    assert "A" in http.items
    assert not http.items["A"].get("trashed")
    assert http.items["A"]["name"] == "saved"

    expected_dst_id = "B" if operation == "mv" else "C"
    assert not http.items[expected_dst_id].get("trashed")
    assert http.items[expected_dst_id]["name"] == "dst"

    # Verify cache consistency for both paths BEFORE any fresh lookup.
    before_saved_write = len(http.requests)
    fs.pipe_file(f"{parent}/saved", b"saved-v2")
    assert [
        (m, p.rsplit("/", 1)[-1])
        for m, p, _ in http.requests[before_saved_write:]
    ] == [("PATCH", "A")]

    before_dst_write = len(http.requests)
    fs.pipe_file(f"{parent}/dst", b"dst-v2")
    assert [
        (m, p.rsplit("/", 1)[-1])
        for m, p, _ in http.requests[before_dst_write:]
        if m != "GET"
    ] == [("PATCH", expected_dst_id)]

    assert fs._get_item_id(f"{parent}/saved") == "A"
    assert fs._get_item_id(f"{parent}/dst") == expected_dst_id
    assert not fs._item_busy
    assert not fs._item_left
    assert not fs._item_scopes


@pytest.mark.parametrize("operation", ["mv", "cp_file"])
@pytest.mark.parametrize("trash_only", [True, False])
def test_replacement_cleanup_waits_for_earlier_in_flight_move_of_old_target(
    mock_drive, operation, trash_only
):
    move_in_flight = Event()
    release_move = Event()

    def on_request(method, path, payload):
        if (
            method == "PATCH"
            and path.endswith("/A")
            and payload == {"name": "saved"}
        ):
            move_in_flight.set()
            assert release_move.wait(timeout=5)
        elif payload and payload.get("name") == "dst":
            release_move.set()

    fs, drive, http = _stateful_fs(
        mock_drive, trash_only=trash_only, on_request=on_request
    )

    def move_old_target():
        drive.auth.thread_local.http = http
        fs.mv("root/dir/dst", "root/dir/saved")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(move_old_target)
        assert move_in_flight.wait(timeout=5)
        getattr(fs, operation)("root/dir/src", "root/dir/dst")
        future.result(timeout=5)

    assert "A" in http.items
    assert not http.items["A"].get("trashed")
    assert http.items["A"]["name"] == "saved"
    expected_dst_id = "B" if operation == "mv" else "C"
    assert http.items[expected_dst_id]["name"] == "dst"
    assert not http.items[expected_dst_id].get("trashed")


@pytest.mark.parametrize("trash_only", [True, False])
def test_lost_move_response_preserves_the_moved_target(
    mock_drive, monkeypatch, trash_only
):
    def drop_response(method, path, payload):
        if (
            method == "PATCH"
            and path.endswith("/A")
            and payload == {"name": "saved"}
        ):
            http.items["A"]["name"] = "saved"
            raise ConnectionResetError

    monkeypatch.setattr("time.sleep", lambda delay: None)
    fs, drive, http = _stateful_fs(
        mock_drive, trash_only=trash_only, on_request=drop_response
    )

    def attempt_move():
        with pytest.raises(ConnectionResetError):
            fs.mv("root/dir/dst", "root/dir/saved")

    _run_during_replacement_cleanup(
        fs, drive, http, monkeypatch, "mv", attempt_move
    )
    assert http.items["A"]["name"] == "saved"
    assert not http.items["A"].get("trashed")


@pytest.mark.parametrize("trash_only", [True, False])
def test_failed_concurrent_move_does_not_suppress_replacement_cleanup(
    mock_drive, monkeypatch, trash_only
):
    def fail_rename(method, path, payload):
        if (
            method == "PATCH"
            and path.endswith("/A")
            and payload == {"name": "saved"}
        ):
            status, err_body = error_response(403, "forbidden")
            return Response(status), err_body.encode()
        return None

    fs, drive, http = _stateful_fs(
        mock_drive, trash_only=trash_only, on_request=fail_rename
    )

    def attempt_move():
        with pytest.raises(ApiRequestError):
            fs.mv("root/dir/dst", "root/dir/saved")

    _run_during_replacement_cleanup(
        fs, drive, http, monkeypatch, "mv", attempt_move
    )

    if trash_only:
        assert http.items["A"].get("trashed") is True
    else:
        assert "A" not in http.items
    assert fs._get_item_id("root/dir/dst") == "B"


@pytest.mark.parametrize("trash_only", [True, False])
def test_concurrent_move_waits_for_in_flight_cleanup_and_moves_replacement(
    mock_drive, monkeypatch, trash_only
):
    fs, drive, http = _stateful_fs(mock_drive, trash_only=trash_only)

    cleanup_started = Event()
    source_listed = Event()
    request = http.request

    def pause_during_removal(uri, method="GET", **kwargs):
        if method in {"PATCH", "DELETE"} and urlsplit(uri).path.endswith("/A"):
            cleanup_started.set()
            assert source_listed.wait(timeout=5)
        result = request(uri, method, **kwargs)
        if cleanup_started.is_set() and method == "GET":
            files = json.loads(result[1]).get("files", [])
            if any(item["id"] == "A" for item in files):
                source_listed.set()
        return result

    monkeypatch.setattr(http, "request", pause_during_removal)

    def move_from_dst():
        drive.auth.thread_local.http = http
        assert cleanup_started.wait(timeout=5)
        fs.mv("root/dir/dst", "root/dir/saved")

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(move_from_dst)
        fs.mv("root/dir/src", "root/dir/dst")
        future.result(timeout=5)

    # A was cleaned up and never renamed; surviving replacement B moved to saved.
    if trash_only:
        assert http.items["A"].get("trashed") is True
        assert http.items["A"]["name"] == "dst"
    else:
        assert "A" not in http.items
    assert not http.items["B"].get("trashed")
    assert http.items["B"]["name"] == "saved"
    assert fs._get_item_id("root/dir/saved") == "B"
    assert not fs.exists("root/dir/dst")


@pytest.mark.parametrize("operation", ["mv", "cp_file"])
def test_replacement_does_not_recache_replacement_moved_before_cache_update(
    mock_drive, monkeypatch, operation
):
    fs, drive, http = _stateful_fs(
        mock_drive,
        src_id="0",
        dst_id="A",
        copy_id="0" if operation == "cp_file" else "C",
    )
    _run_during_replacement_cleanup(
        fs,
        drive,
        http,
        monkeypatch,
        operation,
        lambda: fs.mv("root/dir/dst", "root/dir/saved"),
    )

    assert http.items["0"]["name"] == "saved"
    assert http.items["A"].get("trashed") is True

    # Writing to dst must create a new file rather than patching moved ID "0".
    before_write = len(http.requests)
    fs.pipe_file("root/dir/dst", b"fresh")
    writes = [
        (m, p.rsplit("/", 1)[-1])
        for m, p, _ in http.requests[before_write:]
        if m != "GET"
    ]
    assert writes == [("POST", "files")]
    assert http.items["0"]["name"] == "saved"


def test_reentrant_mv_during_replacement_cleanup_does_not_livelock(mock_drive):
    reentered = False

    def delete_with_reentrant_mv(method, path, payload):
        nonlocal reentered
        if method == "DELETE" and path.endswith("/A") and not reentered:
            reentered = True
            fs.mv("root/dir/dst", "root/dir/saved")

    fs, _, http = _stateful_fs(
        mock_drive, trash_only=False, on_request=delete_with_reentrant_mv
    )
    fs.mv("root/dir/src", "root/dir/dst")
    assert reentered
    assert "A" not in http.items
    assert http.items["B"]["name"] == "dst"


@pytest.mark.parametrize("operation", ["mv", "cp_file"])
@pytest.mark.parametrize("trash_only", [True, False])
def test_replacement_cleans_up_file_moved_into_destination_before_lookup(
    mock_drive, monkeypatch, operation, trash_only
):
    fs, drive, http = _stateful_fs(
        mock_drive, dst_id="O", trash_only=trash_only
    )
    http.items["A"] = dict(
        WRITTEN_FILE, name="incoming", id="A", parents=["D"]
    )

    before_lookup = Event()
    moved_in = Event()
    request = http.request

    def pause_first_dst_lookup(uri, method="GET", **kwargs):
        if method == "GET" and not before_lookup.is_set():
            query = parse_qs(urlsplit(uri).query).get("q", [""])[0]
            if "name='dst'" in query:
                before_lookup.set()
                assert moved_in.wait(timeout=5)
        return request(uri, method, **kwargs)

    monkeypatch.setattr(http, "request", pause_first_dst_lookup)

    def move_into_dst():
        drive.auth.thread_local.http = http
        assert before_lookup.wait(timeout=5)
        try:
            fs.mv("root/dir/incoming", "root/dir/dst")
        finally:
            moved_in.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(move_into_dst)
        getattr(fs, operation)("root/dir/src", "root/dir/dst")
        future.result(timeout=5)

    expected_dst_id = "B" if operation == "mv" else "C"
    if trash_only:
        assert http.items["A"].get("trashed") is True
    else:
        assert "A" not in http.items
    assert not http.items[expected_dst_id].get("trashed")
    assert http.items[expected_dst_id]["name"] == "dst"
    assert fs._get_item_id("root/dir/dst") == expected_dst_id


def test_rm_recursive_glob_rejects_file_and_folder_with_same_name(mock_drive):
    dup_file = _drive_file("dup", "A", "D")
    dup_folder = dict(folder("dup", "B"), parents=["D"])
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(dup_file, dup_folder),
        listing(dup_file, dup_folder),
    )
    with pytest.raises(FileExistsError):
        filesystem(drive).rm("root/dir/*", recursive=True)
    assert all(method == "GET" for _, method, *_ in requests)


def test_rm_glob_refuses_nonempty_folder(mock_drive):
    non_empty = dict(folder("sub", "S"), parents=["D"])
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(non_empty),
        listing(_drive_file("child", "C")),
    )
    with pytest.raises(OSError) as err:
        filesystem(drive).rm("root/dir/*")
    assert err.value.errno == errno.ENOTEMPTY
    assert all(method == "GET" for _, method, *_ in requests)


def test_rm_unbounded_recursive_glob_reuses_listed_file_ids(mock_drive):
    sub = dict(folder("sub", "S"), parents=["D"])
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(_drive_file("a.txt", "F1", "D"), sub),
        response({"capabilities": {"canTrash": True}}),
        listing(),
        response({}),  # F1
        response({}),  # S
    )
    filesystem(drive).rm("root/dir/*", recursive=True)
    assert sent(requests) == [
        ("GET", "files"),
        ("GET", "files"),
        ("GET", "S"),
        ("GET", "files"),
        ("PATCH", "F1"),
        ("PATCH", "S"),
    ]


@pytest.mark.parametrize(
    ("recursive", "maxdepth", "checks"),
    [
        (False, None, []),
        (True, None, [response({"capabilities": {"canTrash": True}})]),
        (True, 1, []),
    ],
    ids=["non-recursive", "recursive", "bounded"],
)
def test_rm_of_a_folder_glob_keeps_files(
    mock_drive, recursive, maxdepth, checks
):
    sub = dict(folder("sub", "S"), parents=["D"])
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(_drive_file("keep.txt", "K", "D"), sub),
        *checks,
        listing(),
        response({}),
    )
    filesystem(drive).rm("root/dir/*/", recursive=recursive, maxdepth=maxdepth)
    assert [r for r in sent(requests) if r[0] != "GET"] == [("PATCH", "S")]


def test_rm_trailing_slash_glob_bounded_depth2_and_mixed_literal(mock_drive):
    keep = _drive_file("keep.txt", "K", "D")
    sub = dict(folder("sub", "S"), parents=["D"])
    inner = _drive_file("inner.txt", "I1", "S")
    deep = dict(folder("deep", "F"), parents=["S"])
    secret = _drive_file("secret", "X", "F")
    extra = _drive_file("extra.txt", "E1", "D")
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(keep, extra, sub),  # glob("root/dir/*/")
        listing(inner, deep),
        listing(extra),
        listing(folder("dir", "D")),  # An unmatched glob keeps the literal.
        response({}),  # I1 (reused from listed)
        listing(secret),  # F is not empty
        listing(deep),  # S still has F
        response({}),  # E1 (reused from listed)
    )
    filesystem(drive).rm(
        ["root/dir/*/", "root/dir/extra.txt", "root/none*"],
        recursive=True,
        maxdepth=2,
    )
    assert [
        (method, path) for method, path in sent(requests) if method != "GET"
    ] == [
        ("PATCH", "I1"),
        ("PATCH", "E1"),
    ]


def test_rm_does_not_reuse_ids_under_multi_parented_folder(mock_drive):
    # Multi-parented folder S appears under both root/a/sub and root/b/sub.
    shared = dict(folder("sub", "S"), parents=["DA", "DB"])
    f1 = _drive_file("f.txt", "F1", "S")

    drive, requests = mock_drive(
        listing(folder("a", "DA")),
        listing(shared),
        listing(f1),
        listing(folder("b", "DB")),
        listing(shared),
        listing(f1),
        # rm_file("root/b/sub/f.txt") looks up fresh and trashes F1.
        listing(shared),
        listing(f1),
        response({}),  # PATCH F1
        # The second spelling of the same item is now gone.
        listing(shared),
        listing(),
    )
    with pytest.raises(FileNotFoundError):
        filesystem(drive).rm(["root/a/sub/*", "root/b/sub/*"])
    patches = [(m, p) for m, p in sent(requests) if m == "PATCH"]
    assert patches == [("PATCH", "F1")]


def test_rm_batch_rechecks_names_under_a_multi_parent_folder(mock_drive):
    shared = dict(folder("sub", "S"), parents=["DA", "DB"])
    f1 = _drive_file("f.txt", "F1", "S")
    g1 = _drive_file("g.txt", "G1", "S")

    drive, requests = mock_drive(
        listing(folder("a", "DA")),
        listing(shared),  # batch resolver sees incomplete (multi-parent) S
        # rm_file("root/b/sub/f.txt")
        listing(folder("b", "DB")),
        listing(shared),
        listing(f1),
        response({}),  # PATCH F1
        # rm_file("root/a/sub/g.txt")
        listing(shared),
        listing(g1),
        response({}),  # PATCH G1
        # rm_file("root/a/sub/f.txt") sees F1 is gone
        listing(shared),
        listing(),
    )
    with pytest.raises(FileNotFoundError):
        filesystem(drive).rm(
            ["root/a/sub/f.txt", "root/a/sub/g.txt", "root/b/sub/f.txt"]
        )
    patches = [(m, p) for m, p in sent(requests) if m == "PATCH"]
    assert patches == [("PATCH", "F1"), ("PATCH", "G1")]


@pytest.mark.parametrize(
    "pattern",
    [
        "gdrive:///dir/*.txt",
        "/dir/*.txt",
        "root//dir/*.txt",
        "gdrive://root//dir/*.txt",
        PurePosixPath("root/dir/*.txt"),
        "**/*.txt",
        "gdrive://**/*.txt",
        "root*/dir/*.txt",
    ],
)
def test_glob_with_any_spelling_of_the_root_returns_the_match(
    mock_drive, pattern
):
    drive, _ = mock_drive(
        listing(dict(folder("dir", "D"), parents=["root"])),
        listing(
            dict(TEXT_FILE, parents=["D"]),
            dict(TEXT_FILE, id="B", name="b.csv", parents=["D"]),
        ),
    )
    assert filesystem(drive).glob(pattern) == ["root/dir/a.txt"]


def test_glob_in_a_mounted_folder_accepts_only_its_urls(mock_drive):
    drive, _ = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(dict(TEXT_FILE, parents=["FOLDER_ID"])),
    )
    fs = filesystem(drive, "FOLDER_ID")
    assert fs.glob("gdrive://FOLDER_ID/*.txt") == ["FOLDER_ID/a.txt"]
    with pytest.raises(ValueError, match="outside Drive root"):
        fs.glob("gdrive://OTHER/*.txt")


@pytest.mark.parametrize("recursive", [False, True])
def test_expand_path_of_a_trailing_slash_glob_omits_sibling_files(
    mock_drive, recursive
):
    drive, _ = mock_drive(
        listing(folder("dir", "D")),
        listing(
            dict(TEXT_FILE, parents=["D"]),
            dict(folder("sub", "S"), parents=["D"]),
        ),
        listing(dict(NOTE, parents=["S"])),
    )
    children = ["root/dir/sub/note"] if recursive else []
    assert filesystem(drive).expand_path(
        "root/dir/*/", recursive=recursive
    ) == ["root/dir/sub", *children]


def test_expand_path_keeps_a_file_beside_an_unmatched_glob(mock_drive):
    file = listing(dict(TEXT_FILE, parents=["D"]))
    drive, _ = mock_drive(listing(folder("dir", "D")), file, file)
    assert filesystem(drive).expand_path(
        ["root/dir/*/", "root/dir/a.txt"], recursive=True
    ) == ["root/dir/a.txt"]


def test_expand_path_with_assume_literal_keeps_magic_characters(mock_drive):
    drive, _ = mock_drive()
    path = "root/dir/a[1].txt"
    assert filesystem(drive).expand_path(path, assume_literal=True) == [path]


@pytest.mark.parametrize("url", ["gdrive:///dir", "root//dir"])
def test_mapper_of_a_url_reads_the_keys_it_lists(mock_drive, url):
    items = listing(dict(TEXT_FILE, parents=["D"]))
    drive, _ = mock_drive(listing(folder("dir", "D")), items, items, DOWNLOAD)
    mapper = filesystem(drive).get_mapper(url)
    assert {key: mapper[key] for key in mapper} == {"a.txt": DOWNLOAD[1]}


def test_recursive_expansion_in_a_missing_mount_names_the_mount(mock_drive):
    drive, _ = mock_drive(listing())
    with pytest.raises(FileNotFoundError, match="you can access it"):
        filesystem(drive, "root/typo").expand_path(
            "root/typo/dir", recursive=True
        )


@pytest.mark.parametrize(
    "path", ["gdrive:///a.txt", "root//a.txt", PurePosixPath("root/a.txt")]
)
def test_cat_of_one_file_returns_its_bytes(mock_drive, path):
    drive, _ = mock_drive(listing(TEXT_FILE), DOWNLOAD)
    assert filesystem(drive).cat(path) == DOWNLOAD[1]


def test_get_with_url_glob(mock_drive, tmp_path):
    drive, _ = mock_drive(
        listing(folder("dir", "D")),
        listing(dict(TEXT_FILE, parents=["D"])),
        DOWNLOAD,
    )
    out = tmp_path / "out"
    filesystem(drive).get("gdrive:///dir/*.txt", str(out))
    assert (out / "a.txt").read_bytes() == DOWNLOAD[1]


def test_copy_with_url_glob(mock_drive):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(dict(TEXT_FILE, parents=["D"])),
        listing(folder("dst", "DST")),
        response({"id": "copy"}),
    )
    filesystem(drive).copy("gdrive:///dir/*.txt", "root/dst")
    assert urlsplit(requests[-1][0]).path == "/drive/v3/files/A/copy"
    body = json.loads(requests[-1][2])
    assert body["name"] == "a.txt"
    assert body["parents"] == ["DST"]


@pytest.mark.parametrize(
    "target",
    [
        "root/dir/*/",
        ["root/dir/*/"],
        "gdrive:///dir/*/",
        ["gdrive:///dir/*/"],
    ],
    ids=["str", "list", "url-str", "url-list"],
)
@pytest.mark.parametrize(
    ("recursive", "maxdepth"),
    [(False, None), (True, None), (True, 1), (True, 2)],
    ids=["non-recursive", "recursive", "bounded", "bounded-deep"],
)
def test_rm_trailing_slash_glob_does_not_mutate_regular_files(
    mock_drive, target, recursive, maxdepth
):
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(dict(TEXT_FILE, parents=["D"])),
    )
    with pytest.raises(FileNotFoundError):
        filesystem(drive).rm(target, recursive=recursive, maxdepth=maxdepth)
    assert requests
    assert all(method == "GET" for _, method, *_ in requests)


def test_expand_glob_counts_the_matched_directory_in_maxdepth(mock_drive):
    drive, _ = mock_drive(
        listing(folder("dir", "D")),
        listing(dict(folder("sub", "S"), parents=["D"])),
        listing(
            dict(folder("deep", "F"), parents=["S"]), dict(NOTE, parents=["S"])
        ),
        listing(dict(NOTE, name="secret", parents=["F"])),
    )
    assert filesystem(drive).expand_path(
        "root/dir/*", recursive=True, maxdepth=2
    ) == ["root/dir/sub", "root/dir/sub/deep", "root/dir/sub/note"]


def test_expand_glob_treats_brackets_in_a_match_as_literal(mock_drive):
    drive, _ = mock_drive(
        listing(folder("dir", "D")),
        listing(
            dict(folder("a[1]", "S"), parents=["D"]),
            dict(folder("a1", "T"), parents=["D"]),
        ),
        listing(dict(NOTE, parents=["S"])),
    )
    assert filesystem(drive).expand_path(
        "root/dir/a[[]1]", recursive=True, maxdepth=3
    ) == ["root/dir/a[1]", "root/dir/a[1]/note"]


def test_exists_rechecks_unqueried_renamed_sibling_ancestor_before_write(
    mock_drive,
):
    old_parent = folder("old", "P")
    sibling_parent = folder("dup", "Q")
    sub_p = dict(folder("sub", "S1"), parents=["P"])
    sub_q = dict(folder("sub", "S2"), parents=["Q"])
    dir_item = dict(folder("item", "Z"), parents=["S1"])
    file_item = dict(WRITTEN_FILE, id="A", parents=["S2"])
    drive, requests = mock_drive(
        listing(old_parent),
        listing(sub_p),
        listing(dir_item),
        listing(dict(old_parent, name="dup"), sibling_parent),
        listing(sub_p, sub_q),
        listing(dir_item, file_item),
        response(file_item),
    )
    fs = filesystem(drive)
    assert fs.exists("root/old/sub/item")
    fs.ls("root")

    before = len(requests)
    assert fs.exists("root/dup/sub/item")
    assert sent(requests[before:]) == [("GET", "files"), ("GET", "files")]

    after = len(requests)
    fs.pipe_file("root/dup/sub/item", b"new")
    assert sent(requests[after:]) == [("PATCH", "A")]


def test_exists_rechecks_incomplete_moved_ancestor_sibling_before_write(
    mock_drive,
):
    left = folder("dup", "P")
    right = folder("dup", "Q")
    sub_q = dict(folder("sub", "S1"), parents=["Q"])
    sub_root = folder("sub", "S2")
    moved_sub = dict(sub_root, parents=["P"])
    dir_item = dict(folder("item", "Z"), parents=["S1"])
    file_item = dict(WRITTEN_FILE, id="A", parents=["S2"])
    drive, requests = mock_drive(
        listing(left, right),
        listing(sub_q),
        listing(dir_item),
        listing(sub_root),
        listing(moved_sub, sub_q),
        listing(file_item, dir_item),
        response(file_item),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dup/sub/item")
    assert fs.exists("root/sub")
    # Drive can acquire a duplicate between a destination check and a move.
    # Reproduce the resulting incomplete cache entry without moving onto
    # an existing directory through the public API.
    fs._dirs.moved(
        fs._dirs.generation, "S2", "P", "sub", "dup/sub", unique_source=True
    )

    before = len(requests)
    assert fs.exists("root/dup/sub/item")
    assert sent(requests[before:]) == [("GET", "files"), ("GET", "files")]

    after = len(requests)
    fs.pipe_file("root/dup/sub/item", b"new")
    assert sent(requests[after:]) == [("PATCH", "A")]


def test_exists_reuses_warm_verified_nested_directory_without_requests(
    mock_drive,
):
    top = folder("top", "P")
    sub = dict(folder("sub", "S"), parents=["P"])
    leaf = dict(folder("item", "Z"), parents=["S"])
    drive, requests = mock_drive(
        listing(top),
        listing(sub),
        listing(leaf),
    )
    fs = filesystem(drive)

    assert fs.exists("root/top/sub/item")
    assert len(requests) == 3

    before = len(requests)
    assert fs.exists("root/top/sub/item")
    assert sent(requests[before:]) == []


def test_exists_and_info_refresh_invalidates_cached_child(mock_drive):
    replaced = {
        "id": "F",
        "name": "dir",
        "mimeType": "text/plain",
        "size": "4",
    }
    drive, requests = mock_drive(
        listing(folder("dir", "D")),
        listing(folder("keep", "K")),
        listing(replaced),
        listing(),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir")
    assert fs.exists("root/keep")
    before = len(requests)
    assert fs.exists("root/dir")
    assert fs.info("root/dir")["type"] == "directory"
    assert len(requests) == before

    refreshed = fs.info("root/dir", refresh=True)
    assert refreshed["type"] == "file"
    assert refreshed["size"] == 4
    assert not fs.exists("root/dir", refresh=True)
    assert len(requests) == before + 2
    # Refreshing a child leaves its sibling cached.
    after = len(requests)
    assert fs.exists("root/keep")
    assert len(requests) == after


def test_ls_refresh_rechecks_cached_directory_and_mount_root(mock_drive):
    old_file = {"id": "O", "name": "old.txt", "mimeType": "text/plain"}
    new_file = {"id": "N", "name": "new.txt", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(folder("dir", "D1")),
        listing(old_file),
        listing(folder("dir", "D2")),
        listing(new_file),
    )
    fs = filesystem(drive)
    assert fs.ls("root/dir") == ["root/dir/old.txt"]
    before = len(requests)
    assert fs.ls("root/dir", refresh=True) == ["root/dir/new.txt"]
    assert len(requests) == before + 2
    assert "'D2' in parents" in query(requests[-1])["q"][0]

    # Refreshing a folder-ID mount root clears both root metadata and children.
    mount_drive, mount_requests = mock_drive(
        response({"driveId": "old-drive", "mimeType": FOLDER_MIME_TYPE}),
        listing(folder("sub", "S")),
        response({"driveId": "new-drive", "mimeType": FOLDER_MIME_TYPE}),
        listing(new_file),
        response({"trashed": True, "mimeType": FOLDER_MIME_TYPE}),
    )
    mount_fs = filesystem(mount_drive, "FolderID")
    assert mount_fs.ls("FolderID") == ["FolderID/sub/"]
    assert mount_fs.ls("FolderID", refresh=True) == ["FolderID/new.txt"]
    assert query(mount_requests[-1])["driveId"] == ["new-drive"]
    assert not mount_fs.exists("FolderID", refresh=True)


def test_walk_accepts_refresh_kwarg(mock_drive):
    top = {"id": "T", "name": "top.txt", "mimeType": "text/plain"}
    leaf = {"id": "L", "name": "leaf.txt", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        listing(folder("sub", "S1")),
        listing(folder("sub", "S2"), top),
        listing(folder("sub", "S2")),
        listing(leaf),
    )
    fs = filesystem(drive)
    assert fs.ls("root") == ["root/sub/"]
    walked = list(fs.walk("root", refresh=True))
    assert walked == [
        ("root", ["sub"], ["top.txt"]),
        ("root/sub", [], ["leaf.txt"]),
    ]
    assert "'S2' in parents" in query(requests[-1])["q"][0]


def test_fsspec_extra_kwargs_accepted_by_exists_info_ls_glob_and_dirfs(
    mock_drive,
):
    drive, _ = mock_drive(
        listing(NOTE),
        listing(NOTE),
        listing(NOTE),
        listing(NOTE),
        listing(NOTE),
        listing(NOTE),
        listing(folder("sub", "S")),
        listing(NOTE),
        listing(folder("sub", "S")),
        listing(NOTE),
    )
    fs = filesystem(drive)
    assert fs.exists("root/note", custom=1)
    assert fs.info("root/note", custom=1)["type"] == "file"
    assert fs.ls("root", custom=1) == ["root/note"]
    assert fs.glob("root/note", custom=1) == ["root/note"]
    detailed = fs.glob("root/note", detail=True, custom=1)
    assert detailed["root/note"]["type"] == "file"

    dirfs = DirFileSystem(path="root/sub", fs=fs)
    assert dirfs.ls("", detail=False, refresh=True, custom=1) == ["note"]
    assert dirfs.info("note", refresh=True, custom=1)["type"] == "file"


def test_exists_forwards_extra_kwargs_to_mount_root_info_and_rejects_outside(
    mock_drive,
):
    seen = []

    class CustomFS(GDriveFileSystem):
        def info(self, path, refresh=False, **kwargs):
            seen.append((path, refresh, kwargs))
            return super().info(path, refresh=refresh, **kwargs)

    drive, requests = mock_drive(
        response({"mimeType": FOLDER_MIME_TYPE}),
        listing(folder("dir", "D")),
        response({"mimeType": FOLDER_MIME_TYPE}),
    )
    fs = CustomFS("FolderID", google_auth=drive.auth, skip_instance_cache=True)
    assert fs.exists("FolderID/dir")
    with pytest.raises(ValueError, match="outside Drive root"):
        fs.exists("", refresh=True)
    # Invalidating an out-of-mount path must not evict cached entries.
    before = len(requests)
    assert fs.exists("FolderID/dir")
    assert len(requests) == before

    assert fs.exists("FolderID", refresh=True, custom=1)
    assert seen == [("FolderID", False, {"custom": 1})]


def test_nested_info_refresh_re_resolves_recreated_ancestor_and_keeps_siblings(
    mock_drive,
):
    keep = {
        "id": "K1",
        "name": "keep.txt",
        "mimeType": "text/plain",
        "size": "4",
        "parents": ["O1"],
    }
    fresh_x = {
        "id": "X2",
        "name": "x.txt",
        "mimeType": "text/plain",
        "size": "7",
        "parents": ["D2"],
    }
    drive, requests = mock_drive(
        listing(folder("dir", "D1")),
        listing(folder("other", "O1")),
        listing(folder("sub", "OS1")),
        listing(keep),
        listing(folder("dir", "D2")),
        listing(fresh_x),
        listing(keep),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir")
    assert fs.exists("root/other/sub")
    assert fs.info("root/other/keep.txt")["size"] == 4
    before = len(requests)

    refreshed = fs.info("root/dir/x.txt", refresh=True)
    assert refreshed["name"] == "root/dir/x.txt"
    assert refreshed["size"] == 7
    assert len(requests) == before + 2
    assert "name='dir'" in query(requests[before])["q"][0]
    assert "'D2' in parents" in query(requests[before + 1])["q"][0]
    assert "name='x.txt'" in query(requests[before + 1])["q"][0]

    # Unrelated cached sibling directories and known files stay warm.
    after = len(requests)
    assert fs.exists("root/other")
    assert fs.exists("root/other/sub")
    assert fs.info("root/other")["type"] == "directory"
    assert len(requests) == after
    known_keep = fs._dirs.known_files.get(["O1"], "keep.txt")
    assert known_keep is not None
    assert known_keep.id == "K1"
    assert fs.exists("root/other/keep.txt")
    assert len(requests) == after + 1
    assert "'O1' in parents" in query(requests[-1])["q"][0]


def test_nested_exists_and_ls_refresh_re_resolve_recreated_ancestors(
    mock_drive,
):
    x_file = {
        "id": "X2",
        "name": "x.txt",
        "mimeType": "text/plain",
        "parents": ["S2"],
    }
    y_file = {
        "id": "Y3",
        "name": "y.txt",
        "mimeType": "text/plain",
        "parents": ["S3"],
    }
    drive, requests = mock_drive(
        listing(folder("dir", "D1")),
        listing(folder("sub", "S1")),
        listing(folder("other", "O1")),
        # exists('root/dir/sub/x.txt', refresh=True) sees D1 -> D2, S1 -> S2
        listing(folder("dir", "D2")),
        listing(folder("sub", "S2")),
        listing(x_file),
        # ls('root/dir/sub', refresh=True) sees D2 -> D3, S2 -> S3
        listing(folder("dir", "D3")),
        listing(folder("sub", "S3")),
        listing(y_file),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir/sub")
    assert fs.exists("root/other")
    before_exists = len(requests)

    assert fs.exists("root/dir/sub/x.txt", refresh=True)
    assert len(requests) == before_exists + 3
    assert "'D2' in parents" in query(requests[before_exists + 1])["q"][0]
    assert "'S2' in parents" in query(requests[before_exists + 2])["q"][0]
    after_exists = len(requests)
    assert fs.exists("root/other")
    assert len(requests) == after_exists

    assert fs.ls("root/dir/sub", refresh=True) == ["root/dir/sub/y.txt"]
    assert len(requests) == after_exists + 3
    assert "'D3' in parents" in query(requests[after_exists + 1])["q"][0]
    assert "'S3' in parents" in query(requests[after_exists + 2])["q"][0]
    after_ls = len(requests)
    assert fs.exists("root/other")
    assert len(requests) == after_ls


def test_nested_refresh_retains_unchanged_ancestor_siblings(mock_drive):
    fresh_x = {
        "id": "X1",
        "name": "x.txt",
        "mimeType": "text/plain",
        "size": "5",
        "parents": ["D1"],
    }
    drive, requests = mock_drive(
        listing(folder("dir", "D1")),
        listing(folder("keep", "K1")),
        listing(folder("dir", "D1")),
        listing(fresh_x),
    )
    fs = filesystem(drive)
    assert fs.exists("root/dir/keep")
    assert fs.info("root/dir/x.txt", refresh=True)["size"] == 5
    after = len(requests)
    assert fs.exists("root/dir/keep")
    assert len(requests) == after


def test_find_glob_and_du_refresh_re_resolve_recreated_ancestors(mock_drive):
    def item(item_id, name, size, parent):
        return {
            "id": item_id,
            "name": name,
            "mimeType": "text/plain",
            "size": str(size),
            "parents": [parent],
        }

    drive, requests = mock_drive(
        listing(folder("dir", "D1")),
        listing(folder("sub", "S1")),
        listing(item("O", "old.txt", 3, "S1")),
        listing(folder("other", "O1")),
        # find('root/dir/sub', refresh=True) sees D1 -> D2, S1 -> S2
        listing(folder("dir", "D2")),
        listing(folder("sub", "S2")),
        listing(item("N", "new.txt", 9, "S2")),
        # glob('root/dir/*', refresh=True) sees D2 -> D3
        listing(folder("dir", "D3")),
        listing(item("G", "g.txt", 11, "D3")),
        # DirFileSystem.glob('*', refresh=True) sees D3 -> D4
        listing(folder("dir", "D4")),
        listing(item("F", "d.txt", 12, "D4")),
        # du('root/dir', refresh=True) sees D4 -> D5
        listing(folder("dir", "D5")),
        listing(item("U", "sized.txt", 17, "D5")),
    )
    fs = filesystem(drive)
    assert fs.ls("root/dir/sub") == ["root/dir/sub/old.txt"]
    assert fs.exists("root/other")

    before_find = len(requests)
    assert fs.find("root/dir/sub", refresh=True) == ["root/dir/sub/new.txt"]
    assert "'D2' in parents" in query(requests[before_find + 1])["q"][0]
    assert "'S2' in parents" in query(requests[before_find + 2])["q"][0]

    before_glob = len(requests)
    assert fs.exists("root/other")
    assert len(requests) == before_glob
    assert fs.glob("root/dir/*", refresh=True) == ["root/dir/g.txt"]
    assert "'D3' in parents" in query(requests[-1])["q"][0]

    dirfs = DirFileSystem(path="root/dir", fs=fs)
    assert dirfs.glob("*", refresh=True) == ["d.txt"]
    assert "'D4' in parents" in query(requests[-1])["q"][0]

    assert fs.du("root/dir", refresh=True) == 17
    assert "'D5' in parents" in query(requests[-1])["q"][0]
    after = len(requests)
    assert fs.exists("root/other")
    assert len(requests) == after


def test_find_and_glob_refresh_mount_root_after_validating_args(mock_drive):
    new_file = {
        "id": "N",
        "name": "new.txt",
        "mimeType": "text/plain",
        "parents": ["FolderID"],
    }
    drive, requests = mock_drive(
        response({"driveId": "old-drive", "mimeType": FOLDER_MIME_TYPE}),
        listing(folder("sub", "S1")),
        response({"driveId": "new-drive", "mimeType": FOLDER_MIME_TYPE}),
        listing(new_file),
        response({"trashed": True, "mimeType": FOLDER_MIME_TYPE}),
    )
    fs = filesystem(drive, "FolderID")
    assert fs.ls("FolderID") == ["FolderID/sub/"]

    with pytest.raises(ValueError, match="outside Drive root"):
        fs.find("", refresh=True)
    with pytest.raises(ValueError, match="maxdepth"):
        fs.find("FolderID", maxdepth=0, refresh=True)
    before = len(requests)
    assert fs.exists("FolderID/sub")
    assert len(requests) == before

    assert fs.find("FolderID", refresh=True) == ["FolderID/new.txt"]
    assert query(requests[-1])["driveId"] == ["new-drive"]
    assert fs.glob("FolderID/*", refresh=True) == []
