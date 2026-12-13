from pydrive2.apiattr import ApiAttribute, ApiResource, ApiResourceList
from pydrive2.files import GoogleDriveFile
from pydrive2.test.http_mock import response


def test_updating_metadata_does_not_nest_previous_metadata():
    file = GoogleDriveFile(
        metadata={"id": "file", "name": "old"}, uploaded=True
    )
    file["name"] = "new"
    file.UpdateMetadata()
    assert file.metadata == {"id": "file", "name": "new"}


def test_get_changes_treats_clean_none_value_as_unchanged():
    resource = ApiResource({"x": None})
    assert resource.GetChanges() == {}


def test_get_changes_reports_edits_to_and_from_none():
    resource = ApiResource({"x": None, "y": "a"})
    resource["x"] = "a"
    resource["y"] = None
    resource["z"] = None
    assert resource.GetChanges() == {"x": "a", "y": None, "z": None}
    resource.UpdateMetadata()
    assert resource.GetChanges() == {}


def test_api_resource_list_stores_auth_and_metadata():
    assert not hasattr(ApiResource, "auth")
    assert isinstance(ApiResourceList.auth, ApiAttribute)
    sentinel = object()
    listing = ApiResourceList(auth=sentinel, metadata={"q": "trashed = false"})
    assert listing.auth is sentinel
    assert listing == {"q": "trashed = false"}
    assert listing.metadata == {}
    assert "metadata" not in listing.attr
    assert not hasattr(listing, "dirty")


def test_list_file_get_changes_reads_params_without_fetching_pages(mock_drive):
    drive, requests = mock_drive(
        response({"files": [{"id": "file"}], "nextPageToken": "next"})
    )
    listing = drive.ListFile(
        {"q": "trashed = false", "pageToken": "start", "x": None}
    )
    assert listing.GetChanges() == {
        "q": "trashed = false",
        "pageToken": "start",
        "x": None,
    }
    assert requests == []
    assert listing["pageToken"] == "start"

    listing.UpdateMetadata()
    assert listing.GetChanges() == {}
    assert requests == []
    assert listing["pageToken"] == "start"

    listing["q"] = "name = 'a'"
    listing["y"] = None
    assert listing.GetChanges() == {"q": "name = 'a'", "y": None}
    assert requests == []
    assert listing["pageToken"] == "start"
