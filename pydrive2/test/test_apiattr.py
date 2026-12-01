"""Test ApiAttr functions."""

import pytest

from pydrive2.drive import GoogleDrive
from pydrive2.test.test_util import pydrive_retry

pytestmark = pytest.mark.drive


@pytest.fixture
def file1(service_auth):
    file = GoogleDrive(service_auth).CreateFile()
    pydrive_retry(file.Upload)
    yield file
    pydrive_retry(file.Delete)


def test_UpdateMetadataNotInfinitelyNesting(file1):
    # Verify 'metadata' field present.
    assert file1.metadata is not None
    pydrive_retry(file1.UpdateMetadata)

    # Verify 'metadata' field still present.
    assert file1.metadata is not None
    # Ensure no 'metadata' field in 'metadata' (i.e. nested).
    assert "metadata" not in file1.metadata
