fsspec filesystem
=================

:class:`~pydrive2.fs.GDriveFileSystem` provides an `fsspec`_-compatible
interface to Google Drive.

Installation
------------

.. code-block:: sh

    python -m pip install 'PyDrive2[fsspec]'

The ``[fsspec]`` extra installs fsspec. If fsspec is already installed,
installing plain PyDrive2 also registers ``gdrive://``. This registration
takes precedence over fsspec's built-in mapping to ``gdrive-fsspec``. If
both packages are installed, ``fsspec.open("gdrive://...")`` uses PyDrive2's
paths and credentials. To select the other backend, instantiate
``gdrive_fsspec.GoogleDriveFileSystem`` directly.

Paths
-----

The first path component is a case-sensitive Drive ID, ``root``, or
``appDataFolder``. Open an existing file by ID, or name a file relative to a
folder that the account can access:

.. code-block:: python

    import fsspec

    options = {
        "use_service_account": True,
        "client_json_file_path": "/path/to/service-account.json",
    }
    with fsspec.open("gdrive://FILE_ID", "rb", **options) as stream:
        data = stream.read()

    with fsspec.open("gdrive://FOLDER_ID/report.csv", "rt", **options) as stream:
        header = stream.readline()

    fs = fsspec.filesystem("gdrive", path="FOLDER_ID", **options)
    names = fs.ls("FOLDER_ID")

Removing folders
----------------

Use ``fs.rmdir("FOLDER_ID/empty")`` to remove an empty folder. A nonempty
folder raises ``OSError`` with ``errno.ENOTEMPTY``. If the name is
ambiguous, open a filesystem at the intended folder ID and remove it by
ID. In trash mode, already trashed children are ignored. Permanent removal
also checks for trashed children. For ordinary folders, the credentials
must grant access to list metadata across Drive. A per-file grant
(``drive.file``) can hide children. For a folder in the app data space,
the grant must cover app data. If the granted scopes are unknown,
``rmdir`` raises ``PermissionError``. Signing in again with PyDrive2 saves
the granted scopes alongside the token. Drive checks emptiness and performs the
removal in separate requests, so coordinate concurrent writers when using
this operation.

``fs.rm(path)`` and ``fs.rm_file(path)`` remove a folder the same way: only
when it is empty. ``fs.rm(path, recursive=True)`` removes a folder and
everything in it with one request, moving it to the trash or deleting it
for good as ``trash_only`` says. It first lists the folder's contents and
raises ``PermissionError``, removing nothing, if this account cannot remove
some of them, such as files that other people own. With
``trash_only=False`` the listing includes files already in the trash,
which the removal deletes too. Like ``rmdir``, it needs credentials that
can list everything in the folder, and it raises ``FileExistsError`` for a
path where a folder shares its name with any other item. Drive checks and removes in separate
requests, so coordinate concurrent writers here too. A Drive root cannot
be removed.

With ``recursive=True`` and a finite ``maxdepth``, the starting folder is
at depth zero. PyDrive2 removes files through the requested depth, then
removes each folder that becomes empty, including the starting folder.
For example, given ``dir/a.txt``, ``dir/empty/``, and ``dir/sub/b.txt``,
``fs.rm("root/dir", recursive=True, maxdepth=1)`` removes ``a.txt`` and
``empty/`` and returns successfully. It leaves ``sub/b.txt`` and both its
parent folders in place. Permission, listing, and deletion errors still
raise, and earlier removals may already have taken effect.

One root per filesystem
-----------------------

A filesystem instance is scoped to one root. Use URLs under the same folder
ID or root alias in a single ``fsspec.open_files`` call. Sibling URLs reuse
the filesystem and its directory ID cache. Reads by file ID skip name
lookups. Reads are sequential. To create a file, use a folder ID or root
alias followed by a filename. All reads require credentials, including
files shared by link.

.. _fsspec-writing-files:

Writing files
-------------

A write replaces the content of a file at that path that the filesystem
knows, and keeps the file, with its ID, type and sharing. The filesystem
knows the latest 10,000 files it wrote or copied, or found by their path,
for example with ``exists()``, ``info()`` or a read. Listings do not count.
Any other write creates a new file without asking Drive first, even if a
file with that name exists. To replace a file that another client or an
earlier process wrote, call ``fs.exists(path)`` before writing.
If the same filesystem removes a file while a lookup is in progress,
the lookup still returns its answer and skips updating the overwrite cache.

Writing to the path of a known folder raises ``IsADirectoryError``, and to
the path of a known Google Docs file or shortcut ``PermissionError``. If
the known file was removed, trashed, moved or renamed, the write checks
the remaining known targets at the path before creating a file. A moved,
renamed or trashed file may already have received the new content when
Drive reports its updated metadata. Threads that write one path through
the same filesystem instance take turns. Other instances and other clients do not wait, so two of them can
still create two files with the same name.

Listings
--------

The filesystem extra requires fsspec 2026.9.0 or newer. Use
``find(path, detail=True)`` to request metadata. The second positional
argument specifies traversal depth. Directory names returned by ``ls()``
and ``info()`` end in a slash. ``find(withdirs=True)`` returns directory
paths without a trailing slash, like fsspec's other traversal methods.
When several Drive items share a path, detailed ``find()`` reports the
matching file with the lowest Drive ID. With ``withdirs=True``, folders
also participate in that choice, as they do in ``info()``. The search
visits every matching folder. If a file and a folder both match the
starting path, the default ``withdirs=False`` lists only files inside
the folder.

.. _fsspec-google-files:

Google files and shortcuts
--------------------------

Docs, Sheets, Slides and Drawings have no stored file on Drive. Reads
export them the way Drive's web app and rclone do: Docs as ``.docx``,
Sheets as ``.xlsx``, Slides as ``.pptx`` and Drawings as ``.svg``.
``cat_file()``, ``open()`` and ``get()`` all return the exported bytes.
Drive limits the exported content to 10 MB. If Drive refuses an export
because it is too large, the requested format is unavailable, or downloading
that item is restricted, a direct read raises
:class:`~pydrive2.files.FileNotDownloadableError`.

Listings show Drive's names, so ``cat_file()`` reads every path that
``ls()`` or ``find()`` returns. When ``get()`` names a local file after
the Drive item, it adds the extension. This also applies when an explicitly
supplied destination has the same basename as the Drive item. A different
local basename is used as given.

.. code-block:: python

    fs.get("root/reports", "local/", recursive=True)
    # local/reports/budget.xlsx, local/reports/summary.docx, ...

    fs.get("root/reports/summary", "local/notes")  # writes local/notes

A recursive download logs each refused export, finishes copying the other
files, then raises ``FileNotDownloadableError`` with the omitted paths and
Drive's reasons. A failed export preserves any existing local copy. To keep
the warnings and return normally when such exports are omitted, use
``fs.get("root/reports", "local/", recursive=True, on_error="ignore")``.
This applies to files discovered in the folder. Explicitly requested files,
quota or sign-in failures, and local write errors still raise.

If two items get the same local name, such as a Doc named ``summary`` and
a file named ``summary.docx``, ``get()`` keeps the first and skips the
other with a warning.

Forms, Sites, Maps and other Google types have no export. A recursive
``get()`` skips them and logs a warning. Reading one by its path raises
:class:`~pydrive2.files.FileNotDownloadableError`.

A shortcut to a file reads as its target, under the shortcut's name.
A recursive ``get()`` follows a folder shortcut and saves its contents
under the shortcut's name. When a real folder and a file or shortcut
share a Drive name, a recursive download walks the real folder. If both ``archive/`` and a shortcut to it
appear in the source, each local directory gets a copy. A shortcut back
to an ancestor on the current path is skipped with a warning. The same
depth limit applies across shortcuts. A shortcut to a missing or
inaccessible target is also skipped when discovered in a folder.
Reading a folder shortcut as bytes raises ``FileNotDownloadableError``.

To read a Doc in another format, use the core API, for example
``drive.CreateFile({"id": doc_id}).GetContentString(mimetype="text/plain")``.

Directory cache
---------------

Named directory lookups reuse cached Drive IDs. Listing a parent refreshes
the folders seen under that parent. If a listing discovers a folder under
a new name, its cached children follow the folder's Drive ID. If another
client moves, trashes, or deletes a folder, call
``fs.invalidate_cache("root/empty")`` before looking up its old path again.
The next lookup checks Drive for all folders with that name, including any
same-name folder that still exists.

For a known named folder, ``info()`` and ``isdir()`` can answer from the
cached ID without contacting Drive.

Between calls the filesystem keeps folder IDs and the files that writes
can replace (see `Writing files`_). ``invalidate_cache(path)`` forgets the
named file and cached files below that path. Other known files can still
be overwritten in one write. ``invalidate_cache()`` forgets them all.
Both ``ls()`` and ``find()`` build their results in memory, so larger
listings use more memory during the call.

Trashed items
-------------

Drive queries for directory entries exclude trashed items. For a bare file
ID, ``exists()`` returns false and ``info()`` raises ``FileNotFoundError``
when the item is in the trash. Drive can still serve a trashed file
opened by ID if the account has access. When the type is unknown,
``open()`` requests the content directly. If Drive returns
``fileNotDownloadable``, PyDrive2 looks up the type to select the export
format or follow a file shortcut. Opening a known Doc by ID goes straight
to its export.

Failed requests
---------------

The filesystem repeats a request that Drive answers with a server error or
a rate limit. Every request is also repeated, up to three times, after a
timeout or a lost connection. A download, or a read from a file opened with
``open()``, resumes at the chunk that failed.

Drive can return HTTP 409 with reason ``conflict`` when a file is
permanently deleted just after a write. The filesystem retries the delete
immediately on the same Drive ID, up to twice. If all three attempts
return that conflict, the caller receives the third error. Moving a file
to the trash returns the first conflict.

A write may have reached Drive before the connection failed, so the
filesystem makes it safe to send again:

- A new folder, an upload or a copy is sent with a file ID that Drive
  generated beforehand. Drive refuses a second file with that ID, and the
  filesystem then uses the one the first attempt made.
- A move, a rename or a move to the trash has the same result when Drive
  receives it twice.
- A removal that finds the file already gone on a repeat is done.

Drive creates a Google Docs file only with an ID of its own. A copy of one
is not repeated after a connection failure or a server error, because Drive
may have made the copy.

The HTTP library can itself send a request again when a connection closes
before any answer arrives. A permanent removal that worked can then end in
``FileNotFoundError``.

Authentication
--------------

Local webserver
~~~~~~~~~~~~~~~

.. code-block:: python

    from pydrive2.fs import GDriveFileSystem

    fs = GDriveFileSystem(
        "root",
        client_id="my_client_id",
        client_secret="my_client_secret",
    )

The filesystem caches OAuth user credentials per client ID. Give each user
a separate ``profile`` when several users share a client ID and machine.

.. code-block:: python

    from pydrive2.fs import GDriveFileSystem

    fs = GDriveFileSystem(
        "root",
        client_id="my_client_id",
        client_secret="my_client_secret",
        profile="myprofile",
    )

To choose where PyDrive2 saves and refreshes your user token, set
``client_json_file_path``. For existing deployments, see :doc:`upgrading`.

.. code-block:: python

    from pydrive2.fs import GDriveFileSystem

    fs = GDriveFileSystem(
        "root",
        client_id="my_client_id",
        client_secret="my_client_secret",
        client_json_file_path="/path/to/user-token.json",
    )

To load saved user credentials from a JSON string, pass ``client_json``.

.. code-block:: python

    from pydrive2.fs import GDriveFileSystem

    fs = GDriveFileSystem(
        "root",
        client_id="my_client_id",
        client_secret="my_client_secret",
        client_json=json_string,
    )

Service account
~~~~~~~~~~~~~~~

Give the service account access to the folder and mount its ID.

.. code-block:: python

    from pydrive2.fs import GDriveFileSystem

    fs = GDriveFileSystem(
        "FOLDER_ID",
        use_service_account=True,
        client_json_file_path="/path/to/keyfile.json",
    )

You can also pass the service-account key as a JSON string.

.. code-block:: python

    from pydrive2.fs import GDriveFileSystem

    fs = GDriveFileSystem(
        "FOLDER_ID",
        use_service_account=True,
        client_json=json_string,
    )

If your service account uses `domain-wide delegation`_, set
``client_user_email`` to the email address of the user it should act as.

Additional parameters
---------------------

:trash_only (bool):
    Move files to the trash on removal (default: true). Set to false for
    permanent deletion.
:acknowledge_abuse (bool):
    Acknowledge the risk when downloading a file flagged as abusive.
    See :ref:`abusive-files`.
:http_timeout (float):
    Seconds a Drive request may make no progress before it fails
    (default: 60). ``None`` waits without a limit. Used when the
    filesystem signs in itself.

Using filesystem
----------------

.. code-block:: python

    fs.makedirs("FOLDER_ID/reports/2026", exist_ok=True)
    for parent, directories, files in fs.walk("FOLDER_ID/reports"):
        for name in files:
            print(f"{parent}/{name}")

``mkdir(path, create_parents=False)`` requires an existing parent.
``makedirs(path, exist_ok=True)`` creates missing parents and accepts an
existing directory. The filesystem caches directory IDs to speed up
repeated lookups. After an external move or deletion, use
``fs.invalidate_cache(path)`` for the affected path or
``fs.invalidate_cache()`` to clear the whole cache.

When listing a single Drive folder, ``ls()`` returns entries in page order.
A file renamed during pagination can appear under both names.

For sequential reads, pass a positive ``block_size`` to ``fs.open()`` to set
the Drive download request size in bytes. A writer buffers data locally,
using a temporary file for larger uploads. Calling ``flush()`` flushes the
local buffer. Closing the writer uploads the file to Drive and reports any
upload error.

Filesystem instance offers a large number of methods for getting information
about and manipulating files, refer to fsspec docs on
`how to use a filesystem`_.

.. _`fsspec`: https://filesystem-spec.readthedocs.io/en/latest/
.. _domain-wide delegation:
   https://developers.google.com/identity/protocols/oauth2/service-account#delegatingauthority
.. _`how to use a filesystem`:
   https://filesystem-spec.readthedocs.io/en/latest/usage.html#use-a-file-system
