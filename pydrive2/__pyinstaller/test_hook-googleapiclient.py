import subprocess
import sys

import pytest
from PyInstaller import __main__ as pyi_main

_APP_SOURCE = """
from importlib.metadata import version
from importlib.resources import files

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

import pydrive2.files


assert version("google-api-python-client")
documents = files("googleapiclient.discovery_cache.documents")
assert documents.joinpath("drive.v3.json").is_file()
service = build(
    "drive",
    "v3",
    credentials=Credentials("test-token"),
    cache_discovery=False,
    static_discovery=True,
)
assert hasattr(service, "files")
"""


# TODO: Remove this skip once the PyInstaller fix is verified in #399.
@pytest.mark.skipif(
    sys.platform == "win32" and sys.version_info[:2] == (3, 15),
    reason="PyInstaller omits python3t.dll on Windows with Python 3.15",
)
def test_pyi_hook_google_api_client(tmp_path):
    app_name = "userapp"
    workpath = tmp_path / "build"
    distpath = tmp_path / "dist"
    app = tmp_path / f"{app_name}.py"
    app.write_text(_APP_SOURCE)
    pyi_main.run(
        [
            "--workpath",
            str(workpath),
            "--distpath",
            str(distpath),
            "--specpath",
            str(tmp_path),
            str(app),
        ],
    )
    subprocess.run([str(distpath / app_name / app_name)], check=True)
