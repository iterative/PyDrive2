Run tests locally
=================

From the repository root, install the test dependencies with Python 3.11
or newer and run the offline suite.

.. code-block:: sh

    python -m pip install -e '.[tests,fsspec]'
    python -m pytest -m "not manual and not drive"

Live Drive tests
----------------

The ``drive`` tests make real Google Drive requests, including creating,
sharing, and deleting test files. Use a dedicated test account with the
Drive API enabled and write access and storage in its ``root``.

The My Drive tests use one folder per session in ``root`` named
``pydrive2-test-`` followed by random hex digits.
The session permanently deletes the folder when it ends. A cancelled
session leaves its folder behind, so every session first permanently
deletes the folders in ``root`` whose names start with ``pydrive2-test-``
and that are more than a day old. Keep nothing of your own in such folders.

For the noninteractive suite, set ``GDRIVE_USER_CREDENTIALS_DATA`` to the
**contents of a service-account JSON key**. Some tests read this variable
directly. File-based tests write the key and saved tokens under pytest’s
temporary directory, which pytest can retain for several runs. A file under
``pydrive2/test/settings/local/`` overrides the matching settings template.
Relative service-key paths in either settings file start at ``pydrive2/test/``.
When set, the environment key takes precedence over the service key path.

.. code-block:: sh

    python -m pytest -m "drive and not manual"

Filesystem mounts
^^^^^^^^^^^^^^^^^

The live filesystem suite in ``test_fs.py`` mounts its test folder by
path under ``root`` by default. To mount the same kind of folder by its
Drive ID, as DVC does, run

.. code-block:: sh

    PYDRIVE2_TEST_FS_MOUNT=id python -m pytest -m "drive and not manual" pydrive2/test/test_fs.py

CI uses ``id`` on Linux and ``path`` on macOS and Windows. Tests that
choose their own roots, including app data and shared drives, keep them.

Big-listing folder
^^^^^^^^^^^^^^^^^^

Two filesystem tests read a permanent folder, ``root/pydrive2-ci-fixtures/big-v1``,
which no test writes to. Its ``flat`` folder holds 1,001 files, more than one
listing page, and its ``tree`` folder holds 51 subfolders, more than one query
asks about. Building it takes about 1,100 writes, so it is built once per account
rather than in every run.

If the tests report it missing or incomplete, rebuild it with the same
credentials. A complete folder is kept, and an incomplete one is replaced.

.. code-block:: sh

    python -m pydrive2.test.big_listing

CI has no local copy of the key, so to rebuild the CI account's folder, run
this command in a one-off job of the ``Tests`` workflow.

Shared-drive writes
^^^^^^^^^^^^^^^^^^^

Choose a dedicated drive under **Shared drives**. The test creates its
own folder. Sharing a folder from My Drive does not exercise the shared
drive's listing and permission rules.

For CI, give the existing service account Content manager access and set
the GitHub Actions repository secret ``GDRIVE_SHARED_DRIVE_ID`` to the
drive ID (the part after ``/folders/`` when you open the drive). To limit
access to one folder on that drive, grant access there and use its ID
instead. The Linux live job runs the test automatically. An unset ID
skips the test. An invalid location or insufficient permissions fail it.

To run locally without the service key, sign in with a dedicated user
that has the same access. The browser test uses the OAuth client from
``test_oauth_test_03.yaml`` and keeps the login in memory.

.. code-block:: sh

    GDRIVE_SHARED_DRIVE_ID=DRIVE_ID python -m pytest -q -rs -m manual \
        pydrive2/test/test_fs_folder_id.py::test_shared_drive_writes

Both runs check the shared-drive ID and permissions before writing. Each
creates a unique ``pydrive2-shared-test-`` folder, checks create, overwrite,
copy, move and trash inside it, then trashes that folder even if an
assertion fails. If the job is cancelled, check for a leftover test folder.
The test never empties the trash.

Manual OAuth tests
------------------

Tests marked ``manual`` require interaction. For local browser sign-in, use
a desktop OAuth client. Place its downloaded configuration in
``pydrive2/test/client_secrets.json`` locally (gitignored) and override
inline client settings templates such as ``test_oauth_test_02.yaml`` under
``pydrive2/test/settings/local/`` (also gitignored). For
``test_fs.py::test_fs_oauth``, set ``GDRIVE_TEST_CLIENT_ID`` and
``GDRIVE_TEST_CLIENT_SECRET``. Run the desired test by node ID, for example:

.. code-block:: sh

    python -m pytest -m manual pydrive2/test/test_oauth.py -k test_01

The first test asks for read-only Drive metadata access and offline access.
It expires the saved access token, reloads the login with browser sign-in
disabled and reads the Drive account resource. It verifies that the refreshed
login was saved, then removes its temporary credential directory.

Keep local credentials and client secrets out of commits.
