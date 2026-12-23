# Original author: Evren Yurtesen - https://github.com/yurtesen/

"""
Uploads a file to a specific folder in Google Drive and converts it to a
Google Doc/Sheet/etc. if possible.

usage: upload.py <Google Drive folder ID> <local file path>
example usage: upload.py 0B5XXXXY9KddXXXXXXXA2c3ZXXXX /path/to/my/file
"""

import mimetypes
import sys
from pathlib import Path

from pydrive2.auth import GoogleAuth
from pydrive2.drive import GoogleDrive

if len(sys.argv) != 3:
    sys.exit("usage: upload.py <Google Drive folder ID> <local file path>")

parent_id = sys.argv[1]
local_path = sys.argv[2]
file_name = Path(local_path).name

gauth = GoogleAuth(settings_file=Path(__file__).with_name("settings.yaml"))
gauth.CommandLineAuth()
drive = GoogleDrive(gauth)


def _escape_query_literal(value: str) -> str:
    # Drive query string literals escape backslashes and single quotes.
    return value.replace("\\", "\\\\").replace("'", "\\'")


escaped_parent_id = _escape_query_literal(parent_id)
escaped_name = _escape_query_literal(file_name)
file_list = drive.ListFile(
    {
        "q": (
            f"'{escaped_parent_id}' in parents "
            f"and name='{escaped_name}' and trashed=false"
        )
    }
).GetList()

# Drive name queries can include names that differ only in case.
file_list = [item for item in file_list if item["name"] == file_name]
# If file is found, update it, otherwise create new file.
if len(file_list) > 1:
    sys.exit("Multiple files match. Choose a unique destination name.")
if file_list:
    drive_file = file_list[0]
else:
    drive_file = drive.CreateFile({"parents": [parent_id]})

# Upload new file content.
drive_file.SetContentFile(local_path)
drive_file["name"] = file_name
source_type = mimetypes.guess_type(local_path)[0] or "application/octet-stream"
if not file_list:
    targets = drive.GetAbout(fields="importFormats")["importFormats"].get(
        source_type, []
    )
    if targets:
        drive_file["mimeType"] = targets[0]
drive_file.Upload(media_mime_type=source_type)
