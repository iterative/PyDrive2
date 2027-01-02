"""Sphinx configuration for the PyDrive2 documentation."""

import os
import sys
from importlib.metadata import version as package_version

# autodoc reads the package from the repository root.
sys.path.insert(0, os.path.abspath("../"))

project = "PyDrive2"
author = "JunYoung Gwak, Scott Blevins, Robin Nabel, Iterative Inc"
copyright = (
    "%Y, JunYoung Gwak, Scott Blevins, Robin Nabel, Google Inc, Iterative Inc"
)
release = package_version("PyDrive2")
version = ".".join(release.split(".")[:2])

extensions = ["sphinx.ext.autodoc", "sphinx.ext.githubpages"]
# Keep third-party fsspec NumPy docstrings out of our strict RST API reference.
autodoc_inherit_docstrings = False
root_doc = "index"
exclude_patterns = ["_build"]
language = "en"
pygments_style = "sphinx"
html_theme = "furo"
html_title = f"{project} documentation"
