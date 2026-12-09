import os
import posixpath
import random
import re
import time
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from shutil import rmtree

from googleapiclient.http import MediaIoBaseUpload

from pydrive2.files import FOLDER_MIME_TYPE, ApiRequestError
from pydrive2.settings import LoadSettingsFile

newline_pattern = re.compile(r"[\r\n]")

GDRIVE_USER_CREDENTIALS_DATA = "GDRIVE_USER_CREDENTIALS_DATA"

# Each live session creates one folder in root with this name prefix.
RUN_FOLDER_PREFIX = "pydrive2-test-"

TESTS_ROOTDIR = os.path.dirname(__file__)
SETTINGS_PATH = posixpath.join(TESTS_ROOTDIR, "settings/")
LOCAL_PATH = posixpath.join(TESTS_ROOTDIR, "settings/local/")


def auth_test_settings(filename, tmp_path):
    """Use local test settings if present and isolate credentials for this test."""
    local = Path(LOCAL_PATH, filename)
    settings_path = local if local.exists() else Path(SETTINGS_PATH, filename)
    settings = LoadSettingsFile(settings_path) or {}
    if settings.get("save_credentials_backend") == "file":
        settings["save_credentials_file"] = str(tmp_path / "saved.json")
    if client_file := settings.get("client_config_file"):
        settings["client_config_file"] = str(Path(TESTS_ROOTDIR, client_file))
    service = settings.get("service_config")
    data = os.getenv(GDRIVE_USER_CREDENTIALS_DATA)
    if service and data is not None:
        keyfile = tmp_path / "service.json"
        keyfile.write_text(data, encoding="utf-8")
        service["client_json_file_path"] = str(keyfile)
    elif isinstance(service, dict):
        for field in ("client_json_file_path", "client_pkcs12_file_path"):
            path = service.get(field)
            if isinstance(path, str) and path:
                service[field] = str(Path(TESTS_ROOTDIR, path))
    return settings


class PyDriveRetriableError(Exception):
    pass


def _call_once(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except ApiRequestError as exception:
        code = exception.error["code"]
        # Drive sometimes answers 409 Conflict to a delete right after the
        # file changed.
        conflict = code == 409 and exception.GetField("reason") == "conflict"
        if conflict or code in (403, 429, 500, 502, 503, 504):
            raise PyDriveRetriableError(
                f"Google API request failed: {exception}"
            ) from exception
        raise


def pydrive_retry(call, *args, **kwargs):
    # 15 tries, start at 0.5s, multiply by golden ratio, cap at 20s
    for attempt in range(14):
        try:
            return _call_once(call, *args, **kwargs)
        except PyDriveRetriableError:
            time.sleep(min(0.5 * 1.618**attempt, 20))
    return _call_once(call, *args, **kwargs)


def upload_in_parts(monkeypatch, part_size):
    """Send resumable uploads in parts of part_size and record each upload."""
    uploads = []

    def media(*args, **kwargs):
        upload = MediaIoBaseUpload(*args, **kwargs, chunksize=part_size)
        uploads.append(upload)
        return upload

    # PyDrive2 has no option for the part size, which is 100 MiB.
    monkeypatch.setattr("pydrive2.files.MediaIoBaseUpload", media)
    return uploads


def pydrive_list_item(drive, query, max_results=1000):
    param = {"q": query, "pageSize": max_results}

    file_list = drive.ListFile(param)

    # Isolate and decorate fetching of remote drive items in pages
    get_list = lambda: pydrive_retry(next, file_list, None)

    # Fetch pages until None is received, lazily flatten the thing
    return chain.from_iterable(iter(get_list, None))


def delete_run_folder(folder):
    try:
        pydrive_retry(folder.Delete)
    except ApiRequestError as error:
        if error.error["code"] != 404:
            raise


def remove_old_run_folders(drive):
    """Delete the run folders in root that are more than a day old."""
    cutoff = datetime.now(UTC) - timedelta(days=1)
    query = (
        f"'root' in parents and trashed = false"
        f" and mimeType = '{FOLDER_MIME_TYPE}'"
        f" and name contains '{RUN_FOLDER_PREFIX}'"
        f" and createdTime < '{cutoff:%Y-%m-%dT%H:%M:%S}Z'"
    )
    for folder in pydrive_list_item(drive, query):
        # Drive matches the start of any word in the name, not of the name.
        if not folder["name"].startswith(RUN_FOLDER_PREFIX):
            continue
        delete_run_folder(folder)


def CreateRandomFileName():
    return f"{random.getrandbits(128):032x}"


def StripNewlines(string):
    return newline_pattern.sub("", string)


def create_file(path, content):
    with open(path, "w") as f:
        f.write(content)


def delete_file(path):
    if os.path.exists(path):
        os.remove(path)
        return True
    return False


def delete_dir(path):
    rmtree(path, ignore_errors=True)
