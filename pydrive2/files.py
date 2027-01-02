import codecs
import contextlib
import copy
import errno
import io
import json
import mimetypes
import os
import re
from typing import TYPE_CHECKING

import httplib2
from googleapiclient import errors
from googleapiclient.http import (
    DEFAULT_CHUNK_SIZE,
    MediaIoBaseDownload,
    MediaIoBaseUpload,
)

from .apiattr import (
    ApiAttribute,
    ApiResource,
    ApiResourceList,
)
from .auth import LoadAuth

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "DEFAULT_FILE_FIELDS",
    "FOLDER_MIME_TYPE",
    "MIME_TYPE_TO_BOM",
    "SHORTCUT_MIME_TYPE",
    "ApiRequestError",
    "FileNotDownloadableError",
    "FileNotUploadedError",
    "GoogleDriveFile",
    "GoogleDriveFileList",
    "MediaIoReadable",
]

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
SHORTCUT_MIME_TYPE = "application/vnd.google-apps.shortcut"
DEFAULT_FILE_FIELDS = (
    "id,name,mimeType,description,parents,trashed,size,md5Checksum,"
    "resourceKey,webViewLink,createdTime,modifiedTime"
)

# File-level refusals keep Drive's message. Format refusals name the requested type.
_EXPORT_FILE_REFUSALS = {
    "cannotExportFile",
    "exportSizeLimitExceeded",
    "fileNotExportable",
}
_EXPORT_FORMAT_REFUSALS = _EXPORT_FILE_REFUSALS | {
    "conversionUnsupported",
    "exportFormatNotFound",
}
_EXPORT_REFUSALS = _EXPORT_FORMAT_REFUSALS | {"badRequest"}
_NO_CONTENT_TYPES = frozenset({FOLDER_MIME_TYPE, SHORTCUT_MIME_TYPE})

_WORKSPACE_EXPORT_TYPES = frozenset(
    {
        "application/vnd.google-apps.document",
        "application/vnd.google-apps.spreadsheet",
        "application/vnd.google-apps.presentation",
        "application/vnd.google-apps.drawing",
    }
)
_ROOT_ALIASES = frozenset({"root", "appDataFolder"})

# Drive v3 ignores fields it does not know, so these would be dropped silently.
_V2_FILE_FIELDS = {
    "title": "'name'",
    "createdDate": "'createdTime'",
    "modifiedDate": "'modifiedTime'",
    "lastViewedByMeDate": "'viewedByMeTime'",
    "labels": "top-level fields such as 'starred' and 'trashed'",
    "indexableText": "{'contentHints': {'indexableText': text}}",
    "thumbnail": "{'contentHints': {'thumbnail': thumbnail}}",
}
_V2_READ_ONLY_FILE_FIELDS = {
    "fileSize": "'size'",
    "alternateLink": "'webViewLink'",
}
_V2_PERMISSION_FIELDS = {
    "value": "'emailAddress' or 'domain' (or omit it for type 'anyone')",
    "withLink": "'allowFileDiscovery' with the opposite value",
    "additionalRoles": "a 'role' such as 'commenter'",
    "expirationDate": "'expirationTime'",
}

# Fields that an upload can change and that hold a list of strings or a
# dict of strings.
_EDITABLE_FLAT_FIELDS = ("appProperties", "parents", "properties")
# Fields that an upload can change and that hold dicts inside.
_EDITABLE_NESTED_FIELDS = (
    "contentHints",
    "contentRestrictions",
    "downloadRestrictions",
)


def _saved_copy(values):
    """Copy of the values to find edits by when uploading.

    Values that an upload can change get their own copy, so that an edit
    made in place, such as file["appProperties"]["stage"] = "done", shows
    up as a change.
    """
    saved = dict(values)
    for key in _EDITABLE_FLAT_FIELDS:
        if key in saved:
            saved[key] = copy.copy(saved[key])
    for key in _EDITABLE_NESTED_FIELDS:
        if key in saved:
            saved[key] = copy.deepcopy(saved[key])
    return saved


# One request must send its whole body within http_timeout, so keep it small.
_SINGLE_REQUEST_UPLOAD_SIZE = 1024 * 1024
# The Google client cannot put these in a one-request body as raw bytes.
_RESUMABLE_ONLY_MAIN_TYPES = {"message", "multipart"}


def _fits_one_request(size, mime_type):
    main_type, _, subtype = mime_type.partition("/")
    return (
        size <= _SINGLE_REQUEST_UPLOAD_SIZE
        and bool(subtype)
        and main_type.lower() not in _RESUMABLE_ONLY_MAIN_TYPES
    )


def _read_from_start(stream, size):
    """Read size bytes, asking again when a read returns fewer."""
    stream.seek(0)
    data = bytearray()
    while len(data) < size:
        part = stream.read(size - len(data))
        if not part:
            raise EOFError(
                f"The content ended after {len(data)} of {size} bytes"
            )
        data += part
    return bytes(data)


def _content_bytes(stream):
    """Read a seekable binary stream without moving its position."""
    if isinstance(stream, io.BytesIO):
        return stream.getvalue()
    position = stream.tell()
    stream.seek(0)
    try:
        return stream.read()
    finally:
        stream.seek(position)


# Usage: MIME_TYPE_TO_BOM['<Google Drive mime type>']['<download mimetype>'].
MIME_TYPE_TO_BOM = {
    "application/vnd.google-apps.document": {"text/plain": "\ufeff".encode()}
}


def _ensure_field(fields, required):
    """Include a top-level field in a Drive partial-response selector."""
    fields = fields.strip()
    start = depth = 0
    for index, char in enumerate(fields + ","):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            if fields[start:index].strip() in (required, "*"):
                return fields
            start = index + 1
    return f"{required},{fields}" if fields else required


def _reject_v2_fields(body, renamed):
    for old, new in renamed.items():
        if old in body:
            raise ValueError(
                f"{old!r} is a Drive API v2 field that Drive API v3 ignores. "
                f"Use {new} instead."
            )


def _reject_v2_file_metadata(metadata):
    _reject_v2_fields(metadata, _V2_FILE_FIELDS)
    if "parents" in metadata:
        parents = metadata["parents"]
        if not isinstance(parents, (list, tuple)) or not all(
            isinstance(parent, str) for parent in parents
        ):
            raise TypeError(
                "Drive API v3 expects 'parents' to be a list of parent ID "
                "strings, for example {'parents': [folder_id]}."
            )
    if isinstance(metadata.get("properties"), (list, tuple)):
        raise TypeError(
            "Drive API v3 misreads a list of properties. Pass a mapping, for "
            "example {'properties': {key: value}}, and use 'appProperties' "
            "for private ones."
        )


class FileNotUploadedError(RuntimeError):
    """Error trying to access metadata of file that is not uploaded."""


class ApiRequestError(OSError):
    def __init__(self, http_error):
        assert isinstance(http_error, errors.HttpError)
        try:
            content = json.loads(http_error.content)
        except (ValueError, UnicodeError):
            content = {}
        error = content.get("error") if isinstance(content, dict) else None
        self.error = dict(error) if isinstance(error, dict) else {}
        self.error.setdefault("code", http_error.resp.status)

        # Initialize args for backward compatibility
        super().__init__(http_error)

    def GetField(self, field):
        """Returns the `field` from the first error"""
        details = self.error.get("errors") or [{}]
        return details[0].get(field, "")

    def _is_media_refusal(self):
        return (
            self.error.get("code") == 403
            and self.GetField("reason") == "fileNotDownloadable"
        )


def _is_binary_mime_type(mime_type):
    return bool(
        mime_type and not mime_type.startswith("application/vnd.google-apps.")
    )


class FileNotDownloadableError(RuntimeError):
    """Error trying to download file that is not downloadable."""


class _FileMetadataPages(ApiResourceList):
    """Drive file metadata, one API response per iteration."""

    @LoadAuth
    def _GetList(self):
        params = dict(self)
        for key in ("supportsAllDrives", "includeItemsFromAllDrives"):
            if params.get(key) is None:
                params[key] = True
        fields = params.get("fields") or f"files({DEFAULT_FILE_FIELDS})"
        # Keep the cursor even when the caller selects only file fields.
        params["fields"] = _ensure_field(fields, "nextPageToken")
        try:
            self.metadata = (
                self.auth.service.files()
                .list(**params)
                .execute(http=self.http)
            )
        except errors.HttpError as error:
            raise ApiRequestError(error) from error

        return self.metadata.get("files", [])


class GoogleDriveFileList(_FileMetadataPages):
    """GoogleDriveFile objects returned by Drive's files.list API."""

    def __init__(self, auth=None, param=None):
        super().__init__(auth=auth, metadata=param)

    def _GetList(self):
        return [
            GoogleDriveFile(self.auth, metadata, uploaded=True)
            for metadata in super()._GetList()
        ]


class _IoBuffer:
    """Lightweight retention of one chunk."""

    def __init__(self):
        self.chunk = b""

    def write(self, chunk):
        self.chunk = chunk

    def read(self):
        chunk, self.chunk = self.chunk, b""
        return chunk


class MediaIoReadable:
    def __init__(
        self,
        request,
        encoding=None,
        pre_buffer=True,
        remove_prefix=b"",
        chunksize=DEFAULT_CHUNK_SIZE,
    ):
        """File-like wrapper around MediaIoBaseDownload.

        :param pre_buffer: Whether to read one chunk into an internal buffer
            immediately in order to raise any potential errors.
        :param remove_prefix: Bytes prefix to remove from the start of the
            stream.
        :raises: ApiRequestError
        """
        self.done = False
        self._fd = _IoBuffer()
        self.downloader = MediaIoBaseDownload(
            self._fd, request, chunksize=chunksize
        )
        self.size = None
        self.progress = 0
        self._decoder = (
            codecs.getincrementaldecoder(encoding)() if encoding else None
        )
        self._prefix = remove_prefix
        self._buffer = self._read_chunk() if pre_buffer else None

    def _next_chunk(self):
        try:
            status, self.done = self.downloader.next_chunk()
        except errors.HttpError as error:
            raise ApiRequestError(error) from error
        self.size = status.total_size
        self.progress = status.resumable_progress
        return self._fd.read()

    def _read_chunk(self):
        chunk = self._next_chunk()
        if self._prefix:
            while (
                not self.done
                and len(chunk) < len(self._prefix)
                and self._prefix.startswith(chunk)
            ):
                chunk += self._next_chunk()
            chunk = chunk.removeprefix(self._prefix)
            self._prefix = b""
        if self._decoder:
            return self._decoder.decode(chunk, final=self.done)
        return chunk

    def read(self):
        """Return the next chunk, or None at end of stream."""
        if self._buffer is not None:
            chunk, self._buffer = self._buffer, None
            return chunk
        if self.done:
            return None
        return self._read_chunk()

    def __iter__(self):
        return iter(self.read, None)

    def __len__(self):
        return self.size


def _http_error(response, uri):
    """The error the Google client raises for this answer."""
    with response:
        content = response.content
    resp = httplib2.Response(
        {**response.headers, "status": str(response.status_code)}
    )
    resp.reason = response.reason
    return errors.HttpError(resp, content, uri=uri)


def _is_identity_encoding(response):
    """Whether the response body is sent without content decoding."""
    encoding = (
        (response.headers.get("content-encoding") or "").strip(" \t").lower()
    )
    return encoding in ("", "identity")


def _range_answer(response):
    """The first byte, last byte, and total size in a 206 answer, else None."""
    if response.status_code != 206 or not _is_identity_encoding(response):
        return None
    match = re.fullmatch(
        r"bytes ([0-9]+)-([0-9]+)/([0-9]+)",
        (response.headers.get("content-range") or "").strip(" \t"),
    )
    if not match:
        return None
    start, end, total = int(match[1]), int(match[2]), int(match[3])
    if not (start <= end < total):
        return None
    return (start, end, total)


class _MediaStream:
    """Media read in pieces from one streaming response.

    After a failed read, the next read asks Drive for the rest, starting at
    the first byte not returned yet.
    """

    def __init__(self, session, request, chunksize, timeout):
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() != "accept-encoding"
        }
        # Bytes as Drive stores them keep a resumed range at the right offset.
        headers["accept-encoding"] = "identity"
        self._session = session
        self._uri = request.uri
        self._headers = headers
        self._chunksize = chunksize
        self._timeout = timeout
        self._response = None
        self._response_end: int | None = None
        self.size: int | None = None
        self.progress = 0
        self.done = False
        self._pieces: Iterator[bytes] | None = self._open()

    def _open(self):
        headers = dict(self._headers)
        if self.progress:
            headers["range"] = f"bytes={self.progress}-"
        # Named here, the bundle is not replaced by REQUESTS_CA_BUNDLE.
        response = self._session.get(
            self._uri,
            headers=headers,
            stream=True,
            timeout=self._timeout,
            verify=self._session.verify,
        )
        try:
            self._response = response
            expected = (
                (200, 206, 404, 410, 416) if self.progress else (200, 206)
            )
            if response.status_code not in expected:
                raise ApiRequestError(_http_error(response, self._uri))
            size: int | None
            response_end: int | None
            if self.progress or response.status_code == 206:
                answer = _range_answer(response)
                if (
                    answer is None
                    or answer[0] != self.progress
                    or (
                        self.progress
                        and self.size is not None
                        and answer[2] != self.size
                    )
                ):
                    message = (
                        "Drive cannot continue this download from byte "
                        f"{self.progress}; it changed or must start over"
                        if self.progress
                        else "Drive returned an unexpected partial response "
                        "for the start of this download"
                    )
                    raise OSError(errno.EIO, message)
                _, end, size = answer
                response_end = end + 1
            elif _is_identity_encoding(response):
                length = response.headers.get("content-length")
                if length and not re.fullmatch(r"[0-9]+", length.strip(" \t")):
                    raise ValueError(f"Invalid Content-Length: {length!r}")
                size = response_end = int(length) if length else None
            else:
                size = response_end = None
            pieces = response.iter_content(self._chunksize)
            self.size = size
            self._response_end = response_end
            return pieces
        except BaseException:
            self.close()
            raise

    def read(self):
        """Return the next piece of up to chunksize bytes, or None at the end."""
        if self.done:
            return None
        try:
            if self._pieces is None:
                self._pieces = self._open()
            piece = next(self._pieces, None)
            if piece is None:
                if self.progress < (self.size or 0):
                    raise ConnectionError(
                        f"The download ended after {self.progress} of "
                        f"{self.size} bytes"
                    )
                self.done = True
                self.close()
                return None
            next_progress = self.progress + len(piece)
            if (
                self._response_end is not None
                and next_progress > self._response_end
            ):
                raise OSError(
                    errno.EIO,
                    "Drive sent more bytes than declared for this download "
                    f"({next_progress} > {self._response_end})",
                )
            self.progress = next_progress
            return piece
        except BaseException:
            self.close()
            raise

    def close(self):
        """Release the connection."""
        response = self._response
        self._response = self._pieces = self._response_end = None
        if response is not None:
            response.close()


class _FileState:
    """The attributes a shallow copy of a file shares with the original."""

    __slots__ = (
        "auth",
        "content",
        "content_changed",
        "export_mimetype",
        "has_bom",
        "metadata",
        "owns_content",
        "uploaded",
    )

    def __getstate__(self):
        # Pickle protocols 0 and 1 save slots only when a class defines this.
        return object.__getstate__(self)


class _SharedAttribute(ApiAttribute):
    """An API attribute kept in the state a file's shallow copies share."""

    def __get__(self, obj, objtype=None):
        return self if obj is None else getattr(obj._state, self.name, None)

    def __set__(self, obj, value):
        setattr(obj._state, self.name, value)

    def __delete__(self, obj):
        with contextlib.suppress(AttributeError):
            delattr(obj._state, self.name)


class GoogleDriveFile(ApiResource):
    """Google Drive File instance.

    Inherits ApiResource which inherits dict.
    Can access and modify metadata like dictionary.
    """

    # Listings keep many of these, so they have slots instead of dictionaries.
    __slots__ = ("__weakref__", "_state", "http")

    auth = _SharedAttribute("auth")
    metadata = _SharedAttribute("metadata")
    uploaded = _SharedAttribute("uploaded")
    has_bom = _SharedAttribute("has_bom")
    _export_mimetype = _SharedAttribute("export_mimetype")
    _content = _SharedAttribute("content")
    _owns_content = _SharedAttribute("owns_content")
    _content_changed = _SharedAttribute("content_changed")

    def __init__(self, auth=None, metadata=None, uploaded=False):
        """Create an instance of GoogleDriveFile.

        :param auth: authorized GoogleAuth instance.
        :type auth: pydrive2.auth.GoogleAuth
        :param metadata: file resource to initialize GoogleDriveFile with.
        :type metadata: dict.
        :param uploaded: True if this file is confirmed to be uploaded.
        :type uploaded: bool.
        """
        self._state = _FileState()
        ApiResource.__init__(self)
        self.http = None
        self._content = None
        self._owns_content = False
        self._content_changed = False
        self.auth = auth
        self.uploaded = uploaded
        if uploaded:
            self.UpdateMetadata(metadata)
        elif metadata:
            self.update(metadata)
        self.has_bom = True
        self._export_mimetype = None

    def UpdateMetadata(self, metadata=None):
        """Update metadata and mark all of them to be clean."""
        if metadata:
            self.update(metadata)
        self.metadata = _saved_copy(self)

    def __getitem__(self, key):
        """Overwrites manner of accessing Files resource.

        If this file instance is not uploaded and id is specified,
        it will try to look for metadata with Files.get().

        :param key: key of dictionary query.
        :type key: str.
        :returns: value of Files resource
        :raises: KeyError, FileNotUploadedError
        """
        if key not in self and not self.uploaded:
            if not self.get("id"):
                raise FileNotUploadedError()
            self.FetchMetadata()
        try:
            return dict.__getitem__(self, key)
        except KeyError as error:
            renamed = _V2_FILE_FIELDS | _V2_READ_ONLY_FILE_FIELDS
            if key in renamed:
                error.add_note(
                    f"{key!r} is a Drive API v2 field. "
                    f"Drive API v3 uses {renamed[key]}."
                )
            raise

    @property
    def content(self):
        return self._content

    @content.setter
    def content(self, stream):
        if self._owns_content and self._content is not stream:
            self._content.close()
            self._owns_content = False
        self._content = stream
        self._content_changed = stream is not None
        self._export_mimetype = None
        self.has_bom = True

    def SetContentString(self, content, encoding="utf-8"):
        """Set content of this file to be a string.

        Creates io.BytesIO instance of utf-8 encoded string.
        Sets mimeType to be 'text/plain' if not specified and file id is not
        set (means that we are uploading this file for the first time).

        :param encoding: The encoding to use when setting the content of this file.
        :type encoding: str
        :param content: content of the file in string.
        :type content: str
        """
        self.content = io.BytesIO(content.encode(encoding))
        if self.get("mimeType") is None and self.get("id") is None:
            self["mimeType"] = "text/plain"

    def SetContentFile(self, filename):
        """Open a local file for upload.

        Sets metadata 'name' and 'mimeType' automatically if not specified and
        the file is uploaded for the first time (id is not set).

        :param filename: name of the file to be uploaded.
        :type filename: str.
        """
        self.content = open(filename, "rb")  # noqa: SIM115 - retained for upload
        self._owns_content = True
        if self.get("id") is None:
            if self.get("name") is None:
                self["name"] = os.path.basename(filename)
            if self.get("mimeType") is None:
                self["mimeType"] = (
                    mimetypes.guess_type(filename)[0]
                    or "application/octet-stream"
                )

    def GetContentString(
        self, mimetype=None, encoding="utf-8", remove_bom=False
    ):
        """Get content of this file as a string.

        Pending edits are read locally. If the stream is closed, a pending
        edit raises ValueError and an uploaded file is fetched from Drive.

        :param mimetype: The mimetype of the content string.
        :type mimetype: str

        :param encoding: The encoding to use when decoding the byte string.
        :type encoding: str

        :param remove_bom: Whether to strip a known BOM.
        :type remove_bom: bool

        :returns: File content decoded with the requested encoding.
        :raises: ApiRequestError, FileNotUploadedError, FileNotDownloadableError
        """
        if not self._content_changed and (
            not isinstance(self.content, io.BytesIO)
            or self.content.closed
            or self.has_bom == remove_bom
            or self._export_mimetype != mimetype
        ):
            self.FetchContent(mimetype, remove_bom)
        return _content_bytes(self.content).decode(encoding)

    def GetContentFile(
        self,
        filename,
        mimetype=None,
        remove_bom=False,
        callback=None,
        chunksize=DEFAULT_CHUNK_SIZE,
        acknowledge_abuse=False,
    ):
        """Save content of this file as a local file.

        The destination is opened after the first successful read. If a later
        read fails, the destination contains the chunks written so far.

        :param filename: name of the file to write to.
        :type filename: str
        :param mimetype: mimeType of the file.
        :type mimetype: str
        :param remove_bom: Whether to remove the byte order marking.
        :type remove_bom: bool
        :param callback: passed two arguments: (total transferred, file size).
        :type callback: callable
        :param chunksize: chunksize in bytes (standard 100 MB(1024*1024*100))
        :type chunksize: int
        :param acknowledge_abuse: Acknowledging the risk and download file
            identified as abusive.
        :type acknowledge_abuse: bool
        :raises: ApiRequestError, FileNotUploadedError, FileNotDownloadableError
        """
        stream = self.GetContentIOBuffer(
            mimetype=mimetype,
            remove_bom=remove_bom,
            chunksize=chunksize,
            acknowledge_abuse=acknowledge_abuse,
        )
        # The pre-buffered first response determines whether the file is readable.
        with open(filename, "wb") as fd:
            for chunk in stream:
                fd.write(chunk)
                # Release the response body before the next HTTP request.
                del chunk
                if callback:
                    callback(stream.progress, stream.size)

    @LoadAuth
    def GetContentIOBuffer(
        self,
        mimetype=None,
        encoding=None,
        remove_bom=False,
        chunksize=DEFAULT_CHUNK_SIZE,
        acknowledge_abuse=False,
    ):
        """Return a sequential reader over Drive download or export chunks.

        Iterate over the reader or call its read() method once per chunk.
        Chunks are bytes unless an encoding is supplied.

        :param mimetype: mimeType of the file.
        :type mimetype: str
        :param encoding: The encoding to use when decoding the byte string.
        :type encoding: str
        :param remove_bom: Whether to remove the byte order marking.
        :type remove_bom: bool
        :param chunksize: default read()/iter() chunksize.
        :type chunksize: int
        :param acknowledge_abuse: Acknowledging the risk and download file
            identified as abusive.
        :type acknowledge_abuse: bool
        :returns: MediaIoReadable -- file-like object.
        :raises: ApiRequestError, FileNotUploadedError, FileNotDownloadableError
        """

        def open_stream(request, content_type):
            prefix = self._GetBOM(content_type) if remove_bom else b""
            return MediaIoReadable(
                self._WrapRequest(request),
                encoding=encoding,
                remove_prefix=prefix,
                chunksize=chunksize,
            )

        file_id = self._FileId()
        files = self.auth.service.files()
        source_type = self._SourceMimeType()
        download_error = None
        if source_type in _NO_CONTENT_TYPES:
            raise FileNotDownloadableError(
                "Folders and shortcuts have no content"
            )
        if source_type not in _WORKSPACE_EXPORT_TYPES:
            request = files.get_media(
                fileId=file_id,
                acknowledgeAbuse=acknowledge_abuse,
                supportsAllDrives=True,
            )
            try:
                return open_stream(request, mimetype or source_type)
            except ApiRequestError as error:
                if not error._is_media_refusal() or _is_binary_mime_type(
                    source_type
                ):
                    raise
                download_error = error

        export_type = mimetype or "text/plain"
        request = files.export_media(fileId=file_id, mimeType=export_type)
        try:
            return open_stream(request, export_type)
        except ApiRequestError as error:
            reason = error.GetField("reason")
            if reason not in _EXPORT_REFUSALS:
                raise
            if not source_type:
                source_type = self._FetchMimeType()
            if not source_type:
                raise
            if source_type in _NO_CONTENT_TYPES:
                raise FileNotDownloadableError(
                    "Folders and shortcuts have no content"
                ) from error
            if download_error is not None and _is_binary_mime_type(
                source_type
            ):
                raise download_error from download_error.__cause__
            if reason in _EXPORT_FILE_REFUSALS:
                raise FileNotDownloadableError(str(error)) from error
            message = f"Drive cannot export this file as {export_type}."
            if (
                export_type == "text/plain"
                and source_type == "application/vnd.google-apps.spreadsheet"
            ):
                message += (
                    ' For Sheets, use GetContentString(mimetype="text/csv").'
                )
            raise FileNotDownloadableError(f"{message} {error}") from error

    @LoadAuth
    def _GetContentStream(
        self, chunksize, acknowledge_abuse=False, *, export_type=None
    ):
        """Stream a media download or the selected Workspace export."""
        files = self.auth.service.files()
        if export_type is None:
            request = files.get_media(
                fileId=self._FileId(),
                acknowledgeAbuse=acknowledge_abuse,
                supportsAllDrives=True,
            )
        else:
            request = files.export_media(
                fileId=self._FileId(), mimeType=export_type
            )
        return _MediaStream(
            self.auth._download_session(),
            self._AddResourceKeyHeaders(request),
            chunksize,
            self.auth.http_timeout,
        )

    def _FetchMimeType(self):
        # A partial FetchMetadata() would disable lazy loading of other fields.
        request = self.auth.service.files().get(
            fileId=self._FileId(), fields="mimeType", supportsAllDrives=True
        )
        return self._Execute(request).get("mimeType")

    @LoadAuth
    def _GetContentRange(self, first, last=None, acknowledge_abuse=False):
        """Bytes first to last of the content, both included, in one request.

        As in an HTTP range, last=None reads to the end, and a negative first
        with last=None reads the last -first bytes. Google Workspace files
        cannot be read this way: Drive answers 403 fileNotDownloadable.
        """
        request = self.auth.service.files().get_media(
            fileId=self._FileId(),
            acknowledgeAbuse=acknowledge_abuse,
            supportsAllDrives=True,
        )
        if first < 0:
            request.headers["Range"] = f"bytes={first}"
        else:
            end = "" if last is None else last
            request.headers["Range"] = f"bytes={first}-{end}"
        try:
            return self._Execute(request)
        except ApiRequestError as error:
            # The range starts past the end, as for any range of an empty file.
            if error.error.get("code") == 416:
                return b""
            raise

    @LoadAuth
    def FetchMetadata(self, fields=None, fetch_all=False):
        """Download file's metadata from id using Files.get().

        :param fields: The fields to include, as one string, each entry separated
                       by commas, e.g. 'id,name,trashed'.
        :type fields: str

        :param fetch_all: Whether to fetch all fields.
        :type fetch_all: bool

        :raises: ApiRequestError, FileNotUploadedError
        """
        file_id = self._FileId()

        if fetch_all:
            fields = "*"

        request = self.auth.service.files().get(
            fileId=file_id,
            fields=fields or DEFAULT_FILE_FIELDS,
            supportsAllDrives=True,
        )
        metadata = self._Execute(request)
        # Edits made before this read are still waiting for an upload.
        pending = self.GetChanges()
        # The ID and resource key are not edits: Drive found the file under them.
        pending.pop("id", None)
        resource_key = pending.pop("resourceKey", None)
        self.uploaded = True
        # What Drive is known to hold: earlier answers, then this one.
        baseline = {**self.metadata, "id": file_id}
        if resource_key is not None:
            baseline["resourceKey"] = resource_key
        self.metadata = _saved_copy({**baseline, **metadata})
        self.update(metadata)
        self.update(pending)
        self["id"] = self.metadata["id"]

    def FetchContent(self, mimetype=None, remove_bom=False):
        """Download file content or a Workspace export into memory."""
        if not self.uploaded and not self._SourceMimeType():
            self.FetchMetadata()
        stream = self.GetContentIOBuffer(
            mimetype=mimetype, remove_bom=remove_bom
        )
        self.content = io.BytesIO(b"".join(stream))
        self._content_changed = False
        self.has_bom = not remove_bom
        self._export_mimetype = mimetype

    def Upload(self, param=None, *, media_mime_type=None):
        """Create or update a file, optionally importing uploaded media.

        For a Workspace import, set the destination MIME type in the file
        metadata and pass the source MIME type as media_mime_type.
        """
        # A metadata read marks local keys clean, so check the whole file.
        _reject_v2_file_metadata(self)
        self._Upload(param, media_mime_type)

    @LoadAuth
    def _Upload(self, param, media_mime_type, new_id=None, *, retry=None):
        # new_id is an ID from files.generateIds, for a create. Drive answers
        # 409 to a second create with it, so the request is safe to repeat.
        params = dict(param or {}, supportsAllDrives=True)
        params["fields"] = params.get("fields") or DEFAULT_FILE_FIELDS
        body = self.GetChanges()
        body.pop("resourceKey", None)
        if len(body.get("parents", [])) > 1:
            raise ValueError("A Drive v3 file can have only one parent")
        file_id = self._FileId() if self.uploaded else self.get("id")
        files = self.auth.service.files()
        if self._content_changed:
            source_type = (
                media_mime_type
                or self.get("mimeType")
                or "application/octet-stream"
            )
            media = MediaIoBaseUpload(
                self.content, source_type, resumable=True
            )
            if _fits_one_request(media.size(), source_type):
                data = _read_from_start(self.content, media.size())
                media = MediaIoBaseUpload(io.BytesIO(data), source_type)
            params["media_body"] = media
            # The destination type determines whether we can reuse the source bytes.
            if not self.get("mimeType"):
                params["fields"] = _ensure_field(params["fields"], "mimeType")
        if file_id:
            body.pop("id", None)
            if "parents" in body:
                self._MoveParents(body.pop("parents"), params)
            request = files.update(fileId=file_id, body=body, **params)
        else:
            params["fields"] = _ensure_field(params["fields"], "id")
            if new_id is not None:
                body["id"] = new_id
            request = files.create(body=body, **params)
        if retry is not None and request.resumable is not None:
            metadata = retry(self, request, file_id or new_id)
        else:
            metadata = self._Execute(request)
        if (
            "addParents" in params or "removeParents" in params
        ) and "parents" not in metadata:
            self.pop("parents", None)
        destination_type = (
            metadata.get("mimeType") or self.get("mimeType") or ""
        )
        if self._owns_content or (
            self._content_changed
            and destination_type.startswith("application/vnd.google-apps.")
        ):
            self.content = None
        self.uploaded = True
        self._content_changed = False
        self.UpdateMetadata(metadata)

    def _MoveParents(self, parents, params):
        """Translate a changed parent list into Drive v3 update parameters."""
        previous = self.metadata.get("parents")
        if previous is None or any(
            parent in _ROOT_ALIASES for parent in previous
        ):
            request = self.auth.service.files().get(
                fileId=self._FileId(), fields="parents", supportsAllDrives=True
            )
            previous = self._Execute(request).get("parents", [])
        if (
            parents
            and parents[0] in _ROOT_ALIASES
            and parents[0] not in previous
        ):
            root = self.auth.service.files().get(
                fileId=parents[0], fields="id"
            )
            parents = [self._Execute(root)["id"]]
        if parents and parents[0] not in previous:
            params["addParents"] = parents[0]
        removed = [parent for parent in previous if parent not in parents]
        if removed:
            params["removeParents"] = ",".join(removed)

    def Trash(self, param=None):
        """Move a file to the trash.

        :raises: ApiRequestError
        """
        self._SetTrashed(True, param)

    def UnTrash(self, param=None):
        """Move a file out of the trash.
        :param param: Additional parameter to file.
        :type param: dict.
        :raises: ApiRequestError
        """
        self._SetTrashed(False, param)

    @LoadAuth
    def Delete(self, param=None):
        """Hard-delete a file.

        :param param: additional parameter to file.
        :type param: dict.
        :raises: ApiRequestError
        """
        params = dict(
            param or {}, fileId=self._FileId(), supportsAllDrives=True
        )
        self._Execute(self.auth.service.files().delete(**params))

    def Copy(self, target_folder=None, new_name=None, param=None):
        """Creates a copy of this file. Folders cannot be copied.

        :param target_folder: Folder where the file will be copied.
        :type target_folder: GoogleDriveFile, optional
        :param new_name: Name of the new file.
        :type new_name: str, optional
        :param param: addition parameters to pass.
        :type param: dict, optional
        :raises: ApiRequestError
        :return: the copied file
        :rtype: GoogleDriveFile
        """
        return self._Copy(target_folder, new_name, param)

    @LoadAuth
    def _Copy(self, target_folder, new_name, param, new_id=None):
        # new_id is an ID from files.generateIds, as in _Upload.
        params = dict(param or {}, supportsAllDrives=True)
        params["fields"] = _ensure_field(
            params.get("fields") or DEFAULT_FILE_FIELDS, "id"
        )
        body = {}
        if target_folder is not None:
            body["parents"] = [target_folder["id"]]
        if new_name is not None:
            body["name"] = new_name
        if new_id is not None:
            body["id"] = new_id
        request = self.auth.service.files().copy(
            fileId=self._FileId(), body=body, **params
        )
        metadata = self._Execute(request)
        return GoogleDriveFile(self.auth, metadata, uploaded=True)

    def InsertPermission(self, new_permission, param=None):
        """Insert a new permission. Re-fetches all permissions after call.

        :param new_permission: The new permission to insert, please see the
                               official Google Drive API guide on permissions.create
                               for details.
        :type new_permission: object

        :param param: addition parameters to pass
        :type param: dict

        :return: The permission object.
        :rtype: object
        """
        _reject_v2_fields(new_permission, _V2_PERMISSION_FIELDS)
        return self._InsertPermission(new_permission, param)

    @LoadAuth
    def _InsertPermission(self, new_permission, param):
        params = dict(
            param or {},
            fileId=self._FileId(),
            body=new_permission,
            supportsAllDrives=True,
        )
        params["fields"] = params.get("fields") or "*"
        permission = self._Execute(
            self.auth.service.permissions().create(**params)
        )
        self._ListPermissions()
        return permission

    @LoadAuth
    def GetPermissions(self):
        """Return all permissions for the file, including shared drive files."""
        return self._ListPermissions()

    def _ListPermissions(self):
        return self._ListChildren(
            self.auth.service.permissions(),
            "permissions",
            supportsAllDrives=True,
        )

    @LoadAuth
    def DeletePermission(self, permission_id):
        """Deletes the permission specified by the permission_id.

        :param permission_id: The permission id.
        :type permission_id: str
        """
        request = self.auth.service.permissions().delete(
            fileId=self._FileId(),
            permissionId=permission_id,
            supportsAllDrives=True,
        )
        self._Execute(request)
        if "permissions" in self and "permissions" in self.metadata:
            permissions = [
                permission
                for permission in self["permissions"]
                if permission["id"] != permission_id
            ]
            self["permissions"] = self.metadata["permissions"] = permissions
        return True

    @LoadAuth
    def GetRevisions(self):
        """Return all revisions visible to the authenticated user."""
        return self._ListChildren(
            self.auth.service.revisions(), "revisions", pageSize=1000
        )

    def _ListChildren(self, resource, key, **params):
        params.update(fileId=self._FileId(), fields=f"nextPageToken,{key}(*)")
        items = []
        while True:
            request = resource.list(**params)
            page = self._Execute(request)
            items.extend(page.get(key, []))
            if not page.get("nextPageToken"):
                break
            params["pageToken"] = page["nextPageToken"]
        self[key] = self.metadata[key] = items
        return items

    def _SourceMimeType(self):
        return self.metadata.get("mimeType") or self.get("mimeType")

    def _FileId(self):
        file_id = self.metadata.get("id") or self.get("id")
        if not file_id:
            raise FileNotUploadedError(
                "This operation requires a Drive file ID."
            )
        if self.get("id", file_id) != file_id:
            raise ValueError(
                f"This object is Drive file {file_id!r}, and its 'id' was "
                f"changed to {self['id']!r}. Make another object for another "
                "file, for example with CreateFile({'id': ...})."
            )
        return file_id

    def _Execute(self, request, *, http=None):
        try:
            return self._AddResourceKeyHeaders(request).execute(
                http=self.http if http is None else http
            )
        except errors.HttpError as error:
            raise ApiRequestError(error) from error

    def _WrapRequest(self, request):
        """Replaces request.http with self.http.

        Ensures thread safety. Similar to other places where we call
        `.execute(http=self.http)` to pass a client from the thread local storage.
        """
        if self.http:
            request.http = self.http
        return self._AddResourceKeyHeaders(request)

    def _AddResourceKeyHeaders(self, request):
        """Add resourceKey headers to request if file is secured with resourceKey and
        its available (from a list for example).

        :param request: request to add headers to.
        :type request: googleapiclient.http.HttpRequest
        """
        file_id = self.metadata.get("id") or self.get("id")
        if file_id:
            resourceKey = self.get("resourceKey")
            if resourceKey:
                request.headers["X-Goog-Drive-Resource-Keys"] = (
                    f"{file_id}/{resourceKey}"
                )
        return request

    @LoadAuth
    def _SetTrashed(self, trashed, param):
        params = dict(param or {}, supportsAllDrives=True)
        params.setdefault("fields", "trashed")
        request = self.auth.service.files().update(
            fileId=self._FileId(), body={"trashed": trashed}, **params
        )
        self._Execute(request)
        self["trashed"] = self.metadata["trashed"] = trashed

    @staticmethod
    def _GetBOM(mimetype):
        """Based on download mime type (ignores Google Drive mime type)"""
        for bom in MIME_TYPE_TO_BOM.values():
            if mimetype in bom:
                return bom[mimetype]
        return b""
