import os
import posixpath
import random
import re
import time
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from shutil import copyfile, rmtree

from pydrive2.files import FOLDER_MIME_TYPE, ApiRequestError

newline_pattern = re.compile(r"[\r\n]")

GDRIVE_USER_CREDENTIALS_DATA = "GDRIVE_USER_CREDENTIALS_DATA"
DEFAULT_USER_CREDENTIALS_FILE = "/tmp/pydrive2/credentials.json"

# Each live session creates one folder in root with this name prefix.
RUN_FOLDER_PREFIX = "pydrive2-test-"

TESTS_ROOTDIR = os.path.dirname(__file__)
SETTINGS_PATH = posixpath.join(TESTS_ROOTDIR, "settings/")
LOCAL_PATH = posixpath.join(TESTS_ROOTDIR, "settings/local/")


def setup_credentials(credentials_path=DEFAULT_USER_CREDENTIALS_FILE):
    os.chdir(TESTS_ROOTDIR)
    if os.getenv(GDRIVE_USER_CREDENTIALS_DATA):
        if not os.path.exists(os.path.dirname(credentials_path)):
            os.makedirs(os.path.dirname(credentials_path), exist_ok=True)
        with open(credentials_path, "w") as credentials_file:
            credentials_file.write(os.getenv(GDRIVE_USER_CREDENTIALS_DATA))


def settings_file_path(settings_file, wkdir=LOCAL_PATH):
    template_path = SETTINGS_PATH + settings_file
    wkdir = Path(wkdir)
    local_path = wkdir / settings_file
    assert os.path.exists(template_path)
    if not os.path.exists(wkdir):
        os.makedirs(wkdir, exist_ok=True)
    if not os.path.exists(local_path):
        copyfile(template_path, local_path)
    return local_path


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
        if conflict or code in [403, 500, 502, 503, 504]:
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


def pydrive_list_item(drive, query, max_results=1000):
    param = {"q": query, "pageSize": max_results}

    file_list = drive.ListFile(param)

    # Isolate and decorate fetching of remote drive items in pages
    get_list = lambda: pydrive_retry(next, file_list, None)

    # Fetch pages until None is received, lazily flatten the thing
    return chain.from_iterable(iter(get_list, None))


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
        try:
            pydrive_retry(folder.Delete)
        except ApiRequestError as error:
            # Another session may have deleted it first.
            if error.error["code"] != 404:
                raise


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
