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

Manual OAuth tests
------------------

Tests marked ``manual`` require interaction. For local browser sign-in, use
a desktop OAuth client. Place its downloaded configuration in
``pydrive2/test/client_secrets.json`` locally and configure the corresponding
test settings under ``pydrive2/test/settings/local/`` when using inline client
settings. Run the desired test by node ID, for example:

.. code-block:: sh

    python -m pytest -m manual pydrive2/test/test_oauth.py -k test_01

Keep local credentials and changes to the example client configuration out
of commits.
