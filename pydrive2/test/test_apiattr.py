from pydrive2.apiattr import ApiAttribute, ApiResource, ApiResourceList
from pydrive2.files import GoogleDriveFile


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
