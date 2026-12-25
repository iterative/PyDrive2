import errno
import gc
import io
import json
import pickle
import tracemalloc
import weakref
from codecs import BOM_UTF8
from copy import copy, deepcopy
from urllib.parse import urlsplit

import pytest
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpMockSequence

from pydrive2.apiattr import ApiAttribute, ApiResource
from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive
from pydrive2.files import (
    DEFAULT_FILE_FIELDS,
    ApiRequestError,
    FileNotDownloadableError,
    FileNotUploadedError,
    GoogleDriveFile,
)
from pydrive2.test.http_mock import error_response, query, response


# The CI account opens the real link-shared file in test_file.py, and Drive
# then serves it without the key, so only a mock shows the header is needed.
@pytest.mark.parametrize(
    "read",
    [
        lambda file: file.FetchMetadata(fields="id"),
        lambda file: file.GetContentIOBuffer().read(),
    ],
    ids=["metadata", "download"],
)
@pytest.mark.parametrize(
    ("metadata", "header"),
    [
        ({"id": "file", "resourceKey": "key"}, "file/key"),
        ({"id": "file"}, None),
    ],
    ids=["with-key", "without-key"],
)
def test_request_for_a_file_carries_its_resource_key(
    mock_drive, read, metadata, header
):
    body = b'{"id": "file"}'
    drive, requests = mock_drive(
        ({"status": "200", "content-length": str(len(body))}, body)
    )
    read(drive.CreateFile(metadata))
    (request,) = requests
    assert request[3].get("X-Goog-Drive-Resource-Keys") == header


def test_upload_with_resource_key_sends_header_and_omits_it_from_patch_body(
    mock_drive,
):
    drive, requests = mock_drive(response({"id": "file", "name": "renamed"}))
    file = drive.CreateFile(
        {"id": "file", "resourceKey": "key", "name": "renamed"}
    )
    file.Upload()
    (update,) = requests
    assert update[1] == "PATCH"
    assert urlsplit(update[0]).path == "/drive/v3/files/file"
    assert update[3].get("X-Goog-Drive-Resource-Keys") == "file/key"
    assert json.loads(update[2]) == {"name": "renamed"}
    assert file["resourceKey"] == "key"
    assert file.GetChanges() == {}


def test_create_with_resource_key_omits_it_from_post_body_and_keeps_it_for_headers(
    mock_drive,
):
    drive, requests = mock_drive(
        response({"id": "new-file", "name": "new"}),
        response({"id": "new-file", "name": "renamed"}),
    )
    file = drive.CreateFile({"name": "new", "resourceKey": "dummy"})
    file.Upload()
    assert file["resourceKey"] == "dummy"
    assert file.GetChanges() == {}

    file["name"] = "renamed"
    file.Upload()

    create, update = requests
    assert create[1] == "POST"
    assert urlsplit(create[0]).path == "/drive/v3/files"
    assert json.loads(create[2]) == {"name": "new"}
    assert update[1] == "PATCH"
    assert urlsplit(update[0]).path == "/drive/v3/files/new-file"
    assert update[3].get("X-Goog-Drive-Resource-Keys") == "new-file/dummy"
    assert json.loads(update[2]) == {"name": "renamed"}
    assert file["resourceKey"] == "dummy"
    assert file.GetChanges() == {}


def test_partial_fetch_metadata_keeps_resource_key_clean_for_upload(
    mock_drive,
):
    drive, requests = mock_drive(
        response({"id": "file", "name": "original"}),
        response({"id": "file", "name": "renamed"}),
    )
    file = drive.CreateFile({"id": "file", "resourceKey": "key"})
    file.FetchMetadata(fields="id,name")
    assert file["resourceKey"] == "key"
    assert file.GetChanges() == {}

    file["name"] = "renamed"
    assert file.GetChanges() == {"name": "renamed"}
    file.Upload()

    fetch, update = requests
    assert fetch[3].get("X-Goog-Drive-Resource-Keys") == "file/key"
    assert update[1] == "PATCH"
    assert update[3].get("X-Goog-Drive-Resource-Keys") == "file/key"
    assert json.loads(update[2]) == {"name": "renamed"}


def test_fetch_metadata_prefers_server_resource_key(mock_drive):
    drive, _ = mock_drive(
        response({"id": "file", "name": "note", "resourceKey": "server-key"})
    )
    file = drive.CreateFile({"id": "file", "resourceKey": "old-key"})
    file.FetchMetadata(fields="id,name,resourceKey")
    assert file["resourceKey"] == "server-key"
    assert file.GetChanges() == {}


@pytest.mark.parametrize("kind", ["folder", "shortcut"])
def test_get_content_of_non_downloadable_file(mock_drive, kind):
    drive, requests = mock_drive(
        response(
            {"id": "file", "mimeType": f"application/vnd.google-apps.{kind}"}
        )
    )
    with pytest.raises(FileNotDownloadableError):
        drive.CreateFile({"id": "file"}).GetContentString()
    (metadata,) = requests
    assert query(metadata)["alt"] == ["json"]


def test_cached_workspace_content_uses_export(mock_drive):
    metadata = {
        "id": "doc",
        "mimeType": "application/vnd.google-apps.document",
    }
    drive, requests = mock_drive(
        response({"files": [metadata]}), ({"status": "200"}, b"document")
    )
    (file,) = drive.ListFile().GetList()
    assert file.GetContentString() == "document"
    listing, export = requests
    assert urlsplit(listing[0]).path.endswith("/files")
    assert urlsplit(export[0]).path.endswith("/files/doc/export")


@pytest.mark.parametrize(
    ("code", "reason", "exception"),
    [
        (403, "fileNotExportable", FileNotDownloadableError),
        (400, "conversionUnsupported", FileNotDownloadableError),
        (403, "insufficientFilePermissions", ApiRequestError),
    ],
)
def test_export_errors(mock_drive, code, reason, exception):
    drive, _ = mock_drive(
        response(
            {"id": "form", "mimeType": "application/vnd.google-apps.form"}
        ),
        error_response(403, "fileNotDownloadable"),
        error_response(code, reason),
    )
    with pytest.raises(exception):
        drive.CreateFile({"id": "form"}).GetContentString()


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ("permissions(role,id,type)", "id,permissions(role,id,type)"),
        (
            "permissions(permissionDetails(role,permissionType),id), id",
            "permissions(permissionDetails(role,permissionType),id), id",
        ),
        (" * ", "*"),
        (None, DEFAULT_FILE_FIELDS),
    ],
)
def test_create_retains_id_for_next_upload(mock_drive, fields, expected):
    drive, requests = mock_drive(
        response({"id": "new"}), response({"id": "new"})
    )
    file = drive.CreateFile({"name": "first", "parents": ["folder"]})
    file.Upload({"fields": fields})
    file["name"] = "second"
    file.Upload()
    create, update = requests
    assert create[1] == "POST" and query(create)["fields"] == [expected]
    assert json.loads(create[2]) == {"name": "first", "parents": ["folder"]}
    assert update[1] == "PATCH" and urlsplit(update[0]).path.endswith(
        "/files/new"
    )
    assert json.loads(update[2]) == {"name": "second"}


def test_upload_rejects_listed_file_without_id(mock_drive):
    drive, requests = mock_drive(
        response({"files": [{"name": "original"}]}),
        response({"id": "duplicate"}),
    )
    (file,) = drive.ListFile({"fields": "files(name)"}).GetList()
    file["name"] = "renamed"
    with pytest.raises(FileNotUploadedError, match="Drive file ID"):
        file.Upload()
    assert [request[1] for request in requests] == ["GET"]


def test_upload_sends_only_properties_edited_in_place_on_a_listed_file(
    mock_drive,
):
    item = {
        "id": "existing",
        "name": "unchanged",
        "properties": {"stage": "draft"},
        "appProperties": {"sync": "pending"},
    }
    drive, requests = mock_drive(
        response({"files": [item]}), response({"id": item["id"]})
    )
    (file,) = drive.ListFile(
        {"fields": "files(id,name,properties,appProperties)"}
    ).GetList()
    file["properties"]["stage"] = "final"
    file["appProperties"]["sync"] = "done"
    file.Upload()

    _, update = requests
    assert update[1] == "PATCH"
    assert urlsplit(update[0]).path == "/drive/v3/files/existing"
    assert json.loads(update[2]) == {
        "properties": {"stage": "final"},
        "appProperties": {"sync": "done"},
    }


def test_upload_after_an_in_place_edit_of_content_hints_sends_them(
    mock_drive,
):
    # Drive never returns contentHints, so only the request can show this.
    drive, requests = mock_drive(response({"id": "A"}), response({"id": "A"}))
    file = drive.CreateFile({"contentHints": {"indexableText": "draft"}})
    file.Upload()
    file["contentHints"]["indexableText"] = "final"
    file.Upload()
    update = requests[-1]
    assert update[1] == "PATCH"
    assert json.loads(update[2]) == {
        "contentHints": {"indexableText": "final"}
    }


def test_move_fetches_current_parent_after_projected_update(mock_drive):
    drive, requests = mock_drive(
        response({"parents": ["A"]}),
        response({"id": "file"}),
        response({"parents": ["B"]}),
        response({"parents": ["C"]}),
    )
    file = drive.CreateFile({"id": "file"})
    file.FetchMetadata()
    file.Upload({"addParents": "B", "removeParents": "A", "fields": "id"})
    file["parents"] = ["C"]
    file.Upload()
    _, _, fetch_parents, move = requests
    assert query(fetch_parents)["fields"] == ["parents"]
    assert query(move)["removeParents"] == ["B"]
    assert query(move)["addParents"] == ["C"]
    assert "parents" not in json.loads(move[2])


@pytest.mark.parametrize("alias", ["root", "appDataFolder"])
@pytest.mark.parametrize("previous", [["canonical-root"], []])
def test_move_to_existing_root_by_alias(mock_drive, alias, previous):
    drive, requests = mock_drive(
        response({"parents": previous}),
        response({"id": "canonical-root"}),
        response({}),
    )
    file = drive.CreateFile({"id": "file", "parents": [alias]})
    file.Upload()
    fetch, root, update = requests
    assert query(fetch)["fields"] == ["parents"]
    assert urlsplit(root[0]).path.endswith("/files/" + alias)
    assert "removeParents" not in query(update)
    assert query(update).get("addParents") == (
        None if previous else ["canonical-root"]
    )


@pytest.mark.parametrize("alias", ["root", "appDataFolder"])
def test_move_after_projected_alias_create_fetches_canonical_parent(
    mock_drive, alias
):
    drive, requests = mock_drive(
        response({"id": "file"}),
        response({"parents": ["canonical-root"]}),
        response({"id": "file", "parents": ["sub_id"]}),
    )
    file = drive.CreateFile({"name": "a", "parents": [alias]})
    file.Upload({"fields": "id"})
    file["parents"] = ["sub_id"]
    file.Upload()
    create, fetch_parents, move = requests
    assert create[1] == "POST"
    assert json.loads(create[2]) == {"name": "a", "parents": [alias]}
    assert query(fetch_parents)["fields"] == ["parents"]
    assert urlsplit(fetch_parents[0]).path.endswith("/files/file")
    assert query(move)["addParents"] == ["sub_id"]
    assert query(move)["removeParents"] == ["canonical-root"]
    assert "parents" not in json.loads(move[2])
    assert file["parents"] == ["sub_id"]


@pytest.mark.parametrize("alias", ["root", "appDataFolder"])
def test_move_after_projected_noop_alias_move_fetches_canonical_parent(
    mock_drive, alias
):
    drive, requests = mock_drive(
        response({"parents": ["canonical-root"]}),
        response({"id": "canonical-root"}),
        response({"id": "file"}),
        response({"parents": ["canonical-root"]}),
        response({"id": "file", "parents": ["sub_id"]}),
    )
    file = drive.CreateFile({"id": "file", "parents": [alias]})
    file.Upload({"fields": "id"})
    file["parents"] = ["sub_id"]
    file.Upload()
    _, _, noop_update, fetch_parents, move = requests
    assert "addParents" not in query(noop_update)
    assert "removeParents" not in query(noop_update)
    assert query(fetch_parents)["fields"] == ["parents"]
    assert urlsplit(fetch_parents[0]).path.endswith("/files/file")
    assert query(move)["addParents"] == ["sub_id"]
    assert query(move)["removeParents"] == ["canonical-root"]
    assert "parents" not in json.loads(move[2])
    assert file["parents"] == ["sub_id"]


@pytest.mark.parametrize(
    "metadata", [{"name": "new"}, {"id": "existing"}], ids=["create", "update"]
)
def test_upload_rejects_multiple_parents(mock_drive, metadata):
    drive, requests = mock_drive()
    with pytest.raises(ValueError, match="one parent"):
        drive.CreateFile(dict(metadata, parents=["A", "B"])).Upload()
    assert not requests


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("title", "name"),
        ("createdDate", "createdTime"),
        ("modifiedDate", "modifiedTime"),
        ("lastViewedByMeDate", "viewedByMeTime"),
        ("labels", "starred"),
        ("indexableText", "'contentHints': {'indexableText'"),
        ("thumbnail", "'contentHints': {'thumbnail'"),
    ],
)
@pytest.mark.parametrize(
    "metadata", [{"name": "new"}, {"id": "existing"}], ids=["create", "update"]
)
def test_upload_rejects_a_drive_v2_field_and_names_its_replacement(
    mock_drive, metadata, field, replacement
):
    drive, requests = mock_drive()
    file = drive.CreateFile(dict(metadata, **{field: "value"}))
    with pytest.raises(ValueError, match=f"'{field}'.*{replacement}"):
        file.Upload()
    assert not requests


@pytest.mark.parametrize(
    "parents",
    [
        [{"id": "folder"}],
        [{"kind": "drive#parentReference", "id": "folder"}],
        {"id": "folder"},
        "folder",
        None,
    ],
    ids=["id-object", "parent-reference", "bare-object", "bare-id", "none"],
)
@pytest.mark.parametrize(
    "metadata", [{"name": "new"}, {"id": "existing"}], ids=["create", "update"]
)
def test_upload_rejects_parents_that_are_not_a_list_of_ids(
    mock_drive, metadata, parents
):
    drive, requests = mock_drive()
    file = drive.CreateFile(dict(metadata, parents=parents))
    with pytest.raises(TypeError, match="list of parent ID strings"):
        file.Upload()
    assert not requests


V2_PROPERTY = {"key": "k", "value": "v", "visibility": "PRIVATE"}


@pytest.mark.parametrize(
    "properties", [[V2_PROPERTY], (V2_PROPERTY,)], ids=["list", "tuple"]
)
@pytest.mark.parametrize(
    "metadata", [{"name": "new"}, {"id": "existing"}], ids=["create", "update"]
)
def test_upload_rejects_drive_v2_properties(mock_drive, metadata, properties):
    drive, requests = mock_drive()
    file = drive.CreateFile(dict(metadata, properties=properties))
    with pytest.raises(TypeError, match="appProperties"):
        file.Upload()
    assert not requests


def test_upload_rejects_a_drive_v2_field_after_a_metadata_read(mock_drive):
    drive, requests = mock_drive(
        response({"id": "existing", "name": "original"})
    )
    file = drive.CreateFile({"id": "existing", "title": "renamed"})
    assert file["name"] == "original"
    with pytest.raises(ValueError, match="'title'.*'name'"):
        file.Upload()
    assert [request[1] for request in requests] == ["GET"]


def test_upload_rejects_a_drive_v2_field_before_signing_in(monkeypatch):
    monkeypatch.setenv("GDRIVE_NON_INTERACTIVE", "1")
    drive = GoogleDrive(GoogleAuth(settings_file=None))
    with pytest.raises(ValueError, match="'title'.*'name'"):
        drive.CreateFile({"title": "new"}).Upload()


def test_insert_permission_rejects_a_drive_v2_field_before_signing_in(
    monkeypatch,
):
    monkeypatch.setenv("GDRIVE_NON_INTERACTIVE", "1")
    drive = GoogleDrive(GoogleAuth(settings_file=None))
    permission = {"type": "anyone", "role": "reader", "withLink": True}
    with pytest.raises(ValueError, match="'withLink'.*allowFileDiscovery"):
        drive.CreateFile({"id": "file"}).InsertPermission(permission)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("value", "omit it for type 'anyone'"),
        ("withLink", "allowFileDiscovery"),
        ("additionalRoles", "role"),
        ("expirationDate", "expirationTime"),
    ],
)
def test_insert_permission_rejects_a_drive_v2_field_and_names_its_replacement(
    mock_drive, field, replacement
):
    drive, requests = mock_drive()
    permission = {"type": "anyone", "role": "reader", field: "value"}
    with pytest.raises(ValueError, match=f"'{field}'.*{replacement}"):
        drive.CreateFile({"id": "file"}).InsertPermission(permission)
    assert not requests


def test_custom_transport_is_used_without_mutating_params(mock_drive):
    drive, default_requests = mock_drive()
    http = HttpMockSequence(
        [
            response({"id": "new"}),
            response({}),
            response({}),
            response({}),
            ({"status": "204"}, ""),
        ]
    )
    params = {"http": http}
    file = drive.CreateFile({"name": "test"})
    file.Upload(params)
    file.Upload(param=params)
    file.Trash(param=params)
    assert file["trashed"] is True
    file.UnTrash(params)
    assert file["trashed"] is False
    file.Delete(params)
    create, update, trash, untrash, delete = http.request_sequence
    assert [r[1] for r in (create, update, trash, untrash, delete)] == [
        "POST",
        "PATCH",
        "PATCH",
        "PATCH",
        "DELETE",
    ]
    assert json.loads(trash[2]) == {"trashed": True}
    assert json.loads(untrash[2]) == {"trashed": False}
    assert params == {"http": http} and not default_requests


def test_copy_sets_name_and_parent(mock_drive):
    drive, requests = mock_drive(response({"id": "copy"}))
    copy = drive.CreateFile({"id": "source"}).Copy(
        target_folder={"id": "destination"}, new_name="second"
    )
    assert copy.uploaded and copy["id"] == "copy"
    (request,) = requests
    assert urlsplit(request[0]).path.endswith("/files/source/copy")
    assert query(request)["fields"] == [DEFAULT_FILE_FIELDS]
    assert json.loads(request[2]) == {
        "name": "second",
        "parents": ["destination"],
    }


def test_copy_rejects_new_title_keyword_before_signing_in(monkeypatch):
    monkeypatch.setenv("GDRIVE_NON_INTERACTIVE", "1")
    drive = GoogleDrive(GoogleAuth(settings_file=None))
    with pytest.raises(TypeError, match="new_title"):
        drive.CreateFile({"id": "source"}).Copy(new_title="second")


def test_workspace_import_uses_source_media_type(mock_drive):
    target = "application/vnd.google-apps.spreadsheet"
    drive, requests = mock_drive(response({"id": "sheet", "mimeType": target}))
    file = drive.CreateFile({"name": "sales", "mimeType": target})
    file.SetContentString("year,total\n2026,10")
    file.Upload(media_mime_type="text/csv")
    (create,) = requests
    assert urlsplit(create[0]).path == "/upload/drive/v3/files"
    assert f'"mimeType": "{target}"'.encode() in create[2]
    assert b"Content-Type: text/csv" in create[2]
    assert file["id"] == "sheet" and file.content is None


def test_id_only_workspace_update_discards_source_bytes(mock_drive):
    target = "application/vnd.google-apps.document"
    drive, requests = mock_drive(response({"id": "doc", "mimeType": target}))
    file = drive.CreateFile({"id": "doc"})
    file.SetContentString("source")
    file.Upload({"fields": "id"}, media_mime_type="text/plain")
    assert file.content is None
    assert query(requests[0])["fields"] == ["mimeType,id"]


@pytest.mark.parametrize(
    "param, expected_fields",
    [
        (None, "*"),
        ({"fields": ""}, "*"),
        ({"fields": "id,role"}, "id,role"),
    ],
    ids=["default", "empty", "custom"],
)
def test_insert_permission_respects_projection_and_refreshes_cache(
    mock_drive, param, expected_fields
):
    permission = {
        "role": "reader",
        "type": "user",
        "emailAddress": "reader@example.test",
    }
    created = (
        {"id": "reader", "role": "reader"}
        if expected_fields == "id,role"
        else dict(permission, id="reader")
    )
    saved = dict(permission, id="reader")
    drive, requests = mock_drive(
        response(created), response({"permissions": [saved]})
    )
    file = drive.CreateFile({"id": "file"})
    assert file.InsertPermission(permission, param=param) == created
    assert file["permissions"] == [saved]
    create, refresh = requests
    assert query(create)["fields"] == [expected_fields]
    assert json.loads(create[2]) == permission
    assert refresh[1] == "GET"


def test_permissions_paginate_and_delete_from_cache(mock_drive):
    reader, owner = {"id": "reader"}, {"id": "owner"}
    drive, requests = mock_drive(
        response({"permissions": [reader], "nextPageToken": "more"}),
        response({"permissions": [owner]}),
        ({"status": "204"}, ""),
    )
    file = drive.CreateFile({"id": "file"})
    assert file.GetPermissions() == [reader, owner]
    assert file.DeletePermission("reader")
    assert file["permissions"] == [owner]
    _, next_page, delete = requests
    assert query(next_page)["pageToken"] == ["more"]
    assert urlsplit(delete[0]).path.endswith("/permissions/reader")


def test_revisions_pagination(mock_drive):
    drive, requests = mock_drive(
        response({"revisions": [{"id": "1"}], "nextPageToken": "more"}),
        response({"revisions": [{"id": "2"}]}),
    )
    assert drive.CreateFile({"id": "file"}).GetRevisions() == [
        {"id": "1"},
        {"id": "2"},
    ]
    first, second = requests
    assert urlsplit(first[0]).path.endswith("/files/file/revisions")
    assert query(first)["pageSize"] == ["1000"]
    assert query(second)["pageSize"] == ["1000"]
    assert query(second)["pageToken"] == ["more"]


@pytest.mark.parametrize("operation", ["GetPermissions", "GetRevisions"])
def test_child_list_errors_retain_drive_reason(mock_drive, operation):
    drive, _ = mock_drive(error_response(403, "rateLimitExceeded"))
    with pytest.raises(ApiRequestError) as caught:
        getattr(drive.CreateFile({"id": "file"}), operation)()
    assert caught.value.GetField("reason") == "rateLimitExceeded"


def test_refused_export_without_source_mime_type_preserves_drive_error(
    mock_drive,
):
    drive, _ = mock_drive(
        error_response(403, "fileNotDownloadable"),
        error_response(400, "conversionUnsupported"),
        response({"id": "file"}),
    )
    with pytest.raises(ApiRequestError) as caught:
        drive.CreateFile({"id": "file"}).GetContentIOBuffer()
    assert caught.value.GetField("reason") == "conversionUnsupported"


def read_stream(file, tmp_path, **kwargs):
    return b"".join(file.GetContentIOBuffer(**kwargs))


def read_disk(file, tmp_path, **kwargs):
    dest = tmp_path / "document"
    file.GetContentFile(dest, **kwargs)
    return dest.read_bytes()


def read_string(file, tmp_path, **kwargs):
    return file.GetContentString(**kwargs).encode()


def read_fetch(file, tmp_path, **kwargs):
    file.FetchContent(**kwargs)


@pytest.mark.parametrize("read", [read_stream, read_disk])
@pytest.mark.parametrize("acknowledge_abuse", [False, True])
def test_download_passes_acknowledge_abuse(
    mock_drive, tmp_path, read, acknowledge_abuse
):
    body = b"flagged-content"
    drive, requests = mock_drive(
        ({"status": "200", "content-length": str(len(body))}, body)
    )
    file = drive.CreateFile({"id": "abusive"})
    assert read(file, tmp_path, acknowledge_abuse=acknowledge_abuse) == body
    (download,) = requests
    assert query(download)["acknowledgeAbuse"] == [
        "true" if acknowledge_abuse else "false"
    ]


def test_get_content_file_reports_progress_for_each_chunk(
    mock_drive, tmp_path
):
    drive, _ = mock_drive(
        ({"status": "206", "content-range": "bytes 0-1/5"}, b"ab"),
        ({"status": "206", "content-range": "bytes 2-3/5"}, b"cd"),
        ({"status": "206", "content-range": "bytes 4-4/5"}, b"e"),
    )
    dest = tmp_path / "chunked.bin"
    progress = []
    drive.CreateFile({"id": "blob"}).GetContentFile(
        dest,
        callback=lambda done, total: progress.append((done, total)),
        chunksize=2,
    )
    assert dest.read_bytes() == b"abcde"
    assert progress == [(2, 5), (4, 5), (5, 5)]


@pytest.mark.parametrize("read", [read_disk, read_stream, read_string])
@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("document", "text/plain"),
        ("spreadsheet", "text/csv"),
        ("presentation", "text/plain"),
        ("drawing", "image/svg+xml"),
    ],
)
def test_supplied_workspace_type_goes_directly_to_export(
    mock_drive, tmp_path, read, source, target
):
    drive, requests = mock_drive(({"status": "200"}, b"export"))
    file = drive.CreateFile(
        {"id": "doc", "mimeType": f"application/vnd.google-apps.{source}"}
    )
    assert read(file, tmp_path, mimetype=target) == b"export"
    (export,) = requests
    assert urlsplit(export[0]).path == "/drive/v3/files/doc/export"
    assert query(export)["mimeType"] == [target]


@pytest.mark.parametrize("read", [read_stream, read_disk])
@pytest.mark.parametrize("known_type", [True, False], ids=["known", "id-only"])
def test_workspace_export_requests(mock_drive, read, known_type, tmp_path):
    body = BOM_UTF8 + b"text"
    responses = [({"status": "200", "content-length": str(len(body))}, body)]
    metadata = {"id": "doc", "resourceKey": "key"}
    if known_type:
        metadata["mimeType"] = "application/vnd.google-apps.document"
    else:
        responses.insert(0, error_response(403, "fileNotDownloadable"))
    drive, requests = mock_drive(*responses)
    assert (
        read(drive.CreateFile(metadata), tmp_path, remove_bom=True) == b"text"
    )
    assert len(requests) == (1 if known_type else 2)
    assert urlsplit(requests[-1][0]).path.endswith("/doc/export")
    assert all(
        r[3]["X-Goog-Drive-Resource-Keys"] == "doc/key" for r in requests
    )


@pytest.mark.parametrize("read", [read_stream, read_disk])
def test_plain_text_media_removes_bom_across_chunks(
    mock_drive, read, tmp_path
):
    drive, _ = mock_drive(
        ({"status": "206", "content-range": "bytes 0-1/5"}, BOM_UTF8[:2]),
        (
            {"status": "206", "content-range": "bytes 2-3/5"},
            BOM_UTF8[2:] + b"x",
        ),
        ({"status": "206", "content-range": "bytes 4-4/5"}, b"y"),
    )
    file = drive.CreateFile({"id": "blob"})
    assert (
        read(
            file, tmp_path, mimetype="text/plain", remove_bom=True, chunksize=2
        )
        == b"xy"
    )


def test_stream_decodes_utf8_across_chunks(mock_drive):
    drive, _ = mock_drive(
        ({"status": "206", "content-range": "bytes 0-0/2"}, b"\xc3"),
        ({"status": "206", "content-range": "bytes 1-1/2"}, b"\xa9"),
    )
    file = drive.CreateFile({"id": "blob"})
    assert (
        "".join(file.GetContentIOBuffer(encoding="utf-8", chunksize=1)) == "é"
    )


@pytest.mark.parametrize(
    "denied",
    [
        error_response(403, "insufficientFilePermissions"),
        ({"status": "403"}, '{"error":{"errors":[]}}'),
        ({"status": "503"}, "unavailable"),
    ],
)
def test_first_download_error_preserves_existing_file(
    mock_drive, tmp_path, denied
):
    drive, requests = mock_drive(denied)
    dest = tmp_path / "existing"
    dest.write_bytes(b"previous contents")
    with pytest.raises(ApiRequestError) as caught:
        drive.CreateFile({"id": "private"}).GetContentFile(dest)
    assert caught.value.error["code"] == int(denied[0]["status"])
    assert dest.read_bytes() == b"previous contents"
    assert len(requests) == 1


def test_later_download_error_leaves_completed_chunks(mock_drive, tmp_path):
    drive, _ = mock_drive(
        ({"status": "206", "content-range": "bytes 0-1/4"}, b"ab"),
        error_response(503, "backendError"),
    )
    dest = tmp_path / "existing"
    dest.write_bytes(b"previous contents")
    with pytest.raises(ApiRequestError):
        drive.CreateFile({"id": "file"}).GetContentFile(dest, chunksize=2)
    assert dest.read_bytes() == b"ab"


def test_disk_download_releases_each_chunk_before_requesting_the_next(
    mock_drive, tmp_path, monkeypatch
):
    class Chunk(bytearray):
        """A response body whose lifetime can be observed with a weak reference."""

    first = Chunk(b"ab")
    previous = weakref.ref(first)
    drive, _ = mock_drive(
        ({"status": "206", "content-range": "bytes 0-1/4"}, first),
        ({"status": "206", "content-range": "bytes 2-3/4"}, b"cd"),
    )
    del first
    transport = drive.auth.thread_local.http
    request = transport.request

    def check_request(uri, method, **kwargs):
        if kwargs["headers"]["range"] == "bytes=2-3":
            gc.collect()
            assert previous() is None
        return request(uri, method, **kwargs)

    monkeypatch.setattr(transport, "request", check_request)
    dest = tmp_path / "download"
    drive.CreateFile({"id": "file"}).GetContentFile(dest, chunksize=2)
    assert dest.read_bytes() == b"abcd"


LARGE_UPLOAD = 1024 * 1024 + 1


@pytest.mark.parametrize("existing", [False, True], ids=["create", "update"])
def test_uploading_a_small_local_file_takes_one_request(
    mock_drive, tmp_path, existing
):
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    drive, requests = mock_drive(response({"id": "file"}))
    file = drive.CreateFile({"id": "file"} if existing else {})
    file.SetContentFile(source)
    opened = file.content
    assert not requests
    file.Upload()
    assert opened.closed
    (upload,) = requests
    assert upload[1] == ("PATCH" if existing else "POST")
    path = "/upload/drive/v3/files" + ("/file" if existing else "")
    assert urlsplit(upload[0]).path == path
    assert query(upload)["uploadType"] == ["multipart"]
    assert b"payload" in upload[2]


def test_uploading_a_small_stream_sends_every_byte_when_reads_come_up_short(
    mock_drive,
):
    class ThreeBytesAtATime(io.BytesIO):
        def read(self, size=-1):
            return super().read(3)

    drive, requests = mock_drive(response({"id": "file"}))
    file = drive.CreateFile()
    file.content = ThreeBytesAtATime(b"123456789")
    file.Upload()
    (upload,) = requests
    assert b"123456789" in upload[2]


def test_uploading_a_stream_that_ends_early_raises_and_sends_nothing(
    mock_drive,
):
    class ShrinksToThreeBytes(io.BytesIO):
        def read(self, size=-1):
            self.truncate(3)
            return super().read(size)

    drive, requests = mock_drive()
    file = drive.CreateFile()
    file.content = ShrinksToThreeBytes(b"0123456789")
    with pytest.raises(EOFError, match="after 3 of 10 bytes"):
        file.Upload()
    assert not requests


@pytest.mark.parametrize("mime_type", ["message/rfc822", "multipart/mixed"])
def test_small_mime_messages_use_resumable_upload(mock_drive, mime_type):
    drive, requests = mock_drive(
        ({"status": "200", "location": "https://example.test/session"}, ""),
        response({"id": "file"}),
    )
    file = drive.CreateFile({"mimeType": mime_type})
    file.SetContentString("small")
    file.Upload()
    start, body = requests
    assert query(start)["uploadType"] == ["resumable"]
    assert body[:2] == ("https://example.test/session", "PUT")


@pytest.mark.parametrize("existing", [False, True], ids=["create", "update"])
def test_uploading_a_large_local_file_takes_two_requests(
    mock_drive, tmp_path, existing
):
    source = tmp_path / "source"
    source.write_bytes(b"x" * LARGE_UPLOAD)
    drive, requests = mock_drive(
        ({"status": "200", "location": "https://example.test/session"}, ""),
        response({"id": "file"}),
    )
    file = drive.CreateFile({"id": "file"} if existing else {})
    file.SetContentFile(source)
    opened = file.content
    assert not requests
    file.Upload()
    assert opened.closed
    start, body = requests
    assert start[1] == ("PATCH" if existing else "POST")
    path = "/upload/drive/v3/files" + ("/file" if existing else "")
    assert urlsplit(start[0]).path == path
    assert body[:2] == ("https://example.test/session", "PUT")


@pytest.mark.parametrize("fail_on_put", [False, True], ids=["session", "body"])
def test_failed_large_upload_keeps_the_file_open_until_retry_succeeds(
    mock_drive, tmp_path, monkeypatch, fail_on_put
):
    source = tmp_path / "source"
    source.write_bytes(b'{"id":"from-retried-upload"}' + b" " * LARGE_UPLOAD)
    session = (
        {"status": "200", "location": "https://example.test/session"},
        "",
    )
    drive, requests = mock_drive(
        *([session] if fail_on_put else []),
        error_response(503, "backendError"),
        session,
        ({"status": "200"}, "echo_request_body"),
        response({"id": "from-retried-upload"}),
    )
    file = drive.CreateFile()
    monkeypatch.chdir(tmp_path)
    file.SetContentFile("source")
    opened = file.content
    assert not requests
    with pytest.raises(ApiRequestError):
        file.Upload()
    assert not opened.closed
    assert [r[1] for r in requests] == (
        ["POST", "PUT"] if fail_on_put else ["POST"]
    )
    monkeypatch.chdir(tmp_path.parent)
    before = len(requests)
    file.Upload()
    assert opened.closed
    assert file["id"] == "from-retried-upload"
    assert file.content is None
    retry, upload = requests[before:]
    assert retry[:2] == requests[0][:2]
    assert upload[:2] == ("https://example.test/session", "PUT")
    source.unlink()
    file["name"] = "renamed"
    before = len(requests)
    file.Upload()
    (update,) = requests[before:]
    assert update[1] == "PATCH"
    assert urlsplit(update[0]).path == "/drive/v3/files/from-retried-upload"
    assert json.loads(update[2]) == {"name": "renamed"}


def test_failed_small_upload_keeps_the_file_open_until_retry_succeeds(
    mock_drive, tmp_path
):
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    drive, requests = mock_drive(
        error_response(503, "backendError"), response({"id": "uploaded"})
    )
    file = drive.CreateFile()
    file.SetContentFile(source)
    opened = file.content
    with pytest.raises(ApiRequestError):
        file.Upload()
    assert not opened.closed
    file.Upload()
    assert opened.closed
    assert file["id"] == "uploaded"
    failed, retried = requests
    assert b"payload" in failed[2] and b"payload" in retried[2]


def test_set_content_file_follows_directory_symlinks(
    mock_drive, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    child = tmp_path / "target" / "child"
    child.mkdir(parents=True)
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(child, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    (child.parent / "source").write_bytes(b"through symlink")
    (tmp_path / "source").write_bytes(b"beside symlink")
    source = alias.relative_to(tmp_path) / ".." / "source"
    drive, _ = mock_drive()
    file = drive.CreateFile()
    file.SetContentFile(source)
    with file.content:
        assert file.content.read() == source.read_bytes()


def test_clearing_owned_content_allows_metadata_only_update(
    mock_drive, tmp_path
):
    source = tmp_path / "file"
    source.write_bytes(b"discarded")
    drive, requests = mock_drive(
        response({"id": "existing", "name": "renamed"})
    )
    file = drive.CreateFile({"id": "existing"})
    file.SetContentFile(source)
    stream = file.content
    file.content = None
    assert stream.closed
    file["name"] = "renamed"
    file.Upload()
    (update,) = requests
    assert json.loads(update[2]) == {"name": "renamed"}


def test_replacing_content_on_a_copy_closes_only_the_owned_file(
    mock_drive, tmp_path
):
    source = tmp_path / "source"
    source.write_bytes(b"payload")
    drive, requests = mock_drive(
        error_response(503, "backendError"), response({"id": "uploaded"})
    )
    file = drive.CreateFile()
    file.SetContentFile(source)
    owned = file.content
    with pytest.raises(ApiRequestError):
        file.Upload()
    external = io.BytesIO(b"external")
    copy(file).content = external
    assert owned.closed
    file.Upload()
    file.SetContentString("replacement")
    assert external.getvalue() == b"external"
    assert [r[1] for r in requests] == ["POST", "POST"]
    assert b"external" in requests[-1][2]


def test_closed_upload_is_downloaded_only_once(mock_drive):
    drive, requests = mock_drive(
        response({"id": "file", "mimeType": "text/plain"}),
        ({"status": "200"}, b"from Drive"),
    )
    file = drive.CreateFile({"name": "note.txt"})
    with io.BytesIO(b"uploaded") as stream:
        file.content = stream
        file.Upload()

    assert file.GetContentString() == "from Drive"
    assert file.GetContentString() == "from Drive"
    assert [r[1] for r in requests] == ["POST", "GET"]


@pytest.mark.parametrize("kind", ["string", "file"])
def test_closed_pending_edit_is_never_replaced(mock_drive, tmp_path, kind):
    drive, requests = mock_drive()
    file = drive.CreateFile({"id": "file", "mimeType": "text/plain"})
    if kind == "string":
        file.SetContentString("new")
    else:
        source = tmp_path / "pending.txt"
        source.write_bytes(b"new")
        file.SetContentFile(source)
    file.content.close()

    with pytest.raises(ValueError, match="closed file"):
        file.GetContentString()
    with pytest.raises(ValueError, match="closed file"):
        file.Upload()
    assert not requests


def test_reading_a_pending_file_preserves_the_upload(mock_drive, tmp_path):
    source = tmp_path / "pending.txt"
    source.write_bytes(b"local edit")
    drive, requests = mock_drive(response({"id": "file"}))
    file = drive.CreateFile({"id": "file"})
    file.SetContentFile(source)
    file.content.seek(4)

    assert file.GetContentString() == "local edit"
    assert file.content.tell() == 4
    file.Upload()
    (update,) = requests
    assert update[1] == "PATCH"
    assert b"local edit" in update[2]


@pytest.mark.parametrize("via_copy", [False, True], ids=["direct", "copy"])
@pytest.mark.parametrize(
    ("options", "expected"),
    [({"remove_bom": True}, "new"), ({"mimetype": "text/csv"}, "\ufeffnew")],
    ids=["remove-bom", "export-mimetype"],
)
def test_replacing_content_resets_the_cached_format(
    mock_drive, via_copy, options, expected
):
    metadata = {"id": "file", "mimeType": "text/plain"}
    drive, requests = mock_drive(
        ({"status": "200"}, b"old"),
        response(metadata),
        ({"status": "200"}, BOM_UTF8 + b"new"),
    )
    file = drive.CreateFile(metadata)
    target = copy(file) if via_copy else file
    assert file.GetContentString(**options) == "old"
    assert target.GetContentString(**options) == "old"

    target.content = io.BytesIO(BOM_UTF8 + b"new")
    file.Upload()
    assert file.GetContentString() == "\ufeffnew"
    assert len(requests) == 2
    assert file.GetContentString(**options) == expected
    assert [r[1] for r in requests] == ["GET", "PATCH", "GET"]


def test_missing_field_of_a_fetched_file_raises_key_error_with_its_name(
    mock_drive,
):
    drive, _ = mock_drive(response({"id": "file", "name": "note"}))
    file = drive.CreateFile({"id": "file"})
    file.FetchMetadata()
    with pytest.raises(KeyError) as error:
        _ = file["owners"]
    assert error.value.args == ("owners",)


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("title", "'name'"),
        ("fileSize", "'size'"),
        ("alternateLink", "'webViewLink'"),
        ("modifiedDate", "'modifiedTime'"),
    ],
)
def test_reading_a_drive_v2_field_names_its_replacement(
    mock_drive, field, replacement
):
    drive, _ = mock_drive(response({"id": "file", "name": "note"}))
    file = drive.CreateFile({"id": "file"})
    with pytest.raises(KeyError) as error:
        _ = file[field]
    assert error.value.args == (field,)
    (note,) = error.value.__notes__
    assert replacement in note


def test_reading_a_field_of_a_file_without_an_id_raises_not_uploaded(
    mock_drive,
):
    drive, requests = mock_drive()
    with pytest.raises(FileNotUploadedError):
        drive.CreateFile()["name"]
    assert not requests


def test_deleting_an_api_attribute_unsets_it(mock_drive):
    drive, _ = mock_drive()
    file = drive.CreateFile({"id": "file"})
    file.uploaded = True
    del file.uploaded
    assert file.uploaded is None
    del file.uploaded


def test_api_attribute_can_be_read_from_the_class():
    assert isinstance(GoogleDriveFile.uploaded, ApiAttribute)
    assert isinstance(GoogleAuth.settings, ApiAttribute)


@pytest.mark.parametrize(
    "source,export_type,error_type,hint",
    [
        (
            "application/vnd.google-apps.shortcut",
            None,
            FileNotDownloadableError,
            "Folders and shortcuts",
        ),
        (
            "application/vnd.google-apps.spreadsheet",
            None,
            FileNotDownloadableError,
            r'GetContentString\(mimetype="text/csv"\)',
        ),
        (
            "application/vnd.google-apps.document",
            "text/csv",
            FileNotDownloadableError,
            "as text/csv",
        ),
        ("application/pdf", None, ApiRequestError, None),
    ],
)
def test_refused_export_uses_the_source_type_from_drive(
    mock_drive, source, export_type, error_type, hint
):
    drive, requests = mock_drive(
        error_response(403, "fileNotDownloadable"),
        error_response(400, "conversionUnsupported"),
        response({"mimeType": source}),
    )
    with pytest.raises(error_type, match=hint) as error:
        drive.CreateFile({"id": "file"}).GetContentIOBuffer(
            mimetype=export_type
        )
    assert len(requests) == 3
    if error_type is ApiRequestError:
        assert error.value.GetField("reason") == "fileNotDownloadable"
    if export_type == "text/csv":
        assert "GetContentString" not in str(error.value)


@pytest.mark.parametrize(
    "reason",
    ["cannotExportFile", "exportSizeLimitExceeded", "fileNotExportable"],
)
@pytest.mark.parametrize("known", [True, False])
def test_refused_workspace_export_preserves_reason(mock_drive, reason, known):
    mime = {"mimeType": "application/vnd.google-apps.document"}
    refusal = error_response(403, reason)
    replies = (
        [refusal]
        if known
        else [
            error_response(403, "fileNotDownloadable"),
            refusal,
            response(mime),
        ]
    )
    drive, requests = mock_drive(*replies)
    file = drive.CreateFile({"id": "doc", **(mime if known else {})})
    with pytest.raises(FileNotDownloadableError) as exc:
        file.GetContentIOBuffer()
    assert isinstance(exc.value.__cause__, ApiRequestError)
    assert exc.value.__cause__.GetField("reason") == reason
    assert str(exc.value) == str(exc.value.__cause__)
    assert len(requests) == len(replies)


@pytest.mark.parametrize(
    ("read", "known", "uploaded"),
    [
        pytest.param(read_disk, True, False, id="file"),
        pytest.param(read_stream, True, False, id="buffer"),
        pytest.param(read_string, True, False, id="string"),
        pytest.param(read_fetch, True, False, id="fetch"),
        pytest.param(read_disk, False, False, id="id-only-file"),
        pytest.param(read_stream, False, False, id="id-only-buffer"),
        pytest.param(read_string, False, False, id="id-only-string"),
        pytest.param(read_fetch, False, False, id="id-only-fetch"),
        pytest.param(read_string, False, True, id="uploaded-string"),
        pytest.param(read_fetch, False, True, id="uploaded-fetch"),
    ],
)
def test_export_size_limit_exceeded_raises_file_not_downloadable(
    mock_drive, tmp_path, read, known, uploaded
):
    mime = {"mimeType": "application/vnd.google-apps.spreadsheet"}
    refusal = error_response(403, "exportSizeLimitExceeded")
    prefetches = (
        not known and not uploaded and read in (read_string, read_fetch)
    )
    if known:
        replies = [refusal]
        expected = [("/drive/v3/files/doc/export", ["media"], None)]
    elif prefetches:
        replies = [response({"id": "doc", **mime}), refusal]
        expected = [
            ("/drive/v3/files/doc", ["json"], [DEFAULT_FILE_FIELDS]),
            ("/drive/v3/files/doc/export", ["media"], None),
        ]
    else:
        replies = [
            error_response(403, "fileNotDownloadable"),
            refusal,
            response(mime),
        ]
        expected = [
            ("/drive/v3/files/doc", ["media"], None),
            ("/drive/v3/files/doc/export", ["media"], None),
            ("/drive/v3/files/doc", ["json"], ["mimeType"]),
        ]
    drive, requests = mock_drive(*replies)
    file = GoogleDriveFile(
        drive.auth, {"id": "doc", **(mime if known else {})}, uploaded=uploaded
    )
    with pytest.raises(FileNotDownloadableError) as exc:
        read(file, tmp_path)
    assert isinstance(exc.value.__cause__, ApiRequestError)
    assert exc.value.__cause__.GetField("reason") == "exportSizeLimitExceeded"
    assert str(exc.value) == str(exc.value.__cause__)
    assert not (tmp_path / "document").exists()
    assert file.content is None
    assert file.uploaded is (uploaded or prefetches)
    assert [
        (urlsplit(r[0]).path, query(r).get("alt"), query(r).get("fields"))
        for r in requests
    ] == expected


@pytest.mark.parametrize("kind", ["folder", "shortcut"])
def test_refused_id_only_read_preserves_lazy_metadata(mock_drive, kind):
    drive, requests = mock_drive(
        error_response(403, "fileNotDownloadable"),
        error_response(403, "fileNotExportable"),
        response({"mimeType": f"application/vnd.google-apps.{kind}"}),
        response({"id": "file", "name": "example"}),
    )
    file = drive.CreateFile({"id": "file", "resourceKey": "key"})
    with pytest.raises(
        FileNotDownloadableError, match="Folders and shortcuts"
    ):
        file.GetContentIOBuffer()
    assert not file.uploaded
    assert file["name"] == "example"
    assert query(requests[2])["fields"] == ["mimeType"]
    assert requests[2][3]["X-Goog-Drive-Resource-Keys"] == "file/key"
    assert query(requests[3])["fields"] == [DEFAULT_FILE_FIELDS]


@pytest.mark.parametrize("known", [True, False])
def test_refused_binary_preserves_the_original_download_error(
    mock_drive, known
):
    metadata = {"mimeType": "application/pdf"}
    responses = [error_response(403, "fileNotDownloadable")]
    if not known:
        responses.extend(
            [error_response(403, "fileNotExportable"), response(metadata)]
        )
    drive, requests = mock_drive(*responses)
    file = drive.CreateFile({"id": "file", **(metadata if known else {})})
    with pytest.raises(ApiRequestError) as exc:
        file.GetContentIOBuffer()
    assert exc.value.GetField("reason") == "fileNotDownloadable"
    assert isinstance(exc.value.__cause__, HttpError)
    assert exc.value.__cause__ is exc.value.args[0]
    assert len(requests) == len(responses)


def test_set_unknown_attribute_after_listing_raises_attribute_error(
    mock_drive,
):
    drive, _ = mock_drive(response({"files": [{"id": "file", "name": "a"}]}))
    (file,) = drive.ListFile().GetList()
    with pytest.raises(AttributeError):
        file.my_tag = 1


def _pickled(protocol):
    return lambda file: pickle.loads(pickle.dumps(file, protocol=protocol))


@pytest.mark.parametrize(
    "duplicate",
    [deepcopy] + [_pickled(p) for p in range(pickle.HIGHEST_PROTOCOL + 1)],
    ids=["deepcopy"]
    + [f"pickle-{p}" for p in range(pickle.HIGHEST_PROTOCOL + 1)],
)
def test_edit_after_duplicating_a_file_leaves_the_original_unchanged(
    duplicate,
):
    original = GoogleDriveFile(
        metadata={"id": "file", "name": "a"}, uploaded=True
    )
    clone = duplicate(original)
    clone["name"] = "b"
    clone.uploaded = False
    assert clone.GetChanges() == {"name": "b"}
    assert original.GetChanges() == {}
    assert original.uploaded


@pytest.mark.parametrize("initial", [{}, {"a": 1}], ids=["empty", "filled"])
def test_get_changes_after_editing_an_api_resource_returns_the_edits(initial):
    resource = ApiResource(initial)
    resource["a"] = 2
    assert resource.GetChanges() == {"a": 2}


def test_get_changes_after_pickling_an_api_resource_with_protocol_0_keeps_edits():
    resource = ApiResource({"a": 1})
    resource["a"] = 2
    clone = pickle.loads(pickle.dumps(resource, protocol=0))
    assert clone.GetChanges() == {"a": 2}


def test_set_attribute_after_shallow_copy_changes_the_original():
    original = GoogleDriveFile(
        metadata={"id": "file", "name": "a"}, uploaded=True
    )
    clone = copy(original)
    clone.uploaded = False
    clone["name"] = "b"
    assert original.uploaded is False
    assert original["name"] == "a"


def _listed_file(number):
    file_id = f"{number:033d}"
    return {
        "id": file_id,
        "name": f"data_{number:05d}.csv",
        "mimeType": "text/csv",
        "parents": ["0" * 33],
        "trashed": False,
        "size": str(1000 + number),
        "md5Checksum": f"{number:032x}",
        "webViewLink": f"https://drive.google.com/file/d/{file_id}/view",
        "createdTime": "2026-11-30T12:34:56.789Z",
        "modifiedTime": "2026-12-01T01:02:03.456Z",
    }


def test_get_list_after_a_thousand_files_keeps_under_1600_bytes_each(
    mock_drive,
):
    page = response({"files": [_listed_file(n) for n in range(1000)]})
    drive, _ = mock_drive(page, page)
    # The first listing builds the client's caches, so the second is measured.
    drive.ListFile().GetList()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        files = drive.ListFile().GetList()
        kept = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    assert len(files) == 1000
    # CPython 3.11 retains about 1,530 bytes per file here (2,118 on main).
    assert kept / len(files) < 1600


def test_media_stream_initial_206_uses_content_range_total_and_resumes(
    mock_drive, mocker
):
    drive, requests = mock_drive(
        (
            {
                "status": "206",
                "content-length": "2",
                "content-range": "bytes 0-1/5",
            },
            b"ab",
        ),
        ({"status": "206", "content-range": "bytes 2-4/5"}, b"cde"),
    )
    stream = drive.CreateFile({"id": "file"})._GetContentStream(chunksize=2)
    first_close = mocker.spy(stream._response, "close")
    assert stream.size == 5
    assert stream.read() == b"ab"
    with pytest.raises(ConnectionError, match="after 2 of 5 bytes"):
        stream.read()
    first_close.assert_called_once_with()
    assert stream._response is None
    assert stream.read() == b"cd"
    second_close = mocker.spy(stream._response, "close")
    assert stream.read() == b"e"
    assert stream.read() is None
    assert stream.done
    second_close.assert_called_once_with()
    assert requests[1][3]["range"] == "bytes=2-"


@pytest.mark.parametrize(
    "headers",
    [
        {"status": "206"},
        {"status": "206", "content-range": "bytes 0-1/*"},
        {"status": "206", "content-range": "bytes 2-4/5"},
        {"status": "206", "content-range": "bytes 0-6/5"},
        {"status": "206", "content-range": "bytes 0-5/5"},
        {"status": "206", "content-range": "bytes 4-2/5"},
        {"status": "206", "content-range": "bytes 0-0/0"},
        {
            "status": "206",
            "content-range": "bytes 0-1/5",
            "content-encoding": "gzip",
        },
    ],
    ids=[
        "missing-range",
        "unknown-total",
        "nonzero-start",
        "end-past-total",
        "end-equals-total",
        "start-past-end",
        "zero-total",
        "encoded-206",
    ],
)
def test_media_stream_initial_206_rejects_invalid_range_and_closes(
    mock_drive, headers
):
    drive, _ = mock_drive((headers, b"ab"))
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    with pytest.raises(OSError) as caught:
        drive.CreateFile({"id": "file"})._GetContentStream(chunksize=2)
    assert caught.value.errno == errno.EIO
    assert adapter.bodies[0].closed


@pytest.mark.parametrize(
    ("headers", "body", "chunksize", "expected_prefix"),
    [
        (
            {"status": "206", "content-range": "bytes 0-1/5"},
            b"abc",
            4,
            [],
        ),
        (
            {"status": "206", "content-range": "bytes 0-1/5"},
            b"abc",
            2,
            [b"ab"],
        ),
        (
            {"status": "206", "content-range": "bytes 0-4/5"},
            b"abcdef",
            5,
            [b"abcde"],
        ),
        (
            {"status": "200", "content-length": "4"},
            b"abcde",
            2,
            [b"ab", b"cd"],
        ),
        (
            {"status": "200", "content-length": "4"},
            b"abcde",
            8,
            [],
        ),
        (
            {"status": "200", "content-length": "0"},
            b"x",
            2,
            [],
        ),
    ],
    ids=[
        "initial-206-single-chunk-overrun",
        "initial-206-next-chunk-overrun",
        "initial-206-overruns-total",
        "initial-200-next-chunk-overrun",
        "initial-200-single-chunk-overrun",
        "initial-200-empty-overrun",
    ],
)
def test_media_stream_rejects_body_overrun_before_returning_extra_bytes(
    mock_drive, headers, body, chunksize, expected_prefix
):
    drive, _ = mock_drive((headers, body))
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    stream = drive.CreateFile({"id": "file"})._GetContentStream(
        chunksize=chunksize
    )
    for expected in expected_prefix:
        assert stream.read() == expected
    with pytest.raises(OSError) as caught:
        stream.read()
    assert caught.value.errno == errno.EIO
    assert stream.progress == sum(len(chunk) for chunk in expected_prefix)
    assert adapter.bodies[0].closed
    assert stream._response is None


@pytest.mark.parametrize(
    ("resume_headers", "resume_body", "chunksize", "expected_resumed"),
    [
        ({"status": "206", "content-range": "bytes 2-6/5"}, b"cde", 2, []),
        ({"status": "206", "content-range": "bytes 2-5/5"}, b"cde", 2, []),
        ({"status": "206", "content-range": "bytes 2-1/5"}, b"cde", 2, []),
        (
            {
                "status": "206",
                "content-range": "bytes 2-4/5",
                "content-encoding": "gzip",
            },
            b"cde",
            2,
            [],
        ),
        ({"status": "206", "content-range": "bytes 2-3/5"}, b"cde", 4, []),
        (
            {"status": "206", "content-range": "bytes 2-4/5"},
            b"cdef",
            2,
            [b"cd"],
        ),
    ],
    ids=[
        "end-past-total",
        "end-equals-total",
        "start-past-end",
        "encoded-206",
        "overruns-declared-range",
        "overruns-total",
    ],
)
def test_media_stream_resumed_206_rejects_invalid_or_overrun_response(
    mock_drive,
    mocker,
    resume_headers,
    resume_body,
    chunksize,
    expected_resumed,
):
    drive, _ = mock_drive(
        ({"status": "206", "content-range": "bytes 0-1/5"}, b"ab"),
        (resume_headers, resume_body),
    )
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    stream = drive.CreateFile({"id": "file"})._GetContentStream(
        chunksize=chunksize
    )
    first_close = mocker.spy(stream._response, "close")
    assert stream.read() == b"ab"
    with pytest.raises(ConnectionError, match="after 2 of 5 bytes"):
        stream.read()
    first_close.assert_called_once_with()
    for expected in expected_resumed:
        assert stream.read() == expected
    with pytest.raises(OSError) as caught:
        stream.read()
    assert caught.value.errno == errno.EIO
    assert stream.progress == 2 + sum(len(chunk) for chunk in expected_resumed)
    assert adapter.bodies[1].closed
    assert stream._response is None


@pytest.mark.parametrize(
    ("encoding", "content_length", "expected_size"),
    [
        ("gzip", "10", None),
        ("GZIP", "10", None),
        ("identity", "2", 2),
        ("Identity", "2", 2),
        (" identity ", "2", 2),
        ("", "2", 2),
    ],
    ids=[
        "gzip",
        "gzip-upper",
        "identity",
        "identity-mixed-case",
        "identity-padded",
        "empty",
    ],
)
def test_media_stream_uses_content_length_only_for_identity_encoding(
    mock_drive, encoding, content_length, expected_size
):
    drive, _ = mock_drive(
        (
            {
                "status": "200",
                "content-encoding": encoding,
                "content-length": content_length,
            },
            b"ok",
        )
    )
    stream = drive.CreateFile({"id": "file"})._GetContentStream(chunksize=4)
    assert stream.size == expected_size
    assert stream.read() == b"ok"
    assert stream.read() is None
    assert stream.done


@pytest.mark.parametrize(
    ("headers", "chunksize", "error_type"),
    [
        ({"status": "200", "content-length": "not-a-number"}, 2, ValueError),
        ({"status": "200", "content-length": "-1"}, 2, ValueError),
        ({"status": "200", "content-length": "2"}, "bad", TypeError),
    ],
    ids=[
        "malformed-content-length",
        "negative-content-length",
        "invalid-chunksize",
    ],
)
def test_media_stream_closes_response_on_open_setup_error(
    mock_drive, headers, chunksize, error_type
):
    drive, _ = mock_drive((headers, b"ab"))
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    with pytest.raises(error_type):
        drive.CreateFile({"id": "file"})._GetContentStream(chunksize=chunksize)
    assert adapter.bodies[0].closed


def test_media_stream_closes_response_on_keyboard_interrupt_in_open(
    mock_drive, monkeypatch
):
    drive, _ = mock_drive(({"status": "200", "content-length": "2"}, b"ab"))
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    send = adapter.send

    def interrupted(request, **kwargs):
        answer = send(request, **kwargs)

        def fail(_chunksize):
            raise KeyboardInterrupt

        answer.iter_content = fail
        return answer

    monkeypatch.setattr(adapter, "send", interrupted)
    with pytest.raises(KeyboardInterrupt):
        drive.CreateFile({"id": "file"})._GetContentStream(chunksize=2)
    assert adapter.bodies[0].closed


def test_media_stream_closes_response_on_keyboard_interrupt_in_read(
    mock_drive, monkeypatch
):
    drive, _ = mock_drive(({"status": "200", "content-length": "4"}, b"abcd"))
    adapter = drive.auth.thread_local.session.get_adapter("https://")
    send = adapter.send

    def interrupted(request, **kwargs):
        answer = send(request, **kwargs)

        def pieces(_chunksize):
            yield b"ab"
            raise KeyboardInterrupt

        answer.iter_content = pieces
        return answer

    monkeypatch.setattr(adapter, "send", interrupted)
    stream = drive.CreateFile({"id": "file"})._GetContentStream(chunksize=2)
    assert stream.read() == b"ab"
    assert not adapter.bodies[0].closed
    with pytest.raises(KeyboardInterrupt):
        stream.read()
    assert adapter.bodies[0].closed
    assert stream._response is None


@pytest.mark.parametrize(
    ("params", "supports_all_drives", "include_items_from_all_drives"),
    [
        (None, "true", "true"),
        ({}, "true", "true"),
        (
            {
                "supportsAllDrives": None,
                "includeItemsFromAllDrives": None,
            },
            "true",
            "true",
        ),
        (
            {
                "supportsAllDrives": None,
                "includeItemsFromAllDrives": False,
            },
            "true",
            "false",
        ),
        ({"includeItemsFromAllDrives": False}, "true", "false"),
        ({"supportsAllDrives": False}, "false", "true"),
        (
            {
                "supportsAllDrives": False,
                "includeItemsFromAllDrives": False,
            },
            "false",
            "false",
        ),
    ],
    ids=[
        "default-none",
        "default-empty",
        "both-none",
        "none-and-false",
        "exclude-all-drives-items",
        "no-supports-all-drives",
        "both-false",
    ],
)
def test_list_file_respects_all_drives_flags(
    mock_drive,
    params,
    supports_all_drives,
    include_items_from_all_drives,
):
    drive, requests = mock_drive(response({"files": []}))
    assert drive.ListFile(params).GetList() == []
    (listing,) = requests
    qs = query(listing)
    assert qs["supportsAllDrives"] == [supports_all_drives]
    assert qs["includeItemsFromAllDrives"] == [include_items_from_all_drives]


def test_list_file_error_preserves_http_error_cause(mock_drive):
    drive, _ = mock_drive(error_response(403, "rateLimitExceeded"))
    with pytest.raises(ApiRequestError) as caught:
        drive.ListFile().GetList()
    assert isinstance(caught.value.__cause__, HttpError)
    assert caught.value.GetField("reason") == "rateLimitExceeded"
