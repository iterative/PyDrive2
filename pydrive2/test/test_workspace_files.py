"""Google Docs, Sheets and shortcuts against real Drive."""

import uuid

import pytest

from pydrive2.drive import GoogleDrive
from pydrive2.files import FileNotDownloadableError
from pydrive2.fs import GDriveFileSystem
from pydrive2.test.test_util import pydrive_retry

pytestmark = pytest.mark.drive

GOOGLE = "application/vnd.google-apps."


@pytest.fixture(scope="module")
def workspace_folder(service_auth):
    """A folder with a Doc, a Sheet, a shortcut to the Doc and a text file.

    Returns the folder ID and the ID of each item by name.
    """
    drive = GoogleDrive(service_auth)
    folder = drive.CreateFile(
        {"name": uuid.uuid4().hex, "mimeType": GOOGLE + "folder"}
    )
    pydrive_retry(folder.Upload)
    ids = {}

    def create(name, metadata, content=None, source_type=None):
        item = drive.CreateFile(
            {"name": name, "parents": [folder["id"]], **metadata}
        )
        if content is not None:
            item.SetContentString(content)
        pydrive_retry(item.Upload, media_mime_type=source_type)
        ids[name] = item["id"]

    create("doc", {"mimeType": GOOGLE + "document"}, "hello", "text/plain")
    create(
        "sheet", {"mimeType": GOOGLE + "spreadsheet"}, "a,b\n1,2\n", "text/csv"
    )
    create(
        "link",
        {
            "mimeType": GOOGLE + "shortcut",
            "shortcutDetails": {"targetId": ids["doc"]},
        },
    )
    create("plain.txt", {}, "plain")
    yield folder["id"], ids
    pydrive_retry(drive.CreateFile({"id": folder["id"]}).Delete)


@pytest.fixture
def fs(service_auth, workspace_folder):
    folder_id, _ = workspace_folder
    return GDriveFileSystem(folder_id, service_auth, skip_instance_cache=True)


def test_reading_a_shortcut_raises_file_not_downloadable(fs, workspace_folder):
    folder_id, _ = workspace_folder
    with pytest.raises(FileNotDownloadableError, match="shortcuts"):
        fs.cat_file(f"{folder_id}/link")


def test_reading_a_sheet_as_text_raises_file_not_downloadable(
    fs, workspace_folder
):
    folder_id, _ = workspace_folder
    with pytest.raises(FileNotDownloadableError, match="text/csv"):
        fs.cat_file(f"{folder_id}/sheet")


def test_reading_a_doc_returns_its_text(fs, workspace_folder):
    folder_id, _ = workspace_folder
    assert fs.cat_file(f"{folder_id}/doc").endswith(b"hello")


def test_du_of_a_folder_with_a_shortcut_counts_it_as_empty(
    fs, workspace_folder
):
    folder_id, _ = workspace_folder
    sizes = fs.du(folder_id, total=False)
    assert sizes[f"{folder_id}/link"] == 0
    assert sizes[f"{folder_id}/plain.txt"] == 5
    assert fs.du(folder_id) == sum(sizes.values())


@pytest.mark.parametrize("name", ["link", "sheet"])
def test_content_string_by_id_of_a_shortcut_or_sheet_raises_file_not_downloadable(
    service_auth, workspace_folder, name
):
    _, ids = workspace_folder
    file = GoogleDrive(service_auth).CreateFile({"id": ids[name]})
    with pytest.raises(FileNotDownloadableError):
        file.GetContentString()


def test_content_string_of_a_sheet_as_csv_is_its_table(
    service_auth, workspace_folder
):
    _, ids = workspace_folder
    file = GoogleDrive(service_auth).CreateFile({"id": ids["sheet"]})
    assert file.GetContentString(mimetype="text/csv").splitlines() == [
        "a,b",
        "1,2",
    ]


def test_content_file_of_a_doc_by_id_exports_pdf(
    service_auth, workspace_folder, tmp_path
):
    _, ids = workspace_folder
    file = GoogleDrive(service_auth).CreateFile({"id": ids["doc"]})
    path = tmp_path / "doc.pdf"
    file.GetContentFile(str(path), mimetype="application/pdf")
    assert path.read_bytes().startswith(b"%PDF")
