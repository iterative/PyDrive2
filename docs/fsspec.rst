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
the path of a known Google Docs file or shortcut ``PermissionError``.
Overwriting a cached file updates its Drive file ID directly without a
pre-check, so cached overwrites assume a single writer (or coordinated
external writers) for that path. If another client permanently removed the
known file, Drive returns 404; if it trashed, moved or renamed the file,
Drive applies the upload to that original file ID before returning its
updated metadata. In either case, PyDrive2 drops the stale entry, checks
any remaining known targets at the path, and creates a new file (leaving a
moved, renamed or trashed file with the new content). Call
``fs.invalidate_cache(path)`` before writing if another client may have
moved, renamed or trashed the file. Threads that write one path
through the same filesystem instance take turns. Other instances and other
clients do not wait, so two of them can still create two files with the same
name.

``cp_file()`` and ``mv()`` can replace an existing regular file. The old
file goes to the trash after the copy or move succeeds. With
``trash_only=False``, it is permanently deleted. If the selected target
is a native Google Workspace file (such as a Doc or Sheet) or a Drive
shortcut, both operations raise ``PermissionError`` before changing either
item. This applies in both deletion modes.

- ``cp_file()`` replaces a file that the filesystem knows at the path, by
  the same rule as writes, and looks the path up once more before removing
  it. For an unknown path it copies without a destination lookup, which
  can leave two files with the same name. The copy has its own ID, so the
  old file's sharing and links do not carry over.
- ``mv()`` looks the path up even if the target is unknown. It
  moves the source first, so a failed move leaves the target as it was. The
  moved file keeps its ID. When moving a file into a folder, the final
  target is the source filename inside that folder. The same replacement
  and protection rules apply there.

If several files share the target path, the replacement rules apply to
the one that reads return. The others stay. Copying or moving a file onto
itself changes nothing.

Concurrent moves, or a move and a copy, to the same filename can leave
both files at that path. When they overlap on one filesystem instance, it looks up the
destination before the next write, unless a fresh path lookup has already
identified the surviving files. The write selects the lowest Drive ID,
as a read does.

If Drive completes the copy or move but PyDrive2 cannot confirm removal
of the old file, the call returns normally. Enable warnings on the ``pydrive2.fs``
logger to see the destination path and both Drive IDs.
The old file may still share the destination name. Use its ID to check
or remove it. After a move, the source is already at the destination.

Listings
--------

The filesystem extra requires fsspec 2026.9.0 or newer. ``ls()`` defaults to
``detail=False`` (returning path strings), unlike fsspec's general default
and ``gdrive-fsspec`` (which default to ``detail=True``); pass
``detail=True`` to receive entry dictionaries. Calling ``ls()`` on a file
returns a single-element list for that file. Use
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
:class:`~pydrive2.files.FileNotDownloadableError` (a ``RuntimeError``
subclass, not an ``OSError``).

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

Calling ``get_file(rpath, lpath)`` directly still exports Google Docs,
Sheets, Slides and Drawings and follows file shortcuts, but it writes to
``lpath`` as given without appending an export extension and does not follow
folder shortcuts (calling ``get_file()`` on a folder shortcut raises
``FileNotDownloadableError``, while a real folder creates the local
directory ``lpath``).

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

A recursive ``get()`` or ``copy()`` of one path, or a non-recursive one
given one glob, downloads or copies each file by the Drive ID its listing
returned, without looking the file up again. The temporary ID index grows
with the number of listed paths and folders and is released when the call
returns. If another client trashes a listed file or puts a new file at its
path during a download, ``get()`` still reads the listed file, because
Drive serves a trashed file by its ID. A listed file deleted for good makes
``get()`` raise ``FileNotFoundError``. A recursive ``copy()`` skips it,
because fsspec ignores missing files there unless ``on_error="raise"`` is
passed. If the listing cannot place an item, for example one with more than
one parent folder, which older Drive files can have, the call looks each
file up by its path instead.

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
``open()``, resumes at the first byte it has not returned yet. If the file
now has another size, or Drive starts a Google Workspace export over, the
read raises ``OSError`` with ``errno.EIO``. After retries are exhausted,
transport failures can raise ``OSError`` (including socket and Requests
download timeouts), ``google.auth.exceptions.TransportError``,
``httplib2.ServerNotFoundError``, or ``http.client.IncompleteRead``.

Drive sends no version with a download, so a resumed read cannot tell that
the file was overwritten with one of the same size. As rclone does,
``fs.get_file()`` compares the size and MD5 of a stored file with the
values from its listing before publishing the local copy. A recursive
download uses those same fields from its tree or glob listing. A mismatch
raises ``OSError`` with ``errno.EIO`` and preserves the previous local file.
Workspace exports, shortcut targets and bare file IDs have no stored-byte
checksum in the source listing. Files read with ``open()`` stream directly
to the caller.

``get_file()`` writes to a temporary file on the destination filesystem.
After the file closes and any available integrity checks pass, it
atomically replaces the destination name. If the download fails, the old
copy stays in place. A first download that fails leaves the name unused.
During an overwrite, the old and new copies both need disk space.

An existing regular file keeps its POSIX read, write, and execute bits.
A new file uses the directory's usual file creation permissions. If the
destination is a symlink, the downloaded file replaces the link and its
target stays untouched. Other hard links keep the previous contents.
Directories and special files cannot be replaced by a downloaded file.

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

Existing GoogleAuth
~~~~~~~~~~~~~~~~~~~

Pass an already-configured :class:`~pydrive2.auth.GoogleAuth` instance as
``google_auth`` to reuse its credentials and ``http_timeout``:

.. code-block:: python

    from pydrive2.auth import GoogleAuth
    from pydrive2.fs import GDriveFileSystem

    gauth = GoogleAuth()
    gauth.LocalWebserverAuth()
    fs = GDriveFileSystem("root", google_auth=gauth)

Additional parameters
---------------------

:trash_only (bool):
    Move files to the trash on removal (default: true). Set to false for
    permanent deletion.
:acknowledge_abuse (bool):
    Acknowledge the risk when downloading a file flagged as abusive.
    See :ref:`abusive-files`.
:http_timeout (float | None):
    Seconds a Drive request may make no progress before it fails
    (default: 60). ``None`` waits without a limit. Used when the
    filesystem signs in itself; ignored when ``google_auth`` is supplied.

Using filesystem
----------------

.. code-block:: python

    fs.makedirs("FOLDER_ID/reports/2026", exist_ok=True)
    for parent, directories, files in fs.walk("FOLDER_ID/reports"):
        for name in files:
            print(f"{parent}/{name}")

``mkdir(path)`` defaults to ``create_parents=True`` (creating missing
parents while still raising ``FileExistsError`` if ``path`` exists); pass
``mkdir(path, create_parents=False)`` to require an existing parent.
``makedirs(path, exist_ok=True)`` creates missing parents and accepts an
existing directory. The filesystem caches directory IDs to speed up
repeated lookups. After an external move or deletion, use
``fs.invalidate_cache(path)`` for the affected path or
``fs.invalidate_cache()`` to clear the whole cache.

When listing a single Drive folder, ``ls()`` returns entries in page order.
A file renamed during pagination can appear under both names.

A file opened for reading, and ``fs.get_file()``, download the whole file
with one request, as rclone does, and take ``fs.blocksize`` bytes (4 MiB
by default) from the connection at a time. Pass a positive ``block_size``
to ``fs.open()`` or ``fs.get_file()`` to take another number of bytes at a
time. A download holds about two blocks in memory, whatever the size of
the file. Closing a file before its end closes the connection.
``fs.head()``, ``fs.tail()`` and ``fs.cat_file(path, start, end)``
download only the bytes they return, with three exceptions. On a
filesystem opened at a file ID, or for a shortcut to a file (whose target
size is not in the listing), a negative ``end`` downloads from ``start`` to
the end of the file before slicing (for example, a positive ``start`` with a
negative ``end`` reads through EOF). A read with ``compression`` downloads
blocks from the beginning of the file. Drive exports a Google Workspace
file whole. A writer buffers data locally, using a
temporary file for larger uploads. Calling ``flush()`` flushes the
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
