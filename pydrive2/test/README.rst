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
Drive API enabled. The filesystem tests create files under the account's
``root`` and require write access and storage there.

For the noninteractive suite, set ``GDRIVE_USER_CREDENTIALS_DATA`` to the
**contents of a service-account JSON key**. Some tests read this variable
directly. The helpers also write it to ``/tmp/pydrive2/credentials.json``
and prepare local copies of the settings templates. Run locally in a
private test environment and remove the generated credential files when
finished.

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

Keep local credentials and changes to the example client configuration out
of commits.
