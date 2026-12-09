File listing made easy
======================

PyDrive2 handles pagination and returns
:class:`~pydrive2.files.GoogleDriveFile` instances.

.. _get-all-files-which-matches-the-query:

List matching files
-------------------

Pass the `files.list query parameters`_ to
:meth:`~pydrive2.drive.GoogleDrive.ListFile` as a dictionary. It returns a
:class:`~pydrive2.files.GoogleDriveFileList`.
:meth:`~pydrive2.apiattr.ApiResourceList.GetList` fetches all matches when
you omit ``pageSize``. If you set ``pageSize``, each call fetches one page.

Use Drive v3 names such as ``name`` and ``modifiedTime`` in the
`file search guide`_. Request specific fields with a field mask, for
example ``{"fields": "files(id,name,parents)"}``. PyDrive2 requests the
next page token automatically so field selection preserves pagination.

.. code-block:: python

    from pydrive2.drive import GoogleDrive

    # Create GoogleDrive instance with authenticated GoogleAuth instance
    drive = GoogleDrive(gauth)

    # Auto-iterate through all files in the root folder.
    file_list = drive.ListFile(
        {'q': "'root' in parents and trashed=false"}
    ).GetList()
    for file1 in file_list:
        print('name: %s, id: %s' % (file1['name'], file1['id']))

To update a returned file, include ``id`` in any custom field mask, such as
``files(id,name)``. The default listing already includes the ID.

``GetList()`` keeps every returned file in memory, about 1.4 KB each with the
default fields, so 100,000 files take about 140 MB. For a large folder,
iterate page by page as shown below, or request fewer fields. The
:doc:`fsspec filesystem <fsspec>` does not keep these objects.

Paginate and iterate through files
----------------------------------

To process one page at a time, iterate over the result of
:meth:`~pydrive2.drive.GoogleDrive.ListFile`. In this example, each page
contains up to ten files.

.. code-block:: python

    for file_list in drive.ListFile({'q': 'trashed=false', 'pageSize': 10}):
        print('Received %s files from Files.list()' % len(file_list))  # <= 10
        for file1 in file_list:
            print('name: %s, id: %s' % (file1['name'], file1['id']))


.. _files.list query parameters:
   https://developers.google.com/workspace/drive/api/reference/rest/v3/files/list#query-parameters
.. _file search guide:
   https://developers.google.com/workspace/drive/api/guides/search-files
