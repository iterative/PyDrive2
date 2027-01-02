Upgrade to PyDrive2 2.0
=======================

PyDrive2 2.0 requires Python 3.11 or newer, authenticates with google-auth,
and uses Google Drive API v3. Drive file and folder IDs remain valid.
The optional filesystem backend requires fsspec 2026.9.0 or newer.

Review any dependency pins carried over from 1.x. If you use
``pyOpenSSL``, ``appdirs``, ``funcy`` or ``tqdm``, add them to your own
dependencies. PyDrive2 no longer installs them. The wheel also omits
``pydrive2.test``.

If you use ``gdrive-fsspec``, installing PyDrive2 changes which backend
handles ``gdrive://`` URLs. See :doc:`fsspec` to select a backend explicitly.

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

PyDrive2 no longer installs ``oauth2client`` or accepts its credentials.
If you assign ``gauth.credentials`` yourself, use the corresponding
google-auth call.

- For a service account, replace
  ``ServiceAccountCredentials.from_json_keyfile_name(path, scopes)`` with
  ``google.oauth2.service_account.Credentials.from_service_account_file(path, scopes=scopes)``.
- For application default credentials, replace
  ``GoogleCredentials.get_application_default()`` with
  ``google.auth.default(scopes=scopes)[0]``.

To request offline access, set ``get_refresh_token`` to ``True``
instead of modifying ``gauth.flow.params``.

For a custom web login, keep the same ``GoogleAuth`` instance from
``GetAuthUrl()`` through ``Auth(code)``. Its ``InstalledAppFlow`` holds the
PKCE verifier needed for the callback. See :doc:`oauth`.

After ``Authorize()``, ``gauth.http`` and the result of
``gauth.Get_Http_Object()`` are ``google_auth_httplib2.AuthorizedHttp``
wrappers. Access the underlying ``httplib2.Http`` through ``.http``.

Catch ``pydrive2.auth.RefreshError`` if Google rejects a token refresh
during an API request or streaming download.

Only signed-in user credentials can be saved. Saving service-account
credentials or ``None``, or loading malformed or 1.x credentials, raises
``InvalidCredentialsError``. A missing or empty cache leaves
``gauth.credentials`` set to ``None``. Give PyDrive2 write access to the
cache directory so it can lock and replace the token file.

A settings file that cannot be read or parsed now raises ``SettingsError``.
It used to be ignored, and the default settings were used. A path that you
pass must exist. Without a path, ``GoogleAuth()`` still looks for
``settings.yaml`` in the working directory and ignores it when it is missing.

The fsspec backend uses a separate default cache for 2.0. Its first
interactive connection prompts for a login. When signing in through
``GDriveFileSystem``, pass both ``client_id`` and ``client_secret`` even with
a saved user token. If you specify a cache path, choose a new
``client_json_file_path``. For ``client_json``, use the new token JSON.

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

Drive requests and token refreshes now time out after 60 seconds without
progress. Pass ``GoogleAuth(http_timeout=None)`` to keep waiting without
a limit. This setting does not cover browser sign-in.

Filesystem paths and listings
-----------------------------

- ``ls(path)`` still returns paths by default. Listing a file now returns
  one entry for that file, including when mounted at its ID. In 1.x the
  result was empty.
- Use ``fs.find(path, detail=True)`` to request metadata. The second
  positional argument now sets ``maxdepth``, so ``fs.find(path, True)``
  raises ``TypeError``. ``find()`` now returns sorted, unique paths. To see
  every item sharing a name, list its parent with ``ls()``.
- A glob ending in a slash, such as ``root/dir/*/``, now selects only
  folders in ``get()``, ``copy()`` and ``rm()``. It used to select files too.
- For a trashed file or folder ID, ``exists()`` returns ``False`` and
  ``info()`` raises ``FileNotFoundError``. Drive may still allow a file to
  be read by ID.
- Paths outside the mount, missing filenames on creation and
  unsupported open modes now raise ``ValueError``.

The filesystem caches folders returned by ``ls()``. If another client
moves or removes a folder, use ``fs.exists("root/data", refresh=True)``
to check its old path against Drive. This also rechecks parent folders.

Creating and removing folders
-----------------------------

``fs.mkdir(path)`` and ``fs.makedirs(path)`` now create folders on Drive.
Both raise ``FileExistsError`` if the folder already exists. Use
``fs.makedirs(path, exist_ok=True)`` when repeating a setup step.

Use ``rmdir()`` to remove an empty folder. It raises ``OSError`` with
``errno.ENOTEMPTY`` if the folder contains items. ``rm(path)`` and
``rm_file(path)`` now do the same. In 1.x they removed a folder with
everything in it. Use ``rm(path, recursive=True)`` for that.

Unbounded recursive removal checks the entire subtree before removing
a folder. Insufficient permissions to list or remove its contents raise
``PermissionError``. An ambiguous folder name raises ``FileExistsError``.
With a finite ``maxdepth``, PyDrive2 removes eligible files and empty folders
through the limit and succeeds even if deeper contents remain.
See :doc:`fsspec` for an example.

Writing, copying and moving files
---------------------------------

``pipe_file()``, ``put_file()`` and ``open(path, "wb")`` now update a file
the filesystem has written, copied, moved or looked up by path. An unknown path
still creates a file and can produce a duplicate. To replace a file from
another process, call ``fs.exists(path, refresh=True)`` before writing.

``flush()`` no longer uploads the file. Leaving a ``with fs.open(path, "wb")``
block or calling ``close()`` uploads the file and reports any upload error.
An exception inside the block can still cause a partial upload. Drive
writes do not support transactions or ``autocommit=False``.

Call ``fs.cp_file(src, dst)`` to work with both versions. For keyword
calls, change ``lpath`` and ``rpath`` to ``path1`` and ``path2``.
The third argument to ``mv()`` is now ``recursive``. If you passed
``fs.mv(src, dst, None)``, use ``fs.mv(src, dst)``.

``cp_file()`` can replace a known regular file and ``mv()`` can replace
an existing regular file. The old file goes to the trash by default.
If removal fails after a successful transfer, PyDrive2 logs a warning
with both IDs and can leave two files. Trying to replace a selected
Google Workspace file or shortcut raises ``PermissionError``.
See :ref:`fsspec-writing-files` for cache and concurrency behavior.

Downloads and request handling
------------------------------

If you intercept ``GoogleDrive.ListFile()`` calls, observe the httplib2
transport instead. Filesystem listings and path lookups now request Drive
metadata directly. Reads through ``fs.open()`` and ``fs.get_file()`` use
Requests and its proxy settings. See :doc:`oauth` for CA bundle selection.

Filesystem downloads (``fs.get()`` and ``fs.get_file()``) replace each local
file only after its transfer and any available integrity checks succeed.
A failed overwrite leaves the previous copy intact. An integrity mismatch
raises ``OSError`` with ``errno.EIO``.
A successful overwrite replaces a symlink itself and leaves other hard
links to the old file intact. See :doc:`fsspec` for permissions.

``GoogleDriveFile.GetContentFile()`` writes directly to the destination.
If a later read fails, the file contains only the chunks already written.

Content download errors
-----------------------

``GetContentFile()`` and ``GetContentIOBuffer()`` can now raise
``FileNotDownloadableError`` for folders, shortcuts and refused Workspace
exports. Catch this ``RuntimeError`` subclass explicitly if your code
previously caught only ``ApiRequestError`` or ``OSError``.

Filesystem reads can raise ``FileNotDownloadableError`` for unavailable
shortcut targets, unsupported files and refused exports. Opening a folder
for reading raises ``IsADirectoryError``. Calling ``get_file()`` on a folder
now creates the corresponding local directory.

Google files in the filesystem
------------------------------

The :doc:`fsspec filesystem <fsspec>` exports Docs, Sheets, Slides and
Drawings as ``.docx``, ``.xlsx``, ``.pptx`` and ``.svg``, as Drive's web
app and rclone do. PyDrive2 1.x requested a plain-text export, which Drive
offers only for Docs and Slides. ``get()`` adds the extension to local
names that it takes from Drive. A recursive ``get()`` follows shortcuts
to files and folders. It skips Forms and shortcuts back to an ancestor
with a warning. If Drive refuses an export, a recursive download copies
the remaining files before raising. Use ``on_error="ignore"`` for a
warning instead. See :ref:`fsspec-google-files`.

For plain text from a Doc, use ``doc.GetContentString()``. For CSV from
a Sheet, use ``sheet.GetContentString(mimetype="text/csv")``.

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

``GetAbout()``, ``GetPermissions()`` and ``GetRevisions()`` now wrap
``googleapiclient.errors.HttpError`` in ``ApiRequestError``. The latter
two follow all pages and return an empty list when there are no results.

``gauth.service`` is now a Drive v3 client. If you call it directly, change
the methods too, for example ``files().insert()`` to ``files().create()``.

See :doc:`filemanagement` for a Workspace import example and Google's
`Drive v2 to v3 reference`_ for the full API mapping.

File objects
------------

A :class:`~pydrive2.files.GoogleDriveFile` no longer accepts attributes of
your own. Assigning ``file.note = "x"`` raises ``AttributeError``. Keep such
values in a dictionary keyed by the file ID. Continue to access Drive
metadata with dictionary keys, for example ``file["name"]``.

``GoogleDriveFile`` no longer inherits from ``ApiAttributeMixin``. Code that
accessed its internal ``attr`` or ``dirty`` dictionaries should use file
attributes and metadata directly.

For new files, ``SetContentFile()`` uses ``application/octet-stream`` when
it cannot infer the MIME type. A successful ``Upload()`` closes the local
file opened by ``SetContentFile()`` and clears ``file.content``. Importing
into a Google Workspace format also clears ``file.content``.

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

- Replace ``pydrive2.files.IoBuffer`` with
  :meth:`~pydrive2.files.GoogleDriveFile.GetContentIOBuffer` for chunked
  reads.
- Remove imports of ``pydrive2.auth.CheckAuth``,
  ``pydrive2.auth.CheckServiceAuth``, ``pydrive2.files.BLOCK_SIZE`` and
  ``pydrive2.fs.spec.COMMON_SETTINGS``. PyDrive2 also removed
  ``GoogleAuth.SERVICE_CONFIGS_LIST``.

The ``revoke_uri`` client setting is ignored. Existing settings files that
include it still work.

.. _Drive v2 to v3 reference: https://developers.google.com/workspace/drive/api/guides/v2-to-v3-reference
