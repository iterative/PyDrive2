from googleapiclient import errors

from .apiattr import ApiAttributeMixin
from .auth import LoadAuth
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
    def GetAbout(self, fields="*"):
        """Return information about the Google Drive of the auth instance.

        :param fields: Drive About fields to return. Defaults to all fields.
        :returns: A dictionary of Google Drive information like user, usage, quota etc.
        """
        return (
            self.auth.service.about()
            .get(fields=fields or "*")
            .execute(http=self.http)
        )

    @LoadAuth
    def GenerateIds(self, count=10, space="drive"):
        """Ask Drive for IDs that new files can be created with.

        Pass one to ``Upload(new_id=...)`` or ``Copy(new_id=...)``. Drive
        refuses a second file with the same ID, so a create whose answer was
        lost can be repeated without making a duplicate.

        :param count: how many IDs to return.
        :type count: int
        :param space: 'drive' or 'appDataFolder', where the files will be.
        :type space: str
        :returns: list of str -- unused file IDs.
        :raises: ApiRequestError
        """
        request = self.auth.service.files().generateIds(
            count=count, space=space
        )
        try:
            return request.execute(http=self.auth.thread_local.http)["ids"]
        except errors.HttpError as error:
            raise ApiRequestError(error) from error
