from google.auth.exceptions import RefreshError as GoogleRefreshError
from googleapiclient import errors

from .apiattr import ApiAttributeMixin
from .auth import LoadAuth, RefreshError, _refresh_failure
from .files import ApiRequestError, GoogleDriveFile, GoogleDriveFileList


class GoogleDrive(ApiAttributeMixin):
    """Main Google Drive class."""

    def __init__(self, auth=None):
        """Create an instance of GoogleDrive.

        :param auth: authorized GoogleAuth instance.
        :type auth: pydrive2.auth.GoogleAuth.
        """
        ApiAttributeMixin.__init__(self)
        self.auth = auth

    def CreateFile(self, metadata=None):
        """Create an instance of GoogleDriveFile with auth of this instance.

        This method would not upload a file to GoogleDrive.

        :param metadata: file resource to initialize GoogleDriveFile with.
        :type metadata: dict.
        :returns: pydrive2.files.GoogleDriveFile -- initialized with auth of this
                  instance.
        """
        return GoogleDriveFile(auth=self.auth, metadata=metadata)

    def ListFile(self, param=None):
        """Create an instance of GoogleDriveFileList with auth of this instance.

        This method will not fetch from Files.List().

        :param param: parameter to be sent to Files.List().
        :type param: dict.
        :returns: pydrive2.files.GoogleDriveFileList -- initialized with auth of
                  this instance.
        """
        return GoogleDriveFileList(auth=self.auth, param=param)

    @LoadAuth
    def _GenerateIds(self, count, space, kind):
        """Ask Drive for IDs that new files or shortcuts can be created with."""
        request = self.auth.service.files().generateIds(
            count=count, space=space, type=kind
        )
        return self._Execute(request)["ids"]

    @LoadAuth
    def GetAbout(self, fields="*"):
        """Return information about the Google Drive of the auth instance.

        :param fields: Drive About fields to return. Defaults to all fields.
        :returns: A dictionary of Google Drive information like user, usage, quota etc.
        :raises: ApiRequestError
        """
        request = self.auth.service.about().get(fields=fields or "*")
        return self._Execute(request)

    def _Execute(self, request):
        try:
            # Threads share this object, so self.http may be another thread's.
            return request.execute(http=self.auth.thread_local.http)
        except errors.HttpError as error:
            raise ApiRequestError(error) from error
        except GoogleRefreshError as error:
            raise RefreshError(_refresh_failure(error)) from error
