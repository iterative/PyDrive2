import os
import posixpath
import random
import re
import time
from pathlib import Path
from shutil import copyfile, rmtree

from googleapiclient.http import MediaIoBaseUpload

import pydrive2.files
from pydrive2.files import ApiRequestError

newline_pattern = re.compile(r"[\r\n]")

GDRIVE_USER_CREDENTIALS_DATA = "GDRIVE_USER_CREDENTIALS_DATA"
DEFAULT_USER_CREDENTIALS_FILE = "/tmp/pydrive2/credentials.json"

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
        if exception.error["code"] in [403, 500, 502, 503, 504]:
            raise PyDriveRetriableError("Google API request failed")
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
    monkeypatch.setattr(pydrive2.files, "MediaIoBaseUpload", media)
    return uploads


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
