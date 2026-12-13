Upgrade to PyDrive2 2.0
=======================

PyDrive2 2.0 requires Python 3.11 or newer, authenticates with google-auth,
and uses Google Drive API v3. Drive file and folder IDs remain valid.
The optional filesystem backend requires fsspec 2026.9.0 or newer.

PyDrive2 2.0 raises minimum dependency versions to ``oauthlib>=3.2.2``,
``requests>=2.32.4``, and ``cryptography>=42.0.4``. Update any pinned
requirements or constraints files carried over from 1.x before upgrading.

PyDrive2 no longer installs ``oauth2client`` or ``pyOpenSSL`` in the core
package, or ``appdirs``, ``funcy`` or ``tqdm`` in the ``[fsspec]`` extra.
If your project imports any of them, add them to your own dependencies. On
Windows, PyDrive2 now installs ``pywin32`` to secure saved credential files.

The built wheel no longer ships ``pydrive2.test`` (it remains in the source
distribution).

Installing PyDrive2 alongside ``fsspec`` now registers the ``gdrive``
``fsspec.specs`` entry point, which takes precedence over fsspec's built-in
mapping to ``gdrive-fsspec``. See :doc:`fsspec` if you need to select
``gdrive-fsspec`` explicitly.

Credentials
-----------

Keep your OAuth client ID and secret. Sign in once with PyDrive2 2.0 to
create new user credentials. If you configured a cache, choose a new
``save_credentials_file`` or ``save_credentials_key`` before signing in.
For unattended jobs, enable ``get_refresh_token`` and ``save_credentials``
during sign-in and provision the resulting token JSON. See :doc:`oauth`.

``CommandLineAuth()`` still prints a sign-in URL. The browser now sends
the authorization code to a local port on the machine running PyDrive2.
If you used to paste the code into a terminal on a remote machine,
forward the callback port or sign in locally and transfer the saved credentials.

After sign-in, ``gauth.credentials`` is a google-auth credentials object.
If you read the access token directly, change
``gauth.credentials.access_token`` to ``gauth.credentials.token``.

``gauth.flow`` is now a ``google_auth_oauthlib.flow.InstalledAppFlow`` with
PKCE enabled (``autogenerate_code_verifier=True``) instead of
``oauth2client``'s ``OAuth2WebServerFlow``. Custom web flows that call
``GetAuthUrl()`` and later ``Auth(code)`` must keep the same ``GoogleAuth``
instance (or preserve its flow and PKCE verifier) across the redirect;
creating a separate instance for the callback will fail. See :doc:`oauth`.

``gauth.Authorize()`` and ``gauth.Get_Http_Object()`` now produce a
``google_auth_httplib2.AuthorizedHttp`` wrapper (stored on ``gauth.http``)
rather than a mutated ``httplib2.Http`` instance. Access ``.http`` if you
need the underlying ``httplib2.Http`` object.

When an access token expires mid-request or Drive returns HTTP 401,
google-auth refreshes the token automatically. If that refresh fails,
PyDrive2 raises ``pydrive2.auth.RefreshError`` (an ``AuthError`` subclass)
instead of letting ``google.auth.exceptions.RefreshError`` propagate, both
on Drive API calls and on streaming filesystem downloads.

``SaveCredentials()`` and ``SaveCredentialsFile()`` now raise
``InvalidCredentialsError`` if ``gauth.credentials`` is not a signed-in user
credential (including service-account credentials and ``None``).
``LoadCredentials()`` and ``LoadCredentialsFile()`` raise
``InvalidCredentialsError`` when cached credentials are malformed or still
in the PyDrive2 1.x format (an empty or missing cache still sets
``gauth.credentials`` to ``None``). File-backed caches require a writable
cache directory so PyDrive2 can create ``<file>.lock`` and atomically
replace the token file on refresh.

A settings file that cannot be read or parsed now raises ``SettingsError``.
It used to be ignored, and the default settings were used. A path that you
pass must exist. Without a path, ``GoogleAuth()`` still looks for
``settings.yaml`` in the working directory and ignores it when it is missing.

The fsspec backend uses a separate default cache for 2.0. Its first
interactive connection prompts for a login. If you pass an explicit user
cache path, choose a new path. If you pass user credentials through
``client_json``, use the newly saved token JSON.

Service accounts use their configured JSON or PKCS12 signing key. Keep the
key available to the application. Deployments that relied solely on a
saved service-account token need to provision the signing key.

Each ``GoogleAuth`` instance now has its own copy of
``GoogleAuth.DEFAULT_SETTINGS``. A change to the class default no longer
reaches instances that already exist. Change the class default before you
create the instance, or set a value such as
``gauth.settings["client_config_file"]`` on the instance before signing in.

The token cache is chosen when the instance is created. To give each
account its own cache, pass ``save_credentials_file`` or
``save_credentials_key`` in ``GoogleAuth(settings=...)`` or in the settings
file. Changing these on an existing instance raises ``InvalidConfigError``
at the next sign-in, ``Refresh()``, load or save.

Drive requests and token refreshes now use a socket timeout of 60 seconds:
a connection that makes no progress for that long fails. They used to wait
without a limit. Pass ``GoogleAuth(http_timeout=None)`` to keep the old
behaviour. The browser sign-in is not covered.

.. _filesystem-directory-lookups:

Filesystem directories
----------------------

``fs.mkdir(path)`` and ``fs.makedirs(path)`` now create folders on Drive.
Both raise ``FileExistsError`` if the folder already exists. Use
``fs.makedirs(path, exist_ok=True)`` when repeating a setup step.

``fs.rmdir(path)`` is now implemented and removes an empty folder (honoring
``trash_only``). It raises ``OSError`` with ``errno.ENOTEMPTY`` for a
non-empty folder, ``NotADirectoryError`` for a file, ``FileExistsError`` for
an ambiguous name, and ``PermissionError`` for a Drive root or insufficient
scopes.

Non-recursive ``rm()`` and ``rm_file()`` now require folders to be empty.
An unbounded recursive removal checks the entire subtree before removing
a folder. Insufficient capabilities or scopes that cannot list all children
raise ``PermissionError``. Recursive removal raises ``FileExistsError`` if a
folder shares its name with any other item. Non-recursive removal also raises
this error if the selected item is such a folder. A finite ``maxdepth`` removes files and empty folders
through the limit and returns successfully even if deeper contents keep
the starting folder in place. See :doc:`fsspec` for an example.

Writing with ``pipe_file()``, ``put_file()`` or ``open(path, "wb")`` to
the path of a file that the filesystem wrote, copied or found by that path
now replaces that file's content. It used to add a second file with the
same name. Other writes still create a file without asking Drive first, so
call ``fs.exists(path)`` before writing to replace a file that another
client or an earlier process wrote. Invalidating a file or its parent folder
forgets that file. Writing to it again can then create a duplicate.
Writing to the path of a known folder
raises ``IsADirectoryError``, and to the path of a known Google Docs file
or shortcut ``PermissionError``. ``cp_file()`` onto a known regular file
and ``mv()`` onto an existing regular file now replace it. The old file
goes to the trash by default. Previously, ``mv()`` passed the existing
file's ID as a parent folder and raised ``ApiRequestError``. If the selected target is a native Google
Workspace file or a Drive shortcut, copy and move raise ``PermissionError``
before changing either item, including with ``trash_only=False``.
If the transfer succeeds but removal of the old regular file fails, the
call returns normally and logs a warning with both Drive IDs.
Concurrent moves to one filename can leave duplicates. A subsequent
write through the same filesystem selects the lowest surviving file ID.
See :ref:`fsspec-writing-files`.

The :doc:`fsspec filesystem <fsspec>` now caches folders returned by
``ls()``. For a known named folder, ``exists()``, ``isdir()``, and ``info()``
can reuse its ID without sending a Drive request.
If another client moves or removes a folder, list its parent again or
call ``fs.invalidate_cache("root/data")`` before checking the old path.

Other filesystem behavior changes in 2.0:

- ``GDriveFileSystem.cp_file(path1, path2, **kwargs)`` renames its required
  parameters from ``(lpath, rpath)`` in 1.x to ``(path1, path2)`` to match
  ``fsspec.AbstractFileSystem.cp_file``. Prefer the positional form
  ``fs.cp_file(src, dst)`` for compatibility across versions, or update
  keyword calls to ``path1`` and ``path2``.
- ``GDriveFileSystem.ls()`` keeps ``detail=False`` by default (returning
  path strings), unlike standard fsspec filesystems and ``gdrive-fsspec``
  which default to ``detail=True``. Calling ``ls()`` on a file path or a
  filesystem mounted at a file ID now returns a single-element list
  containing that file's entry (in 1.x it returned ``[]``).
- ``GDriveBufferedWriter.flush()`` now flushes only the local buffer; it no
  longer uploads to Drive or closes the writer. Closing the writer performs
  the upload and reports any upload error.
- For a bare file or folder ID in the trash, ``exists()`` now returns
  ``False`` and ``info()`` raises ``FileNotFoundError``.
- Invalid filesystem arguments that previously failed with
  ``AssertionError`` — such as paths outside the mounted Drive root,
  creating a file without a filename, or opening with an unsupported mode —
  now raise ``ValueError``.

Filesystem listings and path lookups read Drive metadata pages directly.
If your application intercepts requests through ``GoogleDrive.ListFile()``,
observe metadata requests on the httplib2 transport. Filesystem downloads from
``open()`` and ``get_file()`` use a per-thread requests session.
Requests is now a direct dependency and supplies the download proxy settings.
``REQUESTS_CA_BUNDLE`` and ``CURL_CA_BUNDLE`` can select a CA file for both
transports. A bundle directory applies only to requests. See :doc:`oauth`
for precedence. A changed or corrupted download can raise ``OSError`` with
``errno.EIO``. Filesystem downloads now replace the local destination only
after a successful transfer and any available integrity checks. A failed
overwrite keeps the previous copy. A successful overwrite replaces a
destination symlink itself and leaves other hard links to the old file
intact. See :doc:`fsspec` for permission handling.

Content download errors
-----------------------

``GetContentFile()`` and ``GetContentIOBuffer()`` can now raise
``FileNotDownloadableError`` for folders, shortcuts and refused Workspace
exports. Catch this ``RuntimeError`` subclass explicitly if your code
previously caught only ``ApiRequestError`` or ``OSError``.

Filesystem reads can raise ``FileNotDownloadableError`` for unavailable
shortcut targets, unsupported files and refused exports. Opening a folder for reading, by
name or by ID, raises ``IsADirectoryError``. Downloading a folder with
``get_file()`` now creates the corresponding local directory (in 1.x it
raised ``ApiRequestError``). To export
a Google Sheet as CSV, use ``GoogleDriveFile.GetContentString(mimetype="text/csv")``.

Google files in the filesystem
------------------------------

The :doc:`fsspec filesystem <fsspec>` exports Docs, Sheets, Slides and
Drawings as ``.docx``, ``.xlsx``, ``.pptx`` and ``.svg``, as Drive's web
app and rclone do. PyDrive2 1.x exported them as plain text, which Drive
offers only for Docs and Slides. ``get()`` adds the extension to local
names that it takes from Drive. A recursive ``get()`` follows shortcuts
to files and folders. It skips Forms and shortcuts back to an ancestor
with a warning. If Drive
refuses an export, a recursive download copies the remaining files before
raising. Use ``on_error="ignore"`` for a warning-only result for those
omissions. See :ref:`fsspec-google-files`.

To read a Doc's text through the core API, call
``GetContentString()`` (which defaults to ``text/plain`` for Google Docs) on
the file.

Drive API fields and requests
-----------------------------

Update metadata dictionaries, field masks, and search expressions to use
Drive v3 field names.

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Drive API v2
     - Drive API v3
   * - ``title``, ``fileSize``, ``alternateLink``
     - ``name``, ``size``, ``webViewLink``
   * - ``createdDate``, ``modifiedDate``, ``lastViewedByMeDate``
     - ``createdTime``, ``modifiedTime``, ``viewedByMeTime``
   * - ``labels.trashed``
     - Read ``trashed`` on the file itself.
   * - Parent objects
     - Pass one parent ID as a string, e.g. ``{"parents": [folder_id]}``.
       Assign the new list and call ``Upload()`` to move an existing file.
   * - ``maxResults``, ``items(...)``
     - Use ``pageSize`` and ``files(id,name)``. See :doc:`filelist` for
       pagination and partial responses.
   * - Permission ``value``
     - Use ``emailAddress`` for a user or group. For link sharing, set
       ``allowFileDiscovery=False``. The notification request parameter
       is now ``sendNotificationEmail`` (singular).
   * - ``Copy(new_title=...)``
     - ``Copy(new_name=...)``
   * - Upload option ``convert``
     - Set the destination Workspace MIME type in the file metadata and
       pass the source MIME type as ``media_mime_type`` to ``Upload()``.

Drive v3 ignores fields it does not know. A file uploaded with ``title``
would be named "Untitled", and one uploaded with parent objects would land
in the root of My Drive. ``Upload()`` and ``InsertPermission()`` raise an
error instead when the metadata is still in the Drive v2 form: a renamed
field such as ``title``, ``modifiedDate``, ``labels`` or ``withLink``,
parent objects, or a list of ``properties``.

File reads and listings request a subset of metadata by default. For
additional file fields, use ``FetchMetadata(fields="owners,capabilities")``
or ``FetchMetadata(fetch_all=True)``. On listings, include ``id`` in a
custom selector when you will operate on the returned files.

``GetAbout()`` returns Drive v3 About fields. For example, change
``about["quotaBytesTotal"]`` to ``about["storageQuota"]["limit"]`` for
accounts with a storage limit.

``GetAbout()`` now raises ``ApiRequestError`` when Drive rejects the
request, like every other call. It used to let
``googleapiclient.errors.HttpError`` through; that error is now the
``__cause__`` of the new one.

``GetPermissions()`` and ``GetRevisions()`` now follow all pages, always
return a ``list`` (even when empty, instead of ``None``), and wrap
``googleapiclient.errors.HttpError`` in ``ApiRequestError``.

See :doc:`filemanagement` for a Workspace import example and Google's
`Drive v2 to v3 reference`_ for the full API mapping.

File objects
------------

A :class:`~pydrive2.files.GoogleDriveFile` no longer accepts attributes of
your own: ``file.note = "x"`` raises ``AttributeError``. This keeps each
listed file about 30% smaller. Keep such values in a dictionary keyed by the
file ID. Metadata fields such as ``file["name"]`` work as before.

``GoogleDriveFile`` no longer inherits from ``ApiAttributeMixin``. Code that
accessed its internal ``attr`` or ``dirty`` dictionaries should use file
attributes and metadata directly.

``SetContentFile()`` now falls back to ``application/octet-stream`` when the
filename's MIME type cannot be guessed (in 1.x ``file["mimeType"]`` was set
to ``None``). After a successful ``Upload()``, PyDrive2 closes the file
handle opened by ``SetContentFile()`` and sets ``file.content = None`` (and
also clears ``file.content`` after importing into a Google Workspace MIME
type).

``pydrive2.files.IoBuffer`` is removed from the public API (it is now an
internal helper, ``_IoBuffer``). Read file content with the supported
public methods on :class:`~pydrive2.files.GoogleDriveFile`:
:meth:`~pydrive2.files.GoogleDriveFile.GetContentIOBuffer` (which returns a
:class:`~pydrive2.files.MediaIoReadable` for chunked reads and optional
incremental text decoding via ``encoding``),
:meth:`~pydrive2.files.GoogleDriveFile.GetContentString`, or
:meth:`~pydrive2.files.GoogleDriveFile.GetContentFile`.

PyDrive2 2.0 cannot load ``GoogleDriveFile`` objects pickled by 1.x.
If you cached a listing this way, rebuild it in 2.0. To reopen individual
files already on Drive, save their IDs under 1.x and use
``drive.CreateFile({"id": file_id})`` in 2.0. Before upgrading, upload or
save any pending metadata edits and local-only content separately.

Removed names
-------------

The ``pydrive2.files.LoadMetadata`` decorator is removed. A subclass that
used it can fetch the metadata at the start of the method:

.. code-block:: python

    if not self.uploaded:
        self.FetchMetadata()

The following public names are also removed:

- ``pydrive2.auth.CheckAuth`` and ``pydrive2.auth.CheckServiceAuth``
- ``GoogleAuth.SERVICE_CONFIGS_LIST``
- ``pydrive2.files.BLOCK_SIZE``
- ``pydrive2.files.IoBuffer`` (now internal ``_IoBuffer``; use
  :meth:`~pydrive2.files.GoogleDriveFile.GetContentIOBuffer`,
  :meth:`~pydrive2.files.GoogleDriveFile.GetContentString`, or
  :meth:`~pydrive2.files.GoogleDriveFile.GetContentFile`)

The ``revoke_uri`` client setting is no longer read. A settings file that
still has it keeps working.

The filesystem's ``find()`` takes ``maxdepth`` as its second argument, as
other fsspec filesystems do. Pass ``detail`` by keyword:
``fs.find(path, detail=True)``. ``fs.find(path, True)`` raises ``TypeError``.

.. _Drive v2 to v3 reference: https://developers.google.com/workspace/drive/api/guides/v2-to-v3-reference
