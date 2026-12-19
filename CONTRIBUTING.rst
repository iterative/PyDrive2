Contributing guidelines
=======================

Contributing code
-----------------

Submit changes in a pull request. GitHub's `pull request guide`_ describes
how to propose and review changes.

Install the development tools with
``python -m pip install -e '.[tests,fsspec,typing]'``. Run ``ruff check .`` to
lint Python files and ``ruff format .`` to format them. Run ``python -m mypy``
to type-check the package for Python 3.11.

See the `test guide <pydrive2/test/README.rst>`_ for offline and live suites
and the `documentation guide <docs/README.md>`_ to preview the site.

.. _pull request guide: https://docs.github.com/en/pull-requests

Updating GitHub Actions
-----------------------

Install the GitHub CLI extension once with
``gh extension install github/gh-actions-lock``. After changing an action
reference, run ``gh actions-lock`` from the repository root. Review and commit
``.github/workflows/actions.lock`` with the workflow changes. Run
``gh actions-lock --verify`` to repeat the CI check locally.

Live Drive tests for external pull requests
-------------------------------------------

Every matrix job runs the offline suite. Three jobs, one per OS (Ubuntu on
Python 3.11, macOS on 3.13, Windows on 3.15), then run the live suite. Fork and
Dependabot PRs normally have no repository Drive credential, so the live
step fails in those three jobs. Their offline results are visible in every
job.

To land a reviewed external change, a maintainer can open a PR from a
branch in this repository. The required ``Live Drive tests`` check passes
when every test job succeeds.
