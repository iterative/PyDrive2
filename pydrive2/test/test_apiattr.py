from pydrive2.files import GoogleDriveFile


def test_updating_metadata_does_not_nest_previous_metadata():
    file = GoogleDriveFile(
        metadata={"id": "file", "name": "old"}, uploaded=True
    )
    file["name"] = "new"
    file.UpdateMetadata()
    assert file.metadata == {"id": "file", "name": "new"}
