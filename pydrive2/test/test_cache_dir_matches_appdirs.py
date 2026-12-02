"""Temporary: the cache folder must stay where appdirs put it, on every OS."""

import appdirs

from pydrive2.fs.spec import _user_cache_dir


def test_user_cache_dir_matches_appdirs():
    expected = appdirs.user_cache_dir("pydrive2fs", appauthor=False)
    assert _user_cache_dir("pydrive2fs") == expected
