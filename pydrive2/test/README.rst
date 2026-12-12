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

Each session creates one folder in ``root`` named ``pydrive2-test-``
followed by random hex digits, and the tests create everything inside it.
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

Manual OAuth tests
------------------

Tests marked ``manual`` require interaction. For local browser sign-in, use
a desktop OAuth client. Place its downloaded configuration in
``pydrive2/test/client_secrets.json`` locally and configure the corresponding
test settings under ``pydrive2/test/settings/local/`` when using inline client
settings. Run the desired test by node ID, for example:

.. code-block:: sh

    python -m pytest -m manual pydrive2/test/test_oauth.py -k test_01

The first test asks for read-only Drive metadata access and offline access.
It expires the saved access token, reloads the login with browser sign-in
disabled and reads the Drive account resource. It verifies that the refreshed
login was saved, then removes its temporary credential directory.

Keep local credentials and changes to the example client configuration out
of commits.
