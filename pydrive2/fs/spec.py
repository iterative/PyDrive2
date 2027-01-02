import copy
import ctypes
import errno
import hashlib
import io
import logging
import os
import posixpath
import re
import ssl
import stat
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import closing, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
from glob import has_magic
from http.client import HTTPException, IncompleteRead
from itertools import count, groupby, islice, pairwise
from operator import attrgetter
from weakref import WeakValueDictionary

from fsspec.callbacks import DEFAULT_CALLBACK
from fsspec.implementations.local import (
    LocalFileSystem,
    make_path_posix,
    trailing_sep,
)
from fsspec.spec import AbstractFileSystem
from fsspec.utils import check_contained, other_paths, stringify_path
from google.auth.exceptions import TransportError
from google.oauth2 import service_account
from httplib2 import HttpLib2Error, ServerNotFoundError
from requests.exceptions import ChunkedEncodingError, Timeout
from requests.exceptions import ConnectionError as RequestsConnectionError

from pydrive2.auth import (
    AuthenticationError,
    AuthenticationRejected,
    AuthError,
    GoogleAuth,
    InvalidCredentialsError,
    RefreshError,
)
from pydrive2.drive import GoogleDrive
from pydrive2.files import (
    _EXPORT_FORMAT_REFUSALS,
    FOLDER_MIME_TYPE,
    SHORTCUT_MIME_TYPE,
    ApiRequestError,
    FileNotDownloadableError,
    _FileMetadataPages,
)
from pydrive2.fs._cache import DirectoryCache, KnownFile
from pydrive2.fs.utils import IterStream
from pydrive2.settings import InvalidConfigError

__all__ = ["GDriveAuthError", "GDriveBufferedWriter", "GDriveFileSystem"]

logger = logging.getLogger(__name__)

_INFO_FIELDS = "mimeType,size,md5Checksum"
_SHORTCUT_FIELDS = "shortcutDetails(targetId,targetMimeType)"
_LIST_FIELDS = (
    "nextPageToken,incompleteSearch,"
    f"files(id,name,parents,{_INFO_FIELDS},{_SHORTCUT_FIELDS})"
)
# Folders, Google Docs, Sheets and the like, and shortcuts.
_WORKSPACE_TYPE_PREFIX = "application/vnd.google-apps."
_NAME_FIELDS = "nextPageToken,incompleteSearch,files(id,name,parents,mimeType)"
_MAX_QUERY_TERMS = 50
_CONNECTION_RETRIES = 3
# One request for IDs covers this many new files and folders.
_NEW_ID_BATCH = 100
# Writes replace only these latest files, about 350 bytes each.
_KNOWN_FILES_LIMIT = 10_000
_CONNECTION_ERRORS = (
    TimeoutError,
    ConnectionError,
    IncompleteRead,
    ssl.SSLError,
    ServerNotFoundError,
    TransportError,
    RequestsConnectionError,
    ChunkedEncodingError,
    Timeout,
)
_CSIDL_LOCAL_APPDATA = 28
_ROOT_ALIASES = {"root", "appDataFolder"}
_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
_LIST_ALL_SCOPES = {
    _DRIVE_SCOPE + suffix
    for suffix in ("", ".readonly", ".metadata", ".metadata.readonly")
}
_APP_DATA_SCOPES = {_DRIVE_SCOPE + ".appdata", _DRIVE_SCOPE + ".appfolder"}
_EXPORT_REFUSALS = _EXPORT_FORMAT_REFUSALS | {"cannotDownloadFile"}
# rclone's default --drive-export-formats: the extension and export type.
_EXPORT_FORMATS = {
    "application/vnd.google-apps.document": (
        ".docx",
        (
            "application/vnd.openxmlformats-officedocument"
            ".wordprocessingml.document"
        ),
    ),
    "application/vnd.google-apps.spreadsheet": (
        ".xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    "application/vnd.google-apps.presentation": (
        ".pptx",
        (
            "application/vnd.openxmlformats-officedocument"
            ".presentationml.presentation"
        ),
    ),
    "application/vnd.google-apps.drawing": (".svg", "image/svg+xml"),
}

_COMMON_SETTINGS = {
    "get_refresh_token": True,
    "oauth_scope": [
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/drive.appdata",
    ],
}


@dataclass(slots=True)
class _ListedChild:
    id: str
    parent: str | None
    name: str
    mime_type: str
    ambiguous: bool
    size: int | None
    checksum: str | None
    target_id: str | None = None
    target_mime_type: str | None = None

    @classmethod
    def from_drive(cls, parent, item):
        size = item.get("size")
        target = item.get("shortcutDetails") or {}
        return cls(
            id=item["id"],
            parent=parent,
            name=item["name"],
            # Listed items share a few types, so they share the strings.
            mime_type=sys.intern(item["mimeType"]),
            ambiguous=len(item.get("parents", ())) > 1,
            size=int(size) if size is not None else None,
            checksum=item.get("md5Checksum"),
            target_id=target.get("targetId"),
            target_mime_type=target.get("targetMimeType"),
        )

    @property
    def is_folder(self):
        return self.mime_type == FOLDER_MIME_TYPE

    def entry(self, name, detail=True):
        if not detail:
            return name
        if self.is_folder:
            return _directory_entry(name)
        return _regular_file_entry(name, self.size, self.checksum)

    @property
    def folder_target(self):
        if (
            self.mime_type == SHORTCUT_MIME_TYPE
            and self.target_mime_type == FOLDER_MIME_TYPE
        ):
            return self.target_id
        return None


@dataclass(frozen=True, slots=True)
class _Download:
    """What a read of a path downloads, and how Drive exports it."""

    path: str
    item_id: str
    export_type: str | None = None
    extension: str = ""
    shortcut: bool = False
    size: int | None = None
    checksum: str | None = None


@dataclass(slots=True)
class _LinkedDirectory:
    fs: "GDriveFileSystem"
    id: str
    ancestors: frozenset[str]
    # Physical parent edges are shared by all directories in this subtree.
    parents: dict[str, str | None] = field(default_factory=dict)


@dataclass(slots=True, repr=False)
class _GetCall:
    """One get() call, which names local files after remote ones."""

    recursive: bool
    explicit_sources: set[str]
    refused_exports: list[str] | None
    saved: set[str | tuple[int, int]] = field(default_factory=set)
    blockers: set[str] = field(default_factory=set)
    # Aliases belong to this download. Never publish them in the directory
    # cache used to resolve uploads, moves and deletes.
    linked_dirs: dict[str, dict[str, _LinkedDirectory]] = field(
        default_factory=dict
    )
    linked_files: dict[str, _ListedChild] = field(default_factory=dict)
    targets: dict[str, "GDriveFileSystem | None"] = field(default_factory=dict)
    real_dirs: set[str] = field(default_factory=set)

    def _folder_target(self, fs, path, target, ancestors, *, explicit):
        if target in ancestors:
            logger.warning(
                "Skipping %s: folder shortcut points to an ancestor", path
            )
            return None
        if target not in self.targets:
            target_fs = GDriveFileSystem(
                target, google_auth=fs.client.auth, skip_instance_cache=True
            )
            try:
                metadata = target_fs._get_root_metadata()
            except FileNotFoundError:
                metadata = {}
            self.targets[target] = (
                target_fs
                if metadata.get("mimeType") == FOLDER_MIME_TYPE
                else None
            )
        mount = self.targets[target]
        if mount is None:
            message = (
                f"{path} is a shortcut to a folder that is gone "
                "or not shared with this account"
            )
            if explicit:
                raise FileNotDownloadableError(message)
            logger.warning("Skipping %s: %s", path, message)
            return None
        return _LinkedDirectory(mount, target, ancestors)

    def link_folder(self, fs, path, target, ancestors):
        branch = self._folder_target(
            fs, path, target, ancestors, explicit=path in self.explicit_sources
        )
        if branch is not None:
            self.linked_dirs.setdefault(path, {})[branch.id] = branch
        return branch

    def resolve_link_child(self, fs, root, base, last, match):
        """Resolve a source such as root/link/subdir without caching alias paths."""
        link = min(
            (item for item in match.files if item.folder_target),
            key=attrgetter("id"),
            default=None,
        )
        if link is None:
            return _PathMatch([])
        path = posixpath.join(root, last)
        first = self._folder_target(
            fs, path, link.folder_target, frozenset(), explicit=False
        )
        if first is None:
            return _PathMatch([])
        # A prefix may select a regular file when requested as a separate source.
        branches = {first.id: first}
        destination = posixpath.join(root, base)
        for name in base[len(last) + 1 :].split("/"):
            children: list[tuple[_ListedChild, _LinkedDirectory]] = []
            for branch in branches.values():
                mount = branch.fs
                with mount._dirs.listing(
                    mount._dirs.generation, [branch.id], name=name
                ) as listing:
                    children.extend(
                        (item, branch)
                        for item in mount._list_children(listing)
                    )
            path = posixpath.join(path, name)
            branches = {}
            for item, branch in children:
                if item.is_folder:
                    ancestors = self.ancestors(
                        branch.fs, branch.id, branch.parents, branch.ancestors
                    )
                    branches[item.id] = _LinkedDirectory(
                        branch.fs, item.id, ancestors
                    )
            if branches:
                continue
            if path != destination:
                # Only folder shortcuts can supply the next path segment.
                children = [row for row in children if row[0].folder_target]
            if not children:
                return _PathMatch([])
            item, branch = min(children, key=lambda row: row[0].id)
            if item.folder_target:
                ancestors = self.ancestors(
                    branch.fs, branch.id, branch.parents, branch.ancestors
                )
                target = self._folder_target(
                    branch.fs,
                    path,
                    item.folder_target,
                    ancestors,
                    explicit=path == destination
                    and path in self.explicit_sources,
                )
                if target is None:
                    return _PathMatch([])
                branches[target.id] = target
            else:
                self.linked_files[path] = item
                return _PathMatch([], [item])
        self.linked_dirs.setdefault(destination, {}).update(branches)
        return _PathMatch(list(branches))

    def ancestors(self, fs, parent, parents, inherited):
        ids = set(inherited)
        while parent is not None and parent not in ids:
            ids.add(parent)
            if parent in _ROOT_ALIASES:
                ids.add(fs._canonical_id(parent))
            parent = parents.get(parent)
        return frozenset(ids)

    def _select_children(self, parent, siblings):
        real_folders = {item.name for item in siblings if item.is_folder}
        shadowed = {
            item.name
            for item in siblings
            if not item.is_folder and item.name in real_folders
        }
        self.real_dirs.update(
            posixpath.join(parent, name) for name in shadowed
        )
        names = {
            item.name for item in siblings if item.folder_target
        } - real_folders
        if not names and not shadowed:
            return siblings
        preferred = _preferred_ids(
            (item for item in siblings if item.name in names), True
        )
        return [
            item
            for item in siblings
            if (item.is_folder or item.name not in shadowed)
            and item.id == preferred.get(item.name, item.id)
        ]

    def _follow_shortcut(
        self, mount, path, item, parents, inherited, prefix, limit, pending
    ):
        chain = self.ancestors(mount, item.parent, parents, inherited)
        branch = self.link_folder(mount, path, item.folder_target, chain)
        if branch is None:
            return None
        remaining = (
            None
            if limit is None
            else limit - (path.count("/") - prefix.count("/"))
        )
        if remaining is None or remaining > 0:
            pending.append(
                (
                    branch.fs,
                    path,
                    [branch.id],
                    branch.fs._dirs.generation,
                    remaining,
                    chain,
                )
            )
        return replace(item, mime_type=FOLDER_MIME_TYPE)

    def walk(self, fs, start, ids, generation, maxdepth, fields):
        pending = [(fs, start, ids, generation, maxdepth, frozenset[str]())]
        if start in self.linked_dirs:
            grouped: dict[
                tuple[GDriveFileSystem, frozenset[str]], list[str]
            ] = {}
            for branch in self.linked_dirs[start].values():
                chain = self.ancestors(
                    branch.fs,
                    branch.parents.get(branch.id),
                    branch.parents,
                    branch.ancestors,
                )
                grouped.setdefault((branch.fs, chain), []).append(branch.id)
            pending = [
                (mount, start, ids, mount._dirs.generation, maxdepth, chain)
                for (mount, chain), ids in grouped.items()
            ]
        while pending:
            mount, prefix, ids, generation, limit, inherited = pending.pop()
            parents: dict[str, str | None] = {}
            linked = prefix in self.linked_dirs
            for parent, children, complete in mount._walk_folders(
                prefix,
                ids,
                generation,
                limit,
                fields,
                download_ancestors=inherited,
            ):
                parents.update(
                    (item.id, item.parent)
                    for item in children
                    if item.is_folder
                )
                children = self._select_children(parent, children)
                if not linked and not any(
                    item.folder_target for item in children
                ):
                    yield parent, children, complete
                    continue
                rows = []
                for item in children:
                    if not linked and not item.folder_target:
                        rows.append(item)
                        continue
                    if (
                        item.name in ("", ".", "..")
                        or os.path.basename(item.name) != item.name
                    ):
                        raise ValueError(
                            f"Cannot represent Drive name {item.name!r} under {parent}"
                        )
                    path = posixpath.join(parent, item.name)
                    if item.is_folder:
                        self.linked_dirs.setdefault(path, {})[item.id] = (
                            _LinkedDirectory(
                                mount, item.id, inherited, parents
                            )
                        )
                    elif item.folder_target:
                        item = self._follow_shortcut(
                            mount,
                            path,
                            item,
                            parents,
                            inherited,
                            prefix,
                            limit,
                            pending,
                        )
                        if item is None:
                            continue
                    else:
                        previous = self.linked_files.get(path)
                        if previous is None or item.id < previous.id:
                            self.linked_files[path] = item
                    rows.append(item)
                yield parent, rows, complete

    def is_blocked(self, rpath, directory):
        path = _blocking_file(directory, self.saved)
        if path is None:
            return False
        key = os.path.normcase(path)
        if key not in self.blockers:
            self.blockers.add(key)
            logger.warning(
                "Skipping %s: another item was saved as %s, "
                "so nothing is saved below it",
                rpath,
                path,
            )
        return True

    def record(self, path):
        # A previously existing parent is also taken once we save a child.
        for entry in _local_parents(path):
            if os.path.normcase(entry) in self.saved:
                break
            self.saved.update(_local_keys(entry))


class _RecursiveDownload(AbstractFileSystem):
    """Give fsspec's get() this transfer's view of folder shortcuts."""

    cachable = False

    def __init__(self, fs, call):
        super().__init__()
        self.fs = fs
        self.call = call

    def expand_path(self, path, recursive=False, maxdepth=None, **kwargs):
        return self.fs.expand_path(path, recursive, maxdepth, **kwargs)

    def isdir(self, path):
        path = self.fs._canonical_path(path)
        if path in self.call.real_dirs or path in self.call.linked_dirs:
            return True
        if path in self.call.linked_files:
            return False
        return self.fs.isdir(path)

    def get_file(self, rpath, lpath, **kwargs):
        return self.fs.get_file(rpath, lpath, **kwargs)


class _SkippedDownload(Exception):
    """Unwind an incomplete local download after logging its omission."""


def _download_of(
    path,
    item_id,
    mime_type,
    target_id=None,
    target_type=None,
    *,
    size=None,
    checksum=None,
):
    shortcut = mime_type == SHORTCUT_MIME_TYPE
    if shortcut:
        if not target_id:
            raise FileNotDownloadableError(f"{path} has no shortcut target ID")
        if target_type == FOLDER_MIME_TYPE:
            raise FileNotDownloadableError(f"{path} is a shortcut to a folder")
        item_id, mime_type = target_id, target_type
    if mime_type in _EXPORT_FORMATS:
        extension, export_type = _EXPORT_FORMATS[mime_type]
        return _Download(path, item_id, export_type, extension, shortcut)
    if mime_type and mime_type.startswith(_WORKSPACE_TYPE_PREFIX):
        raise FileNotDownloadableError(
            f"Drive has no download for {path} ({mime_type})"
        )
    return _Download(
        path,
        item_id,
        shortcut=shortcut,
        size=None if shortcut else size,
        checksum=None if shortcut else checksum,
    )


@dataclass
class _MoveTarget:
    active: int = 0
    overlapping: bool = False


@dataclass(slots=True)
class _ItemClaim:
    claimed: bool
    changed: bool = False
    arrived_at: str | None = None

    def upload(self, item):
        # A lost reply can mean the move succeeded. A later
        # rejection cannot rule out an earlier successful attempt.
        try:
            item.Upload()
        except ApiRequestError as exc:
            if exc.error.get("code", 0) >= 500:
                self.changed = True
            raise
        except BaseException:
            self.changed = True
            raise
        self.changed = True


@dataclass
class _PathMatch:
    folders: list[str]
    files: list[_ListedChild] = field(default_factory=list)
    # The parents whose items of this name a listing has just read.
    searched: list[str] = field(default_factory=list)

    def __bool__(self):
        return bool(self.folders or self.files)

    @property
    def ids(self):
        return self.folders + [item.id for item in self.files]


class _PathResolver:
    """Resolve paths for one operation. A superseded lookup finishes uncached."""

    def __init__(self, fs, *, fresh=False):
        self.fs = fs
        self.fresh = fresh
        self.complete = True
        self.generation = None if fresh else fs._dirs.generation
        self.mount: _PathMatch | None = None

    def child(self, parents, path, name, *, folders_only, create=False):
        if path == self.fs.base and self.mount is not None:
            return self.mount, False

        cache = self.fs._dirs
        # Hold the name lock across both the lookup and a possible creation.
        parent = min(parents) if create else None
        lock = (
            self.fs._creation_lock(parent, name) if create else nullcontext()
        )
        with lock:
            folders = cache.lookup(
                parents, name, self.generation, folders_only=folders_only
            )
            if folders:
                return _PathMatch(folders), False

            with cache.listing(self.generation, parents, name=name) as listing:
                match = self.fs._match_children(listing)
                created = create and not match
                if created:
                    item_id = self.fs._gdrive_create_dir(parent, name)["id"]
                    cache.created(listing, parent, item_id)
                    match.folders.append(item_id)
            self.complete = self.complete and listing.complete
            self.generation = listing.generation
            return match, created

    def _walk(self, path, *, folders_only, create=False):
        parent, folders, remaining = self.fs._dirs.prefix(
            path, self.generation, folders_only=folders_only
        )
        match = _PathMatch(folders)
        for name in remaining:
            parent = posixpath.join(parent, name)
            match, _ = self.child(
                match.folders,
                parent,
                name,
                folders_only=folders_only or parent != path,
                create=create,
            )
            if not match.folders:
                break
        return parent, match

    def resolve(self, path, *, folders_only=False):
        last, match = self._walk(path, folders_only=folders_only)
        return match if last == path else _PathMatch([])

    def directory(self, path, *, create=False):
        last, match = self._walk(path, folders_only=True, create=create)
        if match.folders:
            return match
        blocked = posixpath.join(self.fs.root, last)
        if self.fresh:
            self.fs._dirs.invalidate(last, folders_only=bool(match.files))
        if match:
            raise NotADirectoryError(
                errno.ENOTDIR, os.strerror(errno.ENOTDIR), blocked
            )
        raise FileNotFoundError(
            errno.ENOENT, os.strerror(errno.ENOENT), blocked
        )


def _drain(items):
    """Consume a list in order so each row can be freed as its result is built."""
    items.reverse()
    while items:
        yield items.pop()


def _preferred_ids(children, withdirs):
    """Only same-name siblings need a tie-breaker, as in info()."""
    items = (item for item in children if withdirs or not item.is_folder)
    preferred: dict[str, str] = {}
    for left, right in pairwise(sorted(items, key=attrgetter("name"))):
        if left.name == right.name:
            preferred[left.name] = min(
                preferred.get(left.name, left.id), right.id
            )
    return preferred


def _select_item_id(path, ids):
    if ids:
        return min(ids)
    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)


class _ListedItems:
    """Drive items gathered while listing paths for one transfer or removal."""

    def __init__(self, *, download, recursive, use_file_ids, removal=False):
        self.download = download
        self.recursive = recursive
        self.use_file_ids = use_file_ids
        self.removal = removal
        self.ids: dict[str, _ListedChild] = {}
        self.duplicates: set[str] = set()

    def record(self, path: str, item: _ListedChild) -> None:
        if not self.use_file_ids and not (self.recursive and item.is_folder):
            return
        known = self.ids.get(path)
        if self.removal and known is not None and known.id != item.id:
            self.duplicates.add(path)
        if known is None or item.id < known.id:
            self.ids[path] = item

    def invalidate(self) -> None:
        self.use_file_ids = False
        self.ids = {
            path: item
            for path, item in self.ids.items()
            if self.recursive and item.is_folder
        }
        self.duplicates.clear()

    def lookup(self, path: str) -> _ListedChild | None:
        return self.ids.get(path)

    def unique(self, path: str) -> _ListedChild | None:
        item = self.ids.get(path)
        if item is None or item.ambiguous or path in self.duplicates:
            return None
        return item

    def unique_file(self, path: str) -> _ListedChild | None:
        item = self.unique(path)
        return item if item and not item.is_folder else None

    def unique_child(self, path: str, parent_id: str) -> _PathMatch | None:
        item = self.unique(path)
        if item is None or item.parent != parent_id:
            return None
        if item.is_folder:
            return _PathMatch([item.id])
        return _PathMatch([], [item])


_CAPTURED_LISTING: ContextVar[
    tuple["GDriveFileSystem", _ListedItems] | None
] = ContextVar("_captured_listing", default=None)
_TRANSFER_ITEM: ContextVar[
    tuple["GDriveFileSystem", str, _ListedChild] | None
] = ContextVar("_transfer_item", default=None)
_FALLBACK_COPY_PROGRESS: ContextVar[
    Callable[[object, object], None] | None
] = ContextVar("_fallback_copy_progress", default=None)
_ABSTRACT_COPY = AbstractFileSystem.copy


@contextmanager
def _fallback_copy_progress(fs, callback, *, empty_list):
    """Count copies only when a mixin forwards progress to cp_file unchanged."""
    if callback is DEFAULT_CALLBACK:
        yield
        return

    def state():
        return getattr(callback, "size", None), getattr(
            callback, "value", None
        )

    initial = state()
    copied = 0

    def before_copy(sender, received):
        nonlocal copied
        if sender is not fs or received is not callback:
            return
        copied += 1

    token = _FALLBACK_COPY_PROGRESS.set(before_copy)
    try:
        yield
    finally:
        _FALLBACK_COPY_PROGRESS.reset(token)
    # A mixin can report progress after its last cp_file call.
    if state() == initial and (copied or empty_list):
        if initial[0] is None:
            callback.set_size(copied)
        if copied:
            callback.relative_update(copied)


def _check_replaceable(path, mime_type):
    if (mime_type or "").startswith(_WORKSPACE_TYPE_PREFIX):
        raise PermissionError(
            errno.EPERM,
            "Cannot replace a Google Workspace file or Drive shortcut",
            path,
        )


class GDriveAuthError(AuthError):
    pass


def _directory_entry(name):
    return {"name": name, "type": "directory", "size": 0}


@dataclass
class _FileEntry:
    """Instance dictionaries share their keys across a detailed listing."""

    name: str
    type: str
    size: int | None
    checksum: str | None


def _regular_file_entry(name, size, checksum):
    return vars(
        _FileEntry(
            name, "file", int(size) if size is not None else None, checksum
        )
    )


def _file_entry(name, item, detail=True):
    if item["mimeType"] == FOLDER_MIME_TYPE:
        name = name.rstrip("/") + "/"
        return _directory_entry(name) if detail else name
    if detail:
        return _regular_file_entry(
            name, item.get("size"), item.get("md5Checksum")
        )
    return name


def _content_size(size, checksum):
    """The size of a file's stored bytes, or None if Drive stores none.

    Drive gives no checksum to Google Workspace files and shortcuts, and
    their size is not the length of an export.
    """
    if checksum is None or size is None:
        return None
    return int(size)


def _quote_query_value(value):
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _ancestors(path):
    path = path.rstrip("/")
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        yield path


def _local_parents(path):
    """Yield the resolved path itself, then its parents."""
    while True:
        yield path
        parent = os.path.dirname(path)
        if parent == path:
            return
        path = parent


def _batches(items, size):
    iterator = iter(items)
    while batch := list(islice(iterator, size)):
        yield batch


def _unique(items):
    seen = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            yield item


def _user_cache_dir(name):
    """Return the per-user cache folder, at the path appdirs used."""
    if sys.platform == "win32":
        # The shell knows where a redirected Local AppData folder is.
        local = ctypes.create_unicode_buffer(1024)
        failure = ctypes.windll.shell32.SHGetFolderPathW(
            None, _CSIDL_LOCAL_APPDATA, None, 0, local
        )
        if failure:
            raise OSError(
                "Cannot find the Local AppData folder for the token cache"
            ) from ctypes.WinError(failure)
        return os.path.join(os.path.normpath(local.value), name, "Cache")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~/Library/Caches"), name)
    # An empty XDG_CACHE_HOME counts as unset.
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, name)


class _NotRetried(Exception):
    """Carries an error out of a retry loop that must not repeat it."""


class _DirectoryNotEmpty(OSError):
    """Drive listed a child during the emptiness check for removal."""


@contextmanager
def _unwrap_not_retried():
    try:
        yield
    except _NotRetried as carried:
        cause = carried.__cause__
        assert cause is not None
        raise cause from cause.__cause__


def _is_not_found(exc):
    return isinstance(exc, ApiRequestError) and exc.error.get("code") == 404


class _ReadProgress:
    """Pass a stream through and report how far it has been read."""

    def __init__(self, stream, update):
        self._stream = stream
        self._update = update
        self._reported = 0

    def read(self, *args, **kwargs):
        data = self._stream.read(*args, **kwargs)
        # A repeated upload reads the same bytes again, and they count once.
        position = self._stream.tell()
        if position > self._reported:
            newly_read = position - self._reported
            self._reported = position
            try:
                self._update(newly_read)
            except Exception as exc:
                # The caller's callback failed, not the connection.
                raise _NotRetried from exc
        return data

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _is_connection_failure(exc):
    if not isinstance(exc, _CONNECTION_ERRORS):
        return False
    # A certificate that fails verification will fail again, even wrapped.
    pending: list[BaseException] = [exc]
    seen = set()
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, ssl.SSLCertVerificationError):
            return False
        pending.extend(
            cause
            for cause in (error.__cause__, error.__context__, *error.args)
            if isinstance(cause, BaseException)
        )
    return True


def _gdrive_retry(
    func,
    *,
    connection_failures=False,
    server_errors=True,
    delete_conflict_retries=0,
):
    def should_retry(exc):
        if not isinstance(exc, ApiRequestError):
            return False

        error_code = exc.error.get("code", 0)
        if error_code == 429 or (server_errors and 500 <= error_code < 600):
            return True
        return error_code == 403 and exc.GetField("reason") in (
            "userRateLimitExceeded",
            "rateLimitExceeded",
        )

    @wraps(func)
    def retrying(*args, **kwargs):
        # 16 tries, start at 0.5s, multiply by golden ratio, cap at 20s
        drive_retries = 15
        connection_retries = _CONNECTION_RETRIES if connection_failures else 0
        conflict_retries = delete_conflict_retries
        retries = 0
        while True:
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                if (
                    conflict_retries
                    and isinstance(exc, ApiRequestError)
                    and exc.error.get("code") == 409
                    and exc.GetField("reason") == "conflict"
                ):
                    # An immediate retry on the same ID can finish a delete
                    # just after a write. Keep rate-limit backoff independent.
                    conflict_retries -= 1
                    logger.debug(
                        "Retrying permanent delete after Drive conflict"
                    )
                    continue
                if connection_retries and _is_connection_failure(exc):
                    connection_retries -= 1
                elif drive_retries and should_retry(exc):
                    drive_retries -= 1
                else:
                    raise
                logger.debug(f"Retrying GDrive API call, error: {exc}.")
                time.sleep(min(0.5 * 1.618**retries, 20))
                retries += 1

    return retrying


def _gdrive_retry_repeatable(func):
    """Retry timeouts and lost connections for operations safe to repeat."""
    return _gdrive_retry(func, connection_failures=True)


def _made_by_an_earlier_attempt(exc):
    # Drive answers this to a second create with an ID it has already used.
    return (
        exc.error.get("code") == 409
        and exc.GetField("reason") == "fileIdInUse"
    )


# Drive's answers when it does not take the ID for this kind of file.
_NO_GENERATED_ID = "generatedIdNotSupported"  # a Google Docs file
_ANOTHER_KIND_OF_ID = "fileIdNotUsable"  # a shortcut, given an ID for files


def _destination_mode(path):
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
    if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
        raise OSError(errno.EINVAL, "Cannot replace a special file", path)
    return mode


def _local_keys(path):
    """Check both the name and inode on case-insensitive volumes."""
    keys: set[str | tuple[int, int]] = {os.path.normcase(path)}
    with suppress(FileNotFoundError, NotADirectoryError):
        info = os.lstat(path)
        if info.st_ino:
            keys.add((info.st_dev, info.st_ino))
    return keys


def _blocking_file(directory, saved=frozenset()):
    """Find a file saved by this download where a directory is needed."""
    for path in _local_parents(directory):
        try:
            info = os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            # Windows can report a non-directory ancestor as missing.
            if os.path.normcase(path) in saved:
                return path
            continue
        if stat.S_ISDIR(info.st_mode):
            break
        if os.path.normcase(path) in saved or (
            info.st_ino and (info.st_dev, info.st_ino) in saved
        ):
            return path
        raise NotADirectoryError(
            errno.ENOTDIR, os.strerror(errno.ENOTDIR), path
        )
    return None


def _download_path(destination):
    path = os.fsdecode(destination)
    if not path:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
    parent, name = os.path.split(path)
    if name in ("", ".", ".."):
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
    parent = os.path.realpath(parent or ".")
    return os.path.join(parent, name)


@contextmanager
def _local_download(destination):
    """Publish the completed download at the validated local name."""
    parent = os.path.dirname(destination)
    os.makedirs(parent, exist_ok=True)
    # A private directory keeps partial bytes private while letting a new
    # file inherit normal creation permissions without changing the umask.
    with tempfile.TemporaryDirectory(dir=parent, prefix=".pydrive2-") as tmp:
        staged = os.path.join(tmp, "download")
        yield staged
        mode = _destination_mode(destination)
        if mode is not None and stat.S_ISREG(mode):
            os.chmod(staged, mode & 0o777)
        os.replace(staged, destination)


@contextmanager
def _translate_not_found(path, *, cause=None):
    try:
        yield
    except ApiRequestError as exc:
        if exc.error.get("code") != 404:
            raise
        raise FileNotFoundError(
            errno.ENOENT, os.strerror(errno.ENOENT), path
        ) from (cause if cause is not None else exc)


def _safe_reason(exc):
    """Describe a login failure without quoting text from another library."""
    if isinstance(exc, InvalidConfigError):
        return str(exc)
    if isinstance(exc, OSError) and exc.strerror:
        if exc.filename is None:
            return exc.strerror
        return f"{exc.strerror}: {exc.filename}"
    if isinstance(exc, RefreshError):
        return "the access token could not be refreshed"
    if isinstance(exc, TransportError):
        return "could not reach Google to sign in"
    if isinstance(exc, AuthenticationRejected):
        return "the sign-in was rejected"
    # PyDrive2 wrote the message itself unless it re-raised a library's error.
    if isinstance(exc, AuthenticationError) and exc.__cause__ is None:
        return str(exc)
    return None


@contextmanager
def _wrap_errors(client_json=False):
    try:
        yield
    except InvalidCredentialsError as exc:
        message = str(exc)
        if client_json and exc.__cause__ is not None:
            reason = str(exc.__cause__).rstrip(".")
            message = (
                f"Cannot use the user credentials in client_json: {reason}. "
                "Use the token JSON saved by a new sign-in with PyDrive2 2.x."
            )
        raise GDriveAuthError(message) from exc
    except Exception as exc:
        reason = _safe_reason(exc)
        message = "Failed to authenticate GDrive"
        raise GDriveAuthError(
            f"{message}: {reason}" if reason else message
        ) from exc


def _validate_cache_segment(value: object, label: str) -> str:
    """Validate a single path segment used in the local token cache."""
    if (
        not isinstance(value, str)
        or not value
        # Also rejects ".", "..", and Windows trailing-dot/space names.
        or value.endswith((".", " "))
        or "/" in value
        or "\\" in value
        or ":" in value
        or "\x00" in value
    ):
        raise ValueError(
            f"Invalid {label}: {value!r} must be a single path segment"
        )
    return value


def _ensure_private_dir(path: str) -> None:
    try:
        os.makedirs(path, mode=0o700)
    except OSError as exc:
        # Read-only mounts can report EROFS before EEXIST for an existing dir.
        if (
            isinstance(exc, FileExistsError) or exc.errno == errno.EROFS
        ) and os.path.isdir(path):
            return
        raise
    if os.name != "nt":
        os.chmod(path, 0o700)


def _client_auth(
    client_id=None,
    client_secret=None,
    client_json=None,
    client_json_file_path=None,
    profile=None,
    http_timeout=60,
):
    if client_json:
        save_settings = {
            "save_credentials_backend": "dictionary",
            "save_credentials_dict": {"creds": client_json},
            "save_credentials_key": "creds",
        }
    else:
        creds_file = client_json_file_path
        if not creds_file:
            client_id = _validate_cache_segment(client_id, "client_id")
            if profile is None or (isinstance(profile, str) and not profile):
                profile = "default"
            profile = _validate_cache_segment(profile, "profile")

            cache_root = _user_cache_dir("pydrive2fs")
            v2_dir = os.path.join(cache_root, "v2")
            cache_dir = os.path.join(v2_dir, client_id)
            for directory in (cache_root, v2_dir, cache_dir):
                _ensure_private_dir(directory)

            creds_file = os.path.join(cache_dir, f"{profile}.json")

        save_settings = {
            "save_credentials_backend": "file",
            "save_credentials_file": creds_file,
        }

    settings = {
        **copy.deepcopy(_COMMON_SETTINGS),
        "save_credentials": True,
        **save_settings,
        "client_config_backend": "settings",
        "client_config": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uri": "",
        },
    }

    auth = GoogleAuth(settings=settings, http_timeout=http_timeout)

    with _wrap_errors(client_json=bool(client_json)):
        auth.LocalWebserverAuth()

    return auth


def _service_auth(
    client_user_email=None,
    client_json=None,
    client_json_file_path=None,
    http_timeout=60,
):
    settings = {
        **copy.deepcopy(_COMMON_SETTINGS),
        "client_config_backend": "service",
        "service_config": {
            "client_user_email": client_user_email,
            "client_json": client_json,
            "client_json_file_path": client_json_file_path,
        },
    }

    auth = GoogleAuth(settings=settings, http_timeout=http_timeout)

    with _wrap_errors():
        auth.ServiceAuth()

    return auth


class GDriveFileSystem(AbstractFileSystem):
    """Access to gdrive as an fsspec filesystem"""

    protocol = "gdrive"

    def __init__(
        self,
        path="root",
        google_auth=None,
        client_id=None,
        client_secret=None,
        client_user_email=None,
        client_json=None,
        client_json_file_path=None,
        use_service_account=False,
        profile=None,
        trash_only=True,
        acknowledge_abuse=False,
        http_timeout=60,
        **kwargs,
    ):
        """Create an instance of GDriveFileSystem.

        :param path: gdrive path. Defaults to ``"root"`` (the Drive
            root), so ``fsspec`` can build the filesystem without one.
        :type path: str.
        :param google_auth: Authenticated GoogleAuth instance.
        :type google_auth: GoogleAuth.
        :param client_id: Client ID of the application.
        :type client_id: str
        :param client_secret: Client secret of the application.
        :type client_secret: str.
        :param client_user_email: User email that authority was delegated to
            (only for service account).
        :type client_user_email: str.
        :param client_json: Saved user credentials or a service-account key as JSON.
        :type client_json: str.
        :param client_json_file_path: User token cache or service-account key path.
        :type client_json_file_path: str.
        :param use_service_account: Use service account.
        :type use_service_account: bool.
        :param profile: Profile name for caching credentials
            (ignored for service account).
        :type profile: str.
        :param trash_only: Move files to trash instead of deleting.
        :type trash_only: bool.
        :param acknowledge_abuse: Acknowledging the risk and download file
            identified as abusive.
        :type acknowledge_abuse: bool
        :param http_timeout: Socket timeout in seconds for Drive requests
            and token refreshes when the filesystem signs in itself. None
            waits without a limit. A google_auth passed in keeps its own.
        :type http_timeout: float | None.
        :raises: GDriveAuthError, ValueError
        """
        super().__init__(**kwargs)
        self.path = path
        self.root, self.base = self.split_path(path)
        self._dirs = DirectoryCache(self.root, _KNOWN_FILES_LIMIT)
        self._mount_lock = threading.RLock()
        self._root_lock = threading.RLock()
        self._root_metadata: dict = {}
        self._creation_locks: WeakValueDictionary = WeakValueDictionary()
        self._item_cond = threading.Condition(self._dirs.lock)
        self._item_seq = 0
        self._item_scopes: dict[object, int] = {}
        self._item_busy: dict[tuple[str, str], int] = {}
        self._item_left: dict[tuple[str, str], tuple[int, str | None]] = {}
        self._move_targets: dict[str, _MoveTarget] = {}
        self._alias_ids: dict[str, str] = {}
        self._forget_new_ids()

        if not google_auth:
            if use_service_account:
                if not (client_json or client_json_file_path):
                    raise ValueError(
                        "A service account needs its key in client_json "
                        "or client_json_file_path"
                    )
            elif not (client_id and client_secret):
                raise ValueError(
                    "A user login needs client_id and client_secret. "
                    "client_json and client_json_file_path only hold "
                    "the saved token."
                )

            if use_service_account:
                google_auth = _service_auth(
                    client_json=client_json,
                    client_json_file_path=client_json_file_path,
                    client_user_email=client_user_email,
                    http_timeout=http_timeout,
                )
            else:
                google_auth = _client_auth(
                    client_id=client_id,
                    client_secret=client_secret,
                    client_json=client_json,
                    client_json_file_path=client_json_file_path,
                    profile=profile,
                    http_timeout=http_timeout,
                )

        self.client = GoogleDrive(google_auth)
        self._trash_only = trash_only
        self._acknowledge_abuse = acknowledge_abuse

    @classmethod
    def _get_kwargs_from_urls(cls, path):
        # A filesystem caches names relative to a single Drive root.
        root, _, _ = cls._strip_protocol(path).partition("/")
        return {} if root == "root" else {"path": root}

    @classmethod
    def _strip_protocol(cls, path):
        path = super()._strip_protocol(path)
        if isinstance(path, list):
            return path  # fsspec already applied this method to each item.
        if "//" in path:
            path = re.sub(r"/{2,}", "/", path)
        return f"root{path}" if not path or path.startswith("/") else path

    def split_path(self, path):
        root, _, base = self._strip_protocol(path).partition("/")
        return root, base

    def _split_mounted_path(self, path):
        root, base = self.split_path(path)
        if root != self.root:
            raise ValueError(
                f"Path {path!r} is outside Drive root {self.root!r}"
            )
        return root, base

    def _canonical_path(self, path):
        return posixpath.join(
            *self._split_mounted_path(os.fspath(path))
        ).rstrip("/")

    def _split_file_path(self, path):
        root, base = self._split_mounted_path(path)
        if not base:
            raise ValueError(
                "To create a Drive file, specify a folder ID and name"
            )
        parent, name = posixpath.split(base)
        return posixpath.join(root, parent), name

    def _resolver(self):
        resolver = _PathResolver(self)
        if self.base and not self._dirs.contains(
            self.base, resolver.generation
        ):
            with self._mount_lock:
                resolver.generation = self._dirs.generation
                resolver.mount = resolver.resolve(self.base)
                if not resolver.mount:
                    raise FileNotFoundError(
                        errno.ENOENT,
                        f"{os.strerror(errno.ENOENT)}; confirm it exists "
                        "and you can access it",
                        self.path,
                    )
        return resolver

    def invalidate_cache(self, path=None):
        base = self._split_mounted_path(path)[1] if path else ""
        self._invalidate_cache(path, base)

    def _invalidate_cache(self, path, base, *, refresh=False):
        super().invalidate_cache(path)
        with self._dirs.lock:
            if not base:
                self._root_metadata = {}
            if refresh:
                self._dirs.refresh(base)
            else:
                self._dirs.invalidate(base)

    def _forget_removed(self, item_id, path, *, is_folder, file=None):
        with self._dirs.lock:
            if file is not None:
                self._dirs.known_files.discard_item(file)
            if item_id == self.root:
                self.invalidate_cache(self.root)
            elif is_folder or item_id in self._dirs.parents:
                super().invalidate_cache(path)
                _, base = self._split_mounted_path(path)
                self._dirs.removed(item_id, base)

    @property
    def _list_params(self):
        params = {"corpora": "user"}
        if self.root == "appDataFolder":
            params["spaces"] = "appDataFolder"
        elif self.root != "root":
            metadata = self._get_root_metadata(missing_error=PermissionError)
            if "appDataFolder" in metadata.get("spaces", ()):
                params["spaces"] = "appDataFolder"
            elif metadata.get("driveId"):
                params.update(driveId=metadata["driveId"], corpora="drive")
        return params

    @_gdrive_retry_repeatable
    def _get_root_metadata(
        self,
        path=None,
        *,
        fresh=False,
        allow_trashed=False,
        fields="driveId,mimeType,trashed",
        missing_error=FileNotFoundError,
    ):
        """Return the root's metadata, treating a trashed root as missing.

        Drive answers 404 for a root that is gone or not shared, which raises
        missing_error.
        """
        cached = self._root_metadata
        if cached and not fresh:
            return cached
        with self._root_lock:
            cached = self._root_metadata
            if cached and not fresh:
                return cached
            item = self.client.CreateFile({"id": self.root})
            target = path or self.root
            try:
                with _translate_not_found(target):
                    item.FetchMetadata(f"{fields},spaces")
            except FileNotFoundError as exc:
                with self._dirs.lock:
                    if self._root_metadata is cached:
                        self.invalidate_cache(self.root)
                if missing_error is FileNotFoundError:
                    raise
                raise missing_error(
                    errno.EACCES, os.strerror(errno.EACCES), target
                ) from exc
            with self._dirs.lock:
                if self._root_metadata is cached:
                    if item.get("trashed"):
                        self.invalidate_cache(self.root)
                    else:
                        self._root_metadata = {
                            "spaces": item.get("spaces", ()),
                            "driveId": item.get("driveId"),
                            "mimeType": item.get("mimeType"),
                        }
            # A trashed folder still lists its children for a while.
            if item.get("trashed") and (
                not allow_trashed or item.get("mimeType") == FOLDER_MIME_TYPE
            ):
                raise FileNotFoundError(
                    errno.ENOENT, os.strerror(errno.ENOENT), target
                )
            return item.metadata

    def _query_children(
        self, parents, names=(), *, fields=_LIST_FIELDS, trashed=False
    ):
        parent_query = " or ".join(
            f"{_quote_query_value(p)} in parents" for p in parents
        )
        query = (
            f"({parent_query})"
            if trashed
            else f"({parent_query}) and trashed=false"
        )
        if names:
            terms = " or ".join(f"name={_quote_query_value(n)}" for n in names)
            query += f" and {terms}" if len(names) == 1 else f" and ({terms})"
        pages = _FileMetadataPages(
            self.client.auth,
            dict(self._list_params, q=query, pageSize=1000, fields=fields),
        )
        get_page = _gdrive_retry_repeatable(lambda: next(pages, None))
        for page in iter(get_page, None):
            if pages.metadata.get("incompleteSearch"):
                raise OSError(errno.EIO, "Incomplete Drive listing")
            yield from page

    def _match_children(self, listing, *, require_parent=False):
        match = _PathMatch([], searched=list(listing.folders))
        for item in self._list_children(
            listing, require_parent=require_parent
        ):
            if item.is_folder:
                match.folders.append(item.id)
            else:
                match.files.append(item)
        return match

    def _list_children(
        self, listing, *, require_parent=False, fields=_LIST_FIELDS
    ):
        # A later page or batch may report a new location for the same ID.
        rows = {}
        names = (listing.name,) if listing.name is not None else ()
        for batch in _batches(listing.folders, _MAX_QUERY_TERMS):
            # Reuse the queried parent string for all children in a large folder.
            batch_ids = {parent: parent for parent in batch}
            # Drive may report the canonical ID instead of the requested root alias.
            root_alias = (
                batch_ids.get(self.root)
                if self.root in _ROOT_ALIASES
                else None
            )
            unplaced = {}
            for item in self._query_children(batch, names, fields=fields):
                if names and item["name"] != listing.name:
                    continue  # Drive matches case-insensitively.
                file_id = item["id"]
                if len(batch) == 1:
                    parent = batch[0]
                else:
                    parents = item.get("parents", ())
                    parent = next(
                        (batch_ids[p] for p in parents if p in batch_ids),
                        root_alias if parents else None,
                    )
                if parent is None and require_parent:
                    unplaced[file_id] = item["name"]
                    continue
                unplaced.pop(file_id, None)
                rows[file_id] = _ListedChild.from_drive(parent, item)

            if unplaced:
                self._locate_children(batch, unplaced, rows, fields)
                if unplaced:
                    # Later observations supersede earlier pages, even if the
                    # item disappeared before its new parent could be found.
                    listing.complete = False
                    for file_id in unplaced:
                        rows.pop(file_id, None)

        listing.observe(rows.values())
        return rows.values()

    def _locate_children(self, parents, missing, rows, fields):
        """Place rows with hidden parent IDs using Drive's parent query."""
        size = 1
        while parents and missing:
            probe, parents = parents[:size], parents[size:]
            # Stop once the names no longer fit in a single Drive query.
            names = list(
                islice(_unique(missing.values()), _MAX_QUERY_TERMS + 1)
            )
            if len(names) > _MAX_QUERY_TERMS:
                names.clear()
            for item in self._query_children(probe, names, fields=fields):
                item_id = item["id"]
                if item_id not in missing:
                    continue
                if size > 1:
                    parents = probe
                    break
                del missing[item_id]
                rows[item_id] = _ListedChild.from_drive(probe[0], item)
            # For one remaining ID, narrow the search by halves. Only a
            # single-parent query can confirm where to place the item.
            size = (len(parents) + 1) // 2 if len(missing) == 1 else 1

    def _creation_lock(self, parent_id, name):
        key = (parent_id, name)
        with self._dirs.lock:
            lock = self._creation_locks.get(key)
            if lock is None:
                lock = self._creation_locks[key] = threading.RLock()
            return lock

    @contextmanager
    def _item_scope(self):
        token = object()
        with self._dirs.lock:
            seq = self._item_seq
            self._item_scopes[token] = seq
        try:
            yield seq
        finally:
            with self._dirs.lock:
                del self._item_scopes[token]
                if not self._item_scopes:
                    self._item_left.clear()
                elif len(self._item_left) > _KNOWN_FILES_LIMIT and seq < (
                    cutoff := next(iter(self._item_scopes.values()))
                ):
                    self._item_left = {
                        key: change
                        for key, change in self._item_left.items()
                        if change[0] > cutoff
                    }

    def _has_left(self, item_id, location, since_seq):
        """Parent renames leave the file ID and name unchanged."""
        parent, name = location
        key = (item_id, name)
        with self._dirs.lock:
            changed, arrived_at = self._item_left.get(key, (0, None))
            return key in self._item_busy or (
                changed > since_seq
                and (arrived_at is None or arrived_at != parent)
            )

    @contextmanager
    def _claim_item(
        self, item_id, location, since_seq, *, allow_reentrant=False
    ):
        """Serialize operations on one ID and name across all parent aliases."""
        key = (item_id, location[1])
        tid = threading.get_ident()
        acquired = False
        with self._item_cond:
            while (
                owner := self._item_busy.get(key)
            ) is not None and owner != tid:
                self._item_cond.wait()
            if owner == tid:
                claimed = allow_reentrant
            elif self._has_left(item_id, location, since_seq):
                claimed = False
            else:
                self._item_busy[key] = tid
                acquired = True
                claimed = True
        claim = _ItemClaim(claimed)
        try:
            yield claim
        finally:
            if acquired or claim.changed:
                with self._item_cond:
                    if acquired:
                        del self._item_busy[key]
                    if claim.changed:
                        self._item_seq += 1
                        self._item_left[key] = self._item_seq, claim.arrived_at
                    if acquired:
                        self._item_cond.notify_all()

    @contextmanager
    def _moving_to(self, path):
        with self._dirs.lock:
            move = self._move_targets.setdefault(path, _MoveTarget())
            move.active += 1
            if move.active > 1:
                move.overlapping = True
        try:
            yield move
        finally:
            with self._dirs.lock:
                move.active -= 1
                if not move.active:
                    del self._move_targets[path]

    @contextmanager
    def _writing_to(self, parent_id, base):
        with (
            self._creation_lock(parent_id, posixpath.basename(base)),
            self._moving_to(posixpath.join(self.root, base)) as move,
        ):
            try:
                yield
            finally:
                if move.overlapping:
                    self._dirs.known_files.require_lookup([parent_id], base)

    def _lookup_path(self, path, *, folders_only=False):
        if not path:
            return _PathMatch([self.root]), self._dirs.generation
        known_files = self._dirs.known_files
        revision = known_files.revision
        resolver = self._resolver()
        try:
            match = resolver.resolve(path, folders_only=folders_only)
        except ApiRequestError as exc:
            if not _is_not_found(exc):
                raise
            # Drive answers 404 for the children of a folder it has deleted.
            self._dirs.refresh(posixpath.dirname(path))
            raise FileNotFoundError(
                errno.ENOENT,
                os.strerror(errno.ENOENT),
                posixpath.join(self.root, path),
            ) from exc
        if not folders_only:
            known_files.found(path, match, resolver.generation, revision)
        return match, resolver.generation

    def _lookup_replacement(self, path):
        observed = self._dirs.known_files.removal_state
        match, generation = self._lookup_path(path)
        # A folder-cache hit or an overtaken listing did not refresh known files.
        if not match.searched or generation != observed[0]:
            return match, None
        return match, observed

    def _canonical_id(self, folder_id):
        """Return the ID that Drive reports as the parent for a root alias."""
        if folder_id not in _ROOT_ALIASES:
            return folder_id
        if folder_id not in self._alias_ids:
            item = self.client.CreateFile({"id": folder_id})
            _gdrive_retry_repeatable(item.FetchMetadata)(fields="id")
            self._alias_ids[folder_id] = item["id"]
        return self._alias_ids[folder_id]

    def _get_item_id(self, path, create=False):
        _, base = self._split_mounted_path(path)
        if create and base:
            match = self._resolver().directory(base, create=True)
            return _select_item_id(path, match.folders)
        if create and self.root not in _ROOT_ALIASES:
            # Drive accepts new files in a trashed folder.
            self._get_root_metadata(missing_error=PermissionError)
        match, _ = self._lookup_path(base)
        return _select_item_id(path, match.ids)

    def _lookup_item(self, path):
        item_id, mime_type, _ = self._lookup_listed_item(path)
        return item_id, mime_type

    def _lookup_listed_item(self, path):
        """Return the selected ID, MIME type and available listing metadata."""
        root, base = self._split_mounted_path(path)
        hint = _TRANSFER_ITEM.get()
        if hint is not None and hint[0] is self and hint[1] == path:
            # Consume once so callbacks invoked during transfer look up fresh.
            _TRANSFER_ITEM.set(None)
            item = hint[2]
            return item.id, item.mime_type, item
        if not base:
            if root in _ROOT_ALIASES:
                return root, FOLDER_MIME_TYPE, None
            metadata = self._get_root_metadata(path)
            return root, metadata.get("mimeType"), None
        match, _ = self._lookup_path(base)
        item_id = _select_item_id(path, match.ids)
        if item_id in match.folders:
            return item_id, FOLDER_MIME_TYPE, None
        item = next(item for item in match.files if item.id == item_id)
        return item_id, item.mime_type, item

    def _readable(
        self, path, *, allow_trashed=False, listed=None, need_size=False
    ):
        """Resolve the Drive item and the representation used by local reads."""
        _, base = self._split_mounted_path(path)
        if listed is not None or base or self.root in _ROOT_ALIASES:
            if listed is None:
                _, mime_type, listed = self._lookup_listed_item(path)
                if mime_type == FOLDER_MIME_TYPE:
                    raise IsADirectoryError(
                        errno.EISDIR, os.strerror(errno.EISDIR), path
                    )
            return _download_of(
                path,
                listed.id,
                listed.mime_type,
                listed.target_id,
                listed.target_mime_type,
                size=listed.size,
                checksum=listed.checksum,
            )
        # A filesystem opened at a file ID knows its type from the root.
        metadata = (
            self._get_root_metadata(
                path,
                allow_trashed=allow_trashed,
                fresh=True,
                fields=f"driveId,trashed,{_INFO_FIELDS}",
            )
            if need_size
            else self._get_root_metadata(path, allow_trashed=allow_trashed)
        )
        mime_type = metadata.get("mimeType")
        if mime_type == FOLDER_MIME_TYPE:
            raise IsADirectoryError(
                errno.EISDIR, os.strerror(errno.EISDIR), path
            )
        if mime_type != SHORTCUT_MIME_TYPE:
            return _download_of(
                path,
                self.root,
                mime_type,
                size=metadata.get("size") if need_size else None,
                checksum=metadata.get("md5Checksum") if need_size else None,
            )
        # Only a shortcut opened by its own ID needs a request for its target.
        root = self.client.CreateFile({"id": self.root})
        _gdrive_retry_repeatable(root.FetchMetadata)(fields=_SHORTCUT_FIELDS)
        target = root.get("shortcutDetails", {})
        return _download_of(
            path,
            self.root,
            mime_type,
            target.get("targetId"),
            target.get("targetMimeType"),
        )

    @contextmanager
    def _download_errors(self, download, discovered):
        try:
            yield
        except ApiRequestError as exc:
            reason = exc.GetField("reason")
            if download.shortcut and _is_not_found(exc):
                message = (
                    f"{download.path} is a shortcut to a file that is gone "
                    "or not shared with this account"
                )
            elif (
                download.export_type
                and exc.error.get("code") in (400, 403)
                and reason in _EXPORT_REFUSALS
            ):
                message = (
                    f"Drive cannot export {download.path} as "
                    f"{download.extension} ({reason})"
                )
                if (
                    discovered is not None
                    and discovered.refused_exports is not None
                ):
                    discovered.refused_exports.append(message)
            else:
                raise
            if discovered is None:
                raise FileNotDownloadableError(message) from exc
            logger.warning("Skipping %s: %s", download.path, message)
            raise _SkippedDownload from exc

    def _forget_new_ids(self):
        self._new_ids: dict[str, deque[str]] = {
            "files": deque(),
            "shortcuts": deque(),
        }
        self._new_ids_lock = threading.Lock()
        self._new_ids_pid = os.getpid()

    def _new_id(self, kind):
        """Take one of the IDs Drive generated for items created here."""
        if self._new_ids_pid != os.getpid():
            # A forked child must not use the IDs its parent holds.
            self._forget_new_ids()
        with self._new_ids_lock:
            ids = self._new_ids[kind]
            if not ids:
                space = self._list_params.get("spaces", "drive")
                ids.extend(
                    _gdrive_retry_repeatable(self.client._GenerateIds)(
                        _NEW_ID_BATCH, space, kind
                    )
                )
            return ids.popleft()

    def _gdrive_create_as(self, kind, send):
        """Create a file with send(new_id), using one ID for every attempt."""
        new_id = self._new_id(kind)

        @_gdrive_retry_repeatable
        def create():
            try:
                return send(new_id)
            except ApiRequestError as exc:
                if not _made_by_an_earlier_attempt(exc):
                    raise
                # An earlier attempt made the file and its answer was lost.
                item = self.client.CreateFile({"id": new_id})
                item.FetchMetadata()
                return item

        return create()

    def _gdrive_create(self, send):
        """Create a file with send(new_id) and return it.

        Drive refuses a second file with the same ID, so the create can be
        repeated when its answer is lost.
        """
        try:
            return self._gdrive_create_as("files", send)
        except ApiRequestError as exc:
            reason = exc.GetField("reason")
            if reason not in (_NO_GENERATED_ID, _ANOTHER_KIND_OF_ID):
                raise
        if reason == _ANOTHER_KIND_OF_ID:
            try:
                return self._gdrive_create_as("shortcuts", send)
            except ApiRequestError as exc:
                if exc.GetField("reason") != _ANOTHER_KIND_OF_ID:
                    raise
        # Without an ID of ours a repeat could make a second file, so only
        # an answer that says Drive did nothing is followed by another try.
        return _gdrive_retry(send, server_errors=False)(None)

    def _gdrive_create_dir(self, parent_id, name):
        def send(new_id):
            item = self.client.CreateFile(
                {
                    "name": name,
                    "parents": [parent_id],
                    "mimeType": FOLDER_MIME_TYPE,
                }
            )
            item._Upload(None, None, new_id)
            return item

        return self._gdrive_create(send)

    def mkdir(self, path, create_parents=True, **kwargs):
        self._mkdir(path, create_parents, exist_ok=False)

    def makedirs(self, path, exist_ok=False):
        self._mkdir(path, create_parents=True, exist_ok=exist_ok)

    def _mkdir(self, path, create_parents, exist_ok):
        root, base = self._split_mounted_path(path)
        cached = base and self._dirs.has_directory(base, self.base)
        if not cached and root not in _ROOT_ALIASES:
            # Check the mount itself on request. For children, reuse its
            # metadata just as uploads do, avoiding a GET per directory.
            metadata = self._get_root_metadata(root, fresh=not base)
            if metadata.get("mimeType") != FOLDER_MIME_TYPE:
                if base:
                    raise NotADirectoryError(
                        errno.ENOTDIR, os.strerror(errno.ENOTDIR), root
                    )
                raise FileExistsError(
                    errno.EEXIST, os.strerror(errno.EEXIST), path
                )
        if not base or cached:
            if not exist_ok:
                raise FileExistsError(
                    errno.EEXIST, os.strerror(errno.EEXIST), path
                )
            return

        resolver = self._resolver()
        parent, name = posixpath.split(base)
        parent_match = resolver.directory(parent, create=create_parents)
        leaf, created = resolver.child(
            parent_match.folders, base, name, folders_only=True, create=True
        )
        if not leaf.folders or (not exist_ok and not created):
            raise FileExistsError(
                errno.EEXIST, os.strerror(errno.EEXIST), path
            )

    def exists(self, path, refresh=False, **kwargs):
        root, base = self._split_mounted_path(path)
        if refresh:
            self._invalidate_cache(path, base, refresh=True)
        elif base and self._dirs.has_directory(
            base, self.base, folders_only=False
        ):
            return True
        try:
            if not base and root not in _ROOT_ALIASES:
                self.info(path, **kwargs)
            else:
                with _translate_not_found(path):
                    self._get_item_id(path)
        except FileNotFoundError:
            return False
        else:
            return True

    def info(self, path, refresh=False, **kwargs):
        bucket, base = self._split_mounted_path(path)
        if refresh:
            self._invalidate_cache(path, base, refresh=True)
        if not base and bucket not in _ROOT_ALIASES:
            gdrive_file = self._get_root_metadata(
                path,
                fresh=True,
                fields=f"driveId,trashed,{_INFO_FIELDS}",
            )
        elif base:
            # The name lookup already returns everything info() reports.
            with _translate_not_found(path):
                match, _ = self._lookup_path(base)
            item_id = _select_item_id(path, match.ids)
            name = posixpath.join(bucket, base).rstrip("/")
            if item_id in match.folders:
                return _directory_entry(name + "/")
            item = next(item for item in match.files if item.id == item_id)
            return item.entry(name)
        else:
            with _translate_not_found(path):
                gdrive_file = self.client.CreateFile({"id": bucket})
                _gdrive_retry_repeatable(gdrive_file.FetchMetadata)(
                    fields=_INFO_FIELDS
                )

        return _file_entry(bucket, gdrive_file)

    def ls(self, path, detail=False, refresh=False, **kwargs):
        bucket, base = self._split_mounted_path(path)
        if refresh:
            self._invalidate_cache(path, base, refresh=True)

        root_path = posixpath.join(bucket, base)
        if not base and bucket not in _ROOT_ALIASES:
            cached = self._root_metadata
            if not cached or cached.get("mimeType") != FOLDER_MIME_TYPE:
                root = self._get_root_metadata(
                    path,
                    fresh=True,
                    fields=f"driveId,trashed,{_INFO_FIELDS}",
                    missing_error=PermissionError,
                )
                if root["mimeType"] != FOLDER_MIME_TYPE:
                    return [_file_entry(bucket, root, detail)]

        match, generation = self._lookup_path(base, folders_only=True)
        if not match.folders and match.files:
            file = min(match.files, key=attrgetter("id"))
            return [file.entry(root_path, detail)]
        dir_ids = match.folders
        if not dir_ids:
            raise FileNotFoundError(
                errno.ENOENT, os.strerror(errno.ENOENT), path
            )

        fields = _LIST_FIELDS if detail else _NAME_FIELDS
        if len(dir_ids) == 1:
            with self._dirs.listing(generation, dir_ids) as listing:
                return self._ls_folder(
                    listing, dir_ids[0], root_path, fields, detail
                )

        with self._dirs.listing(generation, dir_ids) as listing:
            children = list(self._list_children(listing, fields=fields))
        contents = []
        for child in _drain(children):
            name = posixpath.join(root_path, child.name)
            if child.is_folder:
                name = name.rstrip("/") + "/"
            contents.append(child.entry(name, detail))
        return contents

    def _ls_folder(self, listing, parent, path, fields, detail):
        """Build results as pages arrive. Only folders need cache metadata."""
        entries = []
        folders = {}
        for item in self._query_children([parent], fields=fields):
            name = posixpath.join(path, item["name"])
            entries.append(_file_entry(name, item, detail))
            if item["mimeType"] == FOLDER_MIME_TYPE:
                folders[item["id"]] = _ListedChild.from_drive(parent, item)
            elif folders:
                folders.pop(item["id"], None)

        listing.observe(folders.values())
        if folders and listing.complete:
            names = {
                posixpath.join(path, name): name
                for name in listing.folders[parent]
            }
            for entry in entries:
                file_path = entry["name"] if detail else entry
                if file_path in names:
                    listing.files.add((parent, names[file_path]))
        return entries

    def _walk_folders(
        self,
        start,
        start_ids,
        generation,
        maxdepth,
        fields,
        *,
        download_ancestors=(),
    ):
        frontier = dict.fromkeys(start_ids, start)
        to_list = self._dirs.warm_parents(frontier, maxdepth, generation)
        depth = 0
        children: dict[str, list[_ListedChild]] = {}
        visited: set[str] = set()
        while frontier:
            depth += 1
            complete = True
            if to_list:
                with self._dirs.listing(generation, to_list) as listing:
                    children.update((parent, []) for parent in to_list)
                    for item in self._list_children(
                        listing, require_parent=True, fields=fields
                    ):
                        children[item.parent].append(item)
                generation = listing.generation
                complete = listing.complete

            # Several physical folders can have the same display path.
            by_path: dict[str, list[_ListedChild]] = {}
            for parent, parent_path in frontier.items():
                if parent_path in by_path:
                    by_path[parent_path].extend(children.pop(parent))
                else:
                    by_path[parent_path] = children.pop(parent)
            if download_ancestors:
                for parent_path, siblings in by_path.items():
                    visible = []
                    for item in siblings:
                        if item.is_folder and item.id in download_ancestors:
                            logger.warning(
                                "Skipping %s: folder is already an ancestor",
                                posixpath.join(parent_path, item.name),
                            )
                        else:
                            visible.append(item)
                    by_path[parent_path] = visible
            if depth == maxdepth:
                for parent_path, siblings in by_path.items():
                    yield parent_path, siblings, complete
                return

            visited.update(frontier)
            following = {}
            for parent_path, siblings in by_path.items():
                for item in siblings:
                    if item.is_folder and item.id not in visited:
                        following[item.id] = posixpath.join(
                            parent_path, item.name
                        )
                yield parent_path, siblings, complete
            frontier = following
            to_list = {
                item_id: None
                for item_id in frontier
                if item_id not in children
            }

    def _uses_default(self, name):
        method = getattr(self, name)
        return name not in vars(self) and getattr(
            method, "__func__", None
        ) is getattr(GDriveFileSystem, name)

    def expand_path(
        self,
        path,
        recursive=False,
        maxdepth=None,
        assume_literal=False,
        **kwargs,
    ):
        if maxdepth is not None and maxdepth < 1:
            raise ValueError("maxdepth must be at least 1")
        paths = [path] if isinstance(path, (str, os.PathLike)) else list(path)
        out = set()
        for item in paths:
            raw = os.fspath(item)
            depth = maxdepth
            if not assume_literal and has_magic(raw):
                # fsspec would strip the slash that limits a glob to folders.
                found = self.glob(raw, maxdepth=maxdepth, **kwargs)
                out.update(found)
                if maxdepth == 1:
                    continue
                if maxdepth is not None:
                    depth -= 1
            else:
                found = [raw]
            try:
                out.update(
                    super().expand_path(
                        found, recursive, depth, assume_literal=True, **kwargs
                    )
                )
            except FileNotFoundError as exc:
                # fsspec sets no errno when an operand matched nothing.
                if exc.errno:
                    raise
        if not out:
            raise FileNotFoundError(paths)
        return sorted(out)

    def glob(self, path, maxdepth=None, **kwargs):
        path = os.fspath(path)
        if (
            not kwargs.get("detail")
            and has_magic(path)
            and self._uses_default("find")
        ):
            # fsspec's path-only glob asks find(detail=True) to identify dirs.
            kwargs["_glob_types_only"] = True
        return super().glob(path, maxdepth=maxdepth, **kwargs)

    def find(
        self, path, maxdepth=None, withdirs=False, detail=False, **kwargs
    ):
        return self._find(
            path,
            maxdepth,
            withdirs,
            detail,
            glob_types_only=kwargs.get("_glob_types_only", False),
            call=kwargs.get("_get_call"),
            refresh=kwargs.get("refresh", False),
        )

    def _find(
        self,
        path,
        maxdepth,
        withdirs,
        detail,
        *,
        directory_suffix="",
        call=None,
        glob_types_only=False,
        refresh=False,
    ):
        # PyDrive2 1.x took detail as the second argument, and True is 1.
        if isinstance(maxdepth, bool):
            raise TypeError(
                "find() takes maxdepth as its second argument. "
                f"Pass detail by keyword: find(path, detail={maxdepth})."
            )
        root, base = self._split_mounted_path(path)
        if maxdepth is not None and maxdepth < 1:
            raise ValueError("maxdepth must be at least 1")
        active = _CAPTURED_LISTING.get()
        listed = (
            active[1] if active is not None and active[0] is self else None
        )
        start = posixpath.join(root, base).rstrip("/")
        if call is not None and not call.recursive:
            call = None
        if call and start in call.linked_dirs:
            match = _PathMatch(list(call.linked_dirs[start]))
            generation = None
        elif call and start in call.linked_files:
            item = call.linked_files[start]
            return {start: item.entry(start)} if detail else [start]
        else:
            if refresh:
                self._invalidate_cache(path, base, refresh=True)
            resolver = self._resolver()
            try:
                last, match = resolver._walk(
                    base,
                    folders_only=not (
                        (withdirs and detail) or directory_suffix
                    ),
                )
                if last != base:
                    match = (
                        call.resolve_link_child(self, root, base, last, match)
                        if call
                        else _PathMatch([])
                    )
            except FileNotFoundError:
                return {} if detail else []
            if listed is not None and listed.removal and not resolver.complete:
                listed.invalidate()
            generation = resolver.generation
        check_empty_root = False
        if (
            not base
            and root not in _ROOT_ALIASES
            and not (call and start in call.linked_dirs)
        ):
            if self._root_metadata.get("mimeType") == FOLDER_MIME_TYPE:
                check_empty_root = withdirs
            else:
                try:
                    if call:
                        metadata = self._get_root_metadata(
                            start,
                            fresh=True,
                            fields=f"driveId,trashed,{_INFO_FIELDS},{_SHORTCUT_FIELDS}",
                        )
                        entry = _file_entry(start, metadata)
                    else:
                        entry = self.info(start)
                except FileNotFoundError:
                    return {} if detail else []
                if entry["type"] == "file":
                    if (
                        not call
                        or metadata.get("mimeType") != SHORTCUT_MIME_TYPE
                    ):
                        return {start: entry} if detail else [start]
                    item = _ListedChild.from_drive(
                        None, dict(metadata, id=root, name=root)
                    )
                    match = _PathMatch([], [item])
        file = min(match.files, key=attrgetter("id"), default=None)
        if not match.folders:
            if file is None:
                return {} if detail else []
            if call and file.folder_target:
                if not call.link_folder(
                    self, start, file.folder_target, frozenset()
                ):
                    return {} if detail else []
                match.folders = [file.folder_target]
                file = None
            else:
                if listed is not None:
                    for item in match.files:
                        listed.record(start, item)
                return {start: file.entry(start)} if detail else [start]

        if call:
            call.real_dirs.add(start)
        if listed is not None and listed.recursive:
            start_dir = {
                "id": min(match.folders),
                "name": start,
                "mimeType": FOLDER_MIME_TYPE,
            }
            listed.record(start, _ListedChild.from_drive(None, start_dir))
        # Only fsspec consumes this mapping. It sorts the paths itself.
        glob_types: dict[str, dict] | None = (
            {} if detail and glob_types_only else None
        )
        file_type = {"type": "file"}
        dir_type = {"type": "directory"}
        prefer_dirs = bool(call) or (listed is not None and listed.recursive)
        contents = []
        if withdirs:
            name = start + directory_suffix
            entry = _directory_entry(name) if detail else name
            if (
                not prefer_dirs
                and not directory_suffix
                and detail
                and file is not None
                and file.id < min(match.folders)
            ):
                entry = file.entry(start)
            if glob_types is None:
                contents.append(entry)
            else:
                glob_types[start] = entry
        if directory_suffix and file is not None:
            contents.append(file.entry(start))
        fields = (
            _LIST_FIELDS
            if call
            or (detail and glob_types is None)
            or (listed is not None and listed.download)
            else _NAME_FIELDS
        )
        walk = (
            call.walk(self, start, match.folders, generation, maxdepth, fields)
            if call
            else self._walk_folders(
                start, match.folders, generation, maxdepth, fields
            )
        )
        # A folder's Drive ID identifies it even when display paths collide.
        unreachable: set[str] = set()
        for parent, children, complete in walk:
            if listed is not None and listed.use_file_ids and not complete:
                # The cache distrusts this listing, so lookups decide.
                listed.invalidate()
            if prefer_dirs and not call:
                folders = {item.name for item in children if item.is_folder}
                children[:] = [
                    item
                    for item in children
                    if item.is_folder or item.name not in folders
                ]
            if children:
                check_empty_root = False
            preferred = (
                _preferred_ids(children, withdirs and not directory_suffix)
                if detail
                else {}
            )
            for item in _drain(children):
                if item.is_folder and not withdirs and listed is None:
                    continue
                name = posixpath.join(parent, item.name)
                if listed is not None:
                    if (
                        bool(item.name)
                        and "/" not in item.name
                        and item.parent not in unreachable
                    ):
                        listed.record(name, item)
                    elif item.is_folder:
                        unreachable.add(item.id)
                    if item.is_folder and not withdirs:
                        continue
                key = item.name
                if item.is_folder and directory_suffix:
                    key += directory_suffix
                    name += directory_suffix
                if preferred and item.id != preferred.get(key, item.id):
                    continue
                if glob_types is None:
                    contents.append(item.entry(name, detail))
                else:
                    glob_types[name] = (
                        dir_type if item.is_folder else file_type
                    )

        if check_empty_root:
            try:
                self.info(path)
            except FileNotFoundError:
                return {} if detail else []

        if glob_types is not None:
            return glob_types
        if detail:
            contents.sort(key=lambda entry: entry["name"])
            return {entry["name"]: entry for entry in _drain(contents)}
        contents.sort()
        # Deduplicate after sorting; the walk above still records every Drive ID
        # in the captured listing and directory cache without a per-folder sort.
        return [name for name, _ in groupby(contents)]

    @staticmethod
    def _single_listing(source, recursive):
        # A recursive literal or a non-recursive glob uses one listing.
        return isinstance(source, str) and bool(recursive) != has_magic(source)

    def _plan_transfer(
        self, source, recursive, maxdepth, *, download, **kwargs
    ):
        single_listing = self._single_listing(source, recursive)
        if download and not single_listing:
            return None
        listed = _ListedItems(
            download=download,
            recursive=bool(recursive),
            use_file_ids=single_listing,
        )
        with self._capturing_listing(listed):
            paths = self.expand_path(
                source, recursive=recursive, maxdepth=maxdepth, **kwargs
            )

        if not recursive:
            listed.ids = {p: listed.ids[p] for p in paths if p in listed.ids}
        if isinstance(source, str) and (not recursive or maxdepth is not None):
            use_listed = self._uses_default("isdir") and self._uses_default(
                "info"
            )

            def isdir(path):
                known = listed.lookup(path) if use_listed else None
                return self.isdir(path) if known is None else known.is_folder

            paths = [p for p in paths if not trailing_sep(p) and not isdir(p)]
        return paths, listed

    def _transfer_destinations(
        self, source, sources, destination, *, dest_is_dir
    ):
        if not isinstance(source, str):
            return other_paths(sources, destination, flatten=True)
        if has_magic(source):
            return other_paths(sources, destination, exists=len(sources) == 1)
        exists = dest_is_dir and not trailing_sep(source)
        folder = self._canonical_path(source)
        if isinstance(destination, str) and all(
            path.startswith(folder + "/") for path in sources
        ):
            # maxdepth filters the folder out, but names are relative to it.
            sources = [folder, *sources]
            return other_paths(sources, destination, exists=exists)[1:]
        return other_paths(sources, destination, exists=exists)

    @contextmanager
    def _capturing_listing(self, listed):
        if listed is None:
            yield
            return
        token = _CAPTURED_LISTING.set((self, listed))
        try:
            yield
        finally:
            _CAPTURED_LISTING.reset(token)

    @contextmanager
    def _using_listed_item(self, path, item):
        if item is None:
            yield
            return
        token = _TRANSFER_ITEM.set((self, path, item))
        try:
            yield
        finally:
            _TRANSFER_ITEM.reset(token)

    def _get_with_call(
        self,
        rpath,
        lpath,
        recursive,
        callback,
        maxdepth,
        call,
        **kwargs,
    ):
        rpath = stringify_path(rpath)
        plan = self._plan_transfer(
            rpath, recursive, maxdepth, download=True, _get_call=call, **kwargs
        )
        if plan is None:
            fallback = (
                _RecursiveDownload(self, call).get
                if recursive
                else super().get
            )
            return fallback(
                rpath,
                lpath,
                recursive=recursive,
                callback=callback,
                maxdepth=maxdepth,
                _get_call=call,
                **kwargs,
            )
        rpaths, listed = plan
        if not rpaths:
            return None
        if isinstance(lpath, (str, os.PathLike)):
            lpath = make_path_posix(os.fspath(lpath))
        dest_is_dir = isinstance(lpath, str) and (
            trailing_sep(lpath) or LocalFileSystem().isdir(lpath)
        )
        lpaths = self._transfer_destinations(
            rpath, rpaths, lpath, dest_is_dir=dest_is_dir
        )
        if isinstance(lpath, str):
            check_contained(lpath, lpaths)
        callback.set_size(len(lpaths))
        for dst, src in callback.wrap(zip(lpaths, rpaths)):
            with (
                callback.branched(src, dst) as child,
                self._using_listed_item(
                    src,
                    None if src in call.linked_files else listed.lookup(src),
                ),
            ):
                self.get_file(
                    src, dst, callback=child, _get_call=call, **kwargs
                )

        return None

    def copy(
        self,
        path1,
        path2,
        recursive=False,
        maxdepth=None,
        on_error=None,
        callback=DEFAULT_CALLBACK,
        **kwargs,
    ):
        if callback is None:
            callback = DEFAULT_CALLBACK
        path1 = stringify_path(path1)
        path2 = stringify_path(path2)
        paired = isinstance(path1, list) and isinstance(path2, list)
        custom_copy = (
            getattr(super().copy, "__func__", None) is not _ABSTRACT_COPY
        )
        if custom_copy and (
            paired
            or (not recursive and not self._single_listing(path1, recursive))
        ):
            if callback is not DEFAULT_CALLBACK:
                kwargs["callback"] = callback
            with _fallback_copy_progress(
                self, callback, empty_list=paired and not (path1 and path2)
            ):
                return super().copy(
                    path1,
                    path2,
                    recursive=recursive,
                    maxdepth=maxdepth,
                    on_error=on_error,
                    **kwargs,
                )
        if on_error is None:
            on_error = "ignore" if recursive else "raise"
        if paired:
            listed = None
            size = min(len(path1), len(path2))
            pairs = zip(path1, path2)
        else:
            paths1, listed = self._plan_transfer(
                path1, recursive, maxdepth, download=False, **kwargs
            )
            if not paths1:
                return None
            dest_is_dir = isinstance(path2, str) and (
                trailing_sep(path2) or self.isdir(path2)
            )
            paths2 = self._transfer_destinations(
                path1, paths1, path2, dest_is_dir=dest_is_dir
            )
            size = len(paths2)
            pairs = zip(paths1, paths2, strict=True)
        callback.set_size(size)
        for p1, p2 in callback.wrap(pairs):
            try:
                item = (
                    listed.lookup(self._canonical_path(p1)) if listed else None
                )
                with self._using_listed_item(p1, item):
                    self.cp_file(p1, p2, **kwargs)
            except FileNotFoundError:
                if on_error == "raise":
                    raise
        return None

    def _write_target(self, parents, candidates, parent_base, name):
        known_files = self._dirs.known_files
        known = known_files.get(candidates, name)
        if known is None or not known.needs_lookup:
            return known, self._dirs.first_child_folder(parents, name)

        # Overlapping moves can finish in a different order on Drive.
        revision = known_files.revision
        with self._dirs.listing(
            self._dirs.generation, parents, name=name
        ) as listing:
            match = self._match_children(listing, require_parent=True)
        path = posixpath.join(parent_base, name)
        known_files.found(path, match, listing.generation, revision)
        file = min(
            (item for item in match.files if item.parent in candidates),
            key=attrgetter("id"),
            default=None,
        )
        known = (
            KnownFile(file.id, file.mime_type, file.parent)
            if file is not None
            else None
        )
        return known, min(match.folders, default=None)

    def upload_fobj(self, stream, rpath, callback=None, **kwargs):
        """Write a file, replacing one this filesystem knows at the path."""
        parent, name = self._split_file_path(rpath)
        _, parent_base = self._split_mounted_path(parent)
        parents = (
            self._resolver().directory(parent_base, create=True).folders
            if parent_base
            else [self._get_item_id(parent, create=True)]
        )
        parent_id = min(parents)
        if callback:
            stream = _ReadProgress(stream, callback.relative_update)
        # Threads of this filesystem that write the same path take turns.
        base = posixpath.join(parent_base, name)
        with self._writing_to(parent_id, base):
            candidates = list(parents)
            with _unwrap_not_retried():
                while True:
                    known, folder = self._write_target(
                        parents, candidates, parent_base, name
                    )
                    if folder is not None and (
                        known is None or folder < known.id
                    ):
                        raise IsADirectoryError(
                            errno.EISDIR, os.strerror(errno.EISDIR), rpath
                        )
                    if known is None:
                        break
                    item = self._gdrive_replace_known(
                        rpath, name, known, stream
                    )
                    if item is not None:
                        return item
                    candidates.remove(known.parent)
                item = self._gdrive_upload_fobj(name, parent_id, stream)
            self._dirs.file_added(parent_id, name, parent_path=parent_base)
            if parent_id in _ROOT_ALIASES and item.get("parents"):
                self._alias_ids.setdefault(parent_id, item["parents"][0])
            self._dirs.known_files.add(
                parent_id,
                base,
                item["id"],
                item.get("mimeType"),
            )
            return item

    def _gdrive_replace_known(self, path, name, known, stream):
        """Replace a known file's content, or return None if it has left."""
        file_id, mime_type, parent = known
        _check_replaceable(path, mime_type)

        metadata = {"id": file_id}
        if mime_type:
            # Drive would otherwise set the type from the uploaded content.
            metadata["mimeType"] = mime_type

        def send():
            item = self.client.CreateFile(metadata)
            item.content = stream
            item.Upload()
            return item

        try:
            # Sending the same content to the same file again changes nothing.
            item = _gdrive_retry_repeatable(send)()
        except ApiRequestError as exc:
            if exc.error.get("code") == 403 and (
                exc.GetField("reason")
                in {"insufficientFilePermissions", "forbidden"}
                or exc.GetField("location") == "file.permissions"
            ):
                raise PermissionError(
                    errno.EACCES, os.strerror(errno.EACCES), path
                ) from exc
            if not _is_not_found(exc):
                raise
            item = None
        if (
            item is not None
            and not item.get("trashed")
            and item.get("name") == name
            and self._canonical_id(parent) in item.get("parents", ())
        ):
            return item
        # Another client deleted, trashed, moved or renamed the file.
        gone_at_every_parent = (
            item is None or item.get("trashed") or item.get("name") != name
        )
        self._dirs.known_files.discard(
            parent, name, aliases_of=file_id if gone_at_every_parent else None
        )
        return None

    def put_file(self, lpath, rpath, callback=None, **kwargs):
        if os.path.isdir(lpath):
            self.makedirs(rpath, exist_ok=True)
            return
        if callback:
            callback.set_size(os.path.getsize(lpath))
        with open(lpath, "rb") as stream:
            self.upload_fobj(stream, rpath, callback=callback)

    def _gdrive_upload_fobj(self, name, parent_id, stream):
        def send(new_id):
            item = self.client.CreateFile(
                {"name": name, "parents": [parent_id]}
            )
            item.content = stream
            item._Upload(None, None, new_id)
            return item

        return self._gdrive_create(send)

    def cp_file(self, path1, path2, **kwargs):
        """Copy a file on Drive, replacing a file this filesystem knows there."""
        before_copy = _FALLBACK_COPY_PROGRESS.get()
        if before_copy is not None:
            before_copy(self, kwargs.get("callback"))
        _, base = self._split_mounted_path(path2)
        source_id, mime_type = self._lookup_item(path1)
        if mime_type == FOLDER_MIME_TYPE:
            self.makedirs(path2, exist_ok=True)
            return
        if self._split_mounted_path(path1)[1] == base:
            return
        parent, name = self._split_file_path(path2)
        _, parent_base = self._split_mounted_path(parent)
        parents = (
            self._resolver().directory(parent_base, create=True).folders
            if parent_base
            else [self._get_item_id(parent, create=True)]
        )
        parent_id = min(parents)
        with (
            self._writing_to(parent_id, base),
            self._item_scope() as replace_seq,
        ):
            replaced = None
            match = _PathMatch([])
            observed = self._dirs.known_files.removal_state
            if self._dirs.known_files.get(parents, name) is not None:
                # Look again, so only a file still at the path is removed.
                match, observed = self._lookup_replacement(base)
                if not match.folders and parent_id in match.searched:
                    replaced = min(
                        match.files, key=attrgetter("id"), default=None
                    )
            if replaced is not None:
                if replaced.id == source_id:
                    return
                _check_replaceable(path2, replaced.mime_type)
            try:
                item = self._gdrive_copy_file(source_id, parent_id, name)
            except ApiRequestError as exc:
                # A missing destination folder is also a 404 on the copy.
                if _is_not_found(exc):
                    source = self.client.CreateFile({"id": source_id})
                    with _translate_not_found(path1, cause=exc):
                        _gdrive_retry_repeatable(source.FetchMetadata)(
                            fields="id"
                        )
                raise
            self._dirs.file_added(parent_id, name, parent_path=parent_base)
            try:
                if replaced is not None:
                    observed = self._remove_replaced(
                        base,
                        replaced,
                        item["id"],
                        match,
                        observed,
                        replace_seq=replace_seq,
                    )
            finally:
                with self._dirs.lock:
                    if self._has_left(
                        item["id"], (parent_id, name), replace_seq
                    ):
                        self._dirs.known_files.require_lookup(parents, base)
                    else:
                        # Failed cleanup can leave the copy beside the old file.
                        self._dirs.known_files.add_replacement(
                            parent_id,
                            base,
                            item["id"],
                            item.get("mimeType"),
                            parents,
                            observed,
                        )

    def _remove_replaced(
        self,
        path,
        replaced,
        replacement_id,
        match,
        observed,
        *,
        replace_seq,
    ):
        """Best-effort removal after the replacement is already at the path."""
        location = (replaced.parent, replaced.name)
        with self._claim_item(replaced.id, location, replace_seq) as claim:
            if not claim.claimed:
                self._dirs.known_files.require_lookup(match.searched, path)
                return None
            try:
                self._gdrive_delete_file(
                    replaced.id, posixpath.join(self.root, path)
                )
            except (
                OSError,
                HTTPException,
                HttpLib2Error,
                TransportError,
                AuthError,
            ) as error:
                if not _is_not_found(error):
                    if isinstance(error, ApiRequestError):
                        reason = error.GetField("reason") or (
                            error.error.get("message", "")
                        )
                        detail = (
                            f"HTTP {error.error['code']} {reason}".rstrip()
                        )
                    else:
                        detail = str(error)
                    logger.warning(
                        "Replacement at %r succeeded (replacement ID %s). "
                        "Could not confirm removal of old ID %s: %s",
                        posixpath.join(self.root, path),
                        replacement_id,
                        replaced.id,
                        detail,
                    )
                    if replaced.id < replacement_id:
                        self._dirs.known_files.require_lookup(
                            match.searched, path
                        )
                    return observed
            claim.changed = True
            with self._dirs.lock:
                known = self._dirs.known_files
                current = known.discard_item(replaced, observed=observed)
                survivors = [
                    item for item in match.files if item.id != replaced.id
                ]
                # An interrupted lookup cannot tell us which lower IDs survived.
                if any(
                    item.parent is None
                    or (current is None and item.id < replacement_id)
                    for item in survivors
                ):
                    known.require_lookup(match.searched, path)
                elif current is not None:
                    for item in survivors:
                        known.add(item.parent, path, item.id, item.mime_type)
                return current

    def _gdrive_copy_file(self, source_id, parent_id, name):
        source = self.client.CreateFile({"id": source_id})
        return self._gdrive_create(
            lambda new_id: source._Copy(
                {"id": parent_id}, name, {"fields": "id,mimeType"}, new_id
            )
        )

    def mv(self, path1, path2, recursive=False, maxdepth=None, **kwargs):
        # The third argument used to be maxdepth.
        if maxdepth is not None or not isinstance(recursive, bool):
            raise NotImplementedError("Max depth move is not supported")

        directory_target = trailing_sep(os.fspath(path2))
        path1 = self._canonical_path(path1)
        path2 = self._canonical_path(path2)
        _, source = self._split_mounted_path(path1)
        _, target = self._split_mounted_path(path2)
        if not source:
            metadata = self._refuse_drive_root(path1, action="move")
            is_directory = metadata.get("mimeType") == FOLDER_MIME_TYPE
            if path1 == path2 and (is_directory or not directory_target):
                return
            if not is_directory:
                raise NotADirectoryError(
                    errno.ENOTDIR, os.strerror(errno.ENOTDIR), path1
                )
            raise OSError(
                errno.EINVAL,
                "Cannot move a folder into one of its descendants",
                path2,
            )
        if path1 == path2:
            is_directory = self.info(path1)["type"] == "directory"
            if directory_target and not is_directory:
                raise NotADirectoryError(
                    errno.ENOTDIR, os.strerror(errno.ENOTDIR), path2
                )
            return
        if not target:
            if self.root not in _ROOT_ALIASES:
                metadata = self._get_root_metadata(path2, fresh=True)
                if metadata.get("mimeType") != FOLDER_MIME_TYPE:
                    raise NotADirectoryError(
                        errno.ENOTDIR, os.strerror(errno.ENOTDIR), path2
                    )
            known_directory = True
        else:
            known_directory = self._dirs.has_directory(target, self.base)
        if not known_directory:
            with (
                self._moving_to(path2) as move,
                self._item_scope() as replace_seq,
            ):
                match, observed = self._lookup_replacement(target)
                if not match.folders:
                    if directory_target and match.files:
                        raise NotADirectoryError(
                            errno.ENOTDIR, os.strerror(errno.ENOTDIR), path2
                        )
                    self._move(
                        path1,
                        path2,
                        move,
                        match,
                        observed,
                        replace_seq=replace_seq,
                        directory_target=directory_target,
                    )
                    return
        destination = posixpath.join(path2, posixpath.basename(path1))
        with (
            self._moving_to(destination) as move,
            self._item_scope() as replace_seq,
        ):
            self._move(path1, destination, move, replace_seq=replace_seq)

    def _move(
        self,
        path1,
        dst_path,
        move,
        target_match=None,
        observed=None,
        *,
        replace_seq,
        directory_target=False,
    ):
        src_name = posixpath.basename(path1)
        src_parent = self._parent(path1)
        dst_parent = self._parent(dst_path)
        dst_name = posixpath.basename(dst_path)
        _, source = self._split_mounted_path(path1)
        _, destination = self._split_mounted_path(dst_path)
        _, parent_path = self._split_mounted_path(dst_parent)
        while True:
            with self._dirs.lock:
                source_seq = self._item_seq
            match, generation = self._lookup_path(source)
            file1_id = _select_item_id(path1, match.ids)
            is_folder = file1_id in match.folders
            if directory_target and not is_folder:
                raise NotADirectoryError(
                    errno.ENOTDIR, os.strerror(errno.ENOTDIR), dst_path
                )
            if is_folder and dst_path.startswith(path1 + "/"):
                raise OSError(
                    errno.EINVAL,
                    "Cannot move a folder into one of its descendants",
                    dst_path,
                )
            if target_match is None:
                if source == destination:
                    return
                if replace_seq is None:
                    replace_seq = source_seq
                target_match, observed = self._lookup_replacement(destination)
            replaced = min(
                target_match.files, key=attrgetter("id"), default=None
            )
            if file1_id in target_match.folders or (
                replaced is not None and replaced.id == file1_id
            ):
                return
            # Moving a different ID over the file can leave it hidden
            # behind a same-name folder, even if the old file sorted first.
            if target_match.folders:
                code = errno.EEXIST if is_folder else errno.EISDIR
                raise OSError(code, os.strerror(code), dst_path)
            if replaced is not None:
                if is_folder:
                    raise NotADirectoryError(
                        errno.ENOTDIR, os.strerror(errno.ENOTDIR), dst_path
                    )
                _check_replaceable(dst_path, replaced.mime_type)
            file1 = self.client.CreateFile({"id": file1_id})
            file = next(
                (item for item in match.files if item.id == file1_id), None
            )

            destination_parent: str | None = None
            if src_parent != dst_parent:
                parent_match, _ = self._lookup_path(
                    parent_path, folders_only=True
                )
                if parent_match.files and not parent_match.folders:
                    raise NotADirectoryError(
                        errno.ENOTDIR,
                        os.strerror(errno.ENOTDIR),
                        dst_parent,
                    )
                destination_parent = _select_item_id(
                    dst_parent, parent_match.folders
                )
            with self._claim_item(
                file1_id,
                (file.parent if file else None, src_name),
                source_seq,
                allow_reentrant=True,
            ) as claim:
                if not claim.claimed:
                    target_match = None
                    observed = None
                    replace_seq = None
                    continue
                if src_parent != dst_parent:
                    # The move needs the current parents and the root's real ID.
                    # Read both here, where a failed read is repeated.
                    with self._forget_if_gone(
                        file1_id, path1, is_folder=is_folder, file=file
                    ):
                        _gdrive_retry_repeatable(file1.FetchMetadata)(
                            fields="parents"
                        )
                    file1["parents"] = [self._canonical_id(destination_parent)]
                if src_name != dst_name:
                    file1["name"] = dst_name

                try:
                    _gdrive_retry_repeatable(claim.upload)(file1)
                except BaseException as exc:
                    if claim.changed:
                        # Even a 404 on retry cannot rule out a successful move.
                        if is_folder:
                            self._dirs.recheck(source)
                        else:
                            self._dirs.known_files.require_lookup(
                                match.searched, source
                            )
                    if not _is_not_found(exc):
                        raise
                    # A missing new parent also gives a 404 on the PATCH.
                    with self._forget_if_gone(
                        file1_id, path1, is_folder=is_folder, file=file
                    ):
                        if src_parent == dst_parent:
                            raise
                        _gdrive_retry_repeatable(file1.FetchMetadata)(
                            fields="id"
                        )
                    self.invalidate_cache(dst_parent)
                    raise FileNotFoundError(
                        errno.ENOENT, os.strerror(errno.ENOENT), dst_parent
                    ) from exc
                if file1.get("trashed"):
                    # Drive also moves an item in the trash or into a trashed folder.
                    self._forget_removed(
                        file1_id, path1, is_folder=is_folder, file=file
                    )
                    if src_parent != dst_parent:
                        self.invalidate_cache(dst_parent)
                    raise FileNotFoundError(
                        errno.ENOENT, "The moved item is in the trash", path1
                    )
                if is_folder or file1.get("mimeType") == FOLDER_MIME_TYPE:
                    self._dirs.moved(
                        generation,
                        file1_id,
                        destination_parent,
                        source,
                        destination,
                        unique_source=len(match.folders) == 1,
                    )
                    super().invalidate_cache(path1)
                    super().invalidate_cache(dst_path)
                    return
                assert file is not None
                if destination_parent is None and not file.ambiguous:
                    destination_parent = file.parent
                if src_name == dst_name:
                    # A same-name move left the source but arrived here.
                    claim.arrived_at = destination_parent
                self._dirs.file_added(
                    destination_parent, dst_name, parent_path=parent_path
                )
                observed = self._dirs.known_files.discard_item(
                    file, observed=observed
                )
            break
        parent = destination_parent or file.parent
        if parent is None:
            parent = next(
                (p for p in file1.get("parents", ()) if p in match.searched),
                None,
            )
        try:
            # A replaced parent can put the move and its target in different folders.
            if replaced is not None and (
                parent in target_match.searched
                or (parent is None and match.searched == target_match.searched)
            ):
                observed = self._remove_replaced(
                    destination,
                    replaced,
                    file1_id,
                    target_match,
                    observed,
                    replace_seq=replace_seq,
                )
        finally:
            with self._dirs.lock:
                if (
                    move.overlapping
                    or parent is None
                    or self._has_left(
                        file1_id, (parent, dst_name), replace_seq
                    )
                ):
                    # Drive may have hidden the physical parent of a same-folder rename.
                    self._dirs.known_files.require_lookup(
                        [parent] if parent is not None else match.searched,
                        destination,
                    )
                else:
                    self._dirs.known_files.add_replacement(
                        parent,
                        destination,
                        file1_id,
                        file.mime_type,
                        target_match.searched,
                        observed,
                    )

    def get(
        self,
        rpath,
        lpath,
        recursive=False,
        callback=DEFAULT_CALLBACK,
        maxdepth=None,
        *,
        on_error="raise",
        **kwargs,
    ):
        """Copy files to local paths, exporting Google files as rclone does.

        Google Docs, Sheets, Slides and Drawings are saved as .docx, .xlsx,
        .pptx and .svg files. When the local name comes from the remote
        name, it gets that extension. A recursive copy follows shortcuts
        to files and folders and skips shortcuts back to an ancestor.
        Google Forms are skipped with a warning. When two items get the same local
        name, the first one is kept and the other is skipped with a warning.
        Refused exports found during recursion are reported together after
        the copy. Set on_error="ignore" to log and skip those exports.
        """
        if on_error not in ("raise", "ignore"):
            raise ValueError("on_error must be 'raise' or 'ignore'")
        if isinstance(rpath, (str, os.PathLike)):
            sources = [rpath]
        else:
            rpath = list(rpath)
            sources = rpath
        call = _GetCall(
            recursive,
            {self._canonical_path(p) for p in sources} if recursive else set(),
            [] if on_error == "raise" else None,
        )
        self._get_with_call(
            rpath,
            lpath,
            recursive,
            callback,
            maxdepth,
            call,
            **kwargs,
        )
        if call.refused_exports:
            raise FileNotDownloadableError("\n".join(call.refused_exports))

    def get_file(self, rpath, lpath, callback=None, block_size=None, **kwargs):
        call = kwargs.get("_get_call")
        with _translate_not_found(rpath), suppress(_SkippedDownload):
            self._get_readable_file(
                rpath, os.fspath(lpath), callback, block_size, call
            )

    @staticmethod
    def _make_local_dir(rpath, lpath, call):
        directory = os.path.realpath(lpath)
        if call and call.is_blocked(rpath, directory):
            return
        os.makedirs(directory, exist_ok=True)
        if call:
            call.record(directory)

    def _get_readable_file(self, rpath, lpath, callback, block_size, call):
        if call:
            rpath = self._canonical_path(rpath)
        discovered = (
            call
            if call and call.recursive and rpath not in call.explicit_sources
            else None
        )
        try:
            if call and (rpath in call.real_dirs or rpath in call.linked_dirs):
                self._make_local_dir(rpath, lpath, call)
                return
            item = call.linked_files.get(rpath) if call else None
            download = self._readable(rpath, listed=item)
        except FileNotDownloadableError as exc:
            if discovered is None:
                raise
            logger.warning("Skipping %s: %s", rpath, exc)
            return
        except IsADirectoryError:
            self._make_local_dir(rpath, lpath, call)
            return
        if call is not None:
            remote_name = posixpath.basename(rpath.rstrip("/"))
            if os.path.basename(
                lpath
            ) == remote_name and not remote_name.casefold().endswith(
                download.extension
            ):
                lpath += download.extension
        destination = _download_path(lpath)
        parent = os.path.dirname(destination)
        if call is None:
            _blocking_file(parent)
        elif call.is_blocked(rpath, parent):
            return
        elif not call.saved.isdisjoint(_local_keys(destination)):
            logger.warning(
                "Skipping %s: another item was saved as %s", rpath, lpath
            )
            return
        _destination_mode(destination)
        checked = download.checksum is not None
        with (
            self._download_errors(download, discovered),
            closing(self._download_stream(download, block_size)) as stream,
            _local_download(destination) as staged,
        ):
            written, digest = self._write_download(
                stream, staged, callback, checked
            )
            if checked and (written, digest) != (
                download.size,
                download.checksum,
            ):
                raise OSError(
                    errno.EIO,
                    "The file changed or was corrupted during the "
                    f"download: Drive listed {download.size} bytes with "
                    f"MD5 {download.checksum}, and {written} bytes with "
                    f"MD5 {digest} arrived",
                    rpath,
                )
        if call is not None:
            call.record(destination)

    @staticmethod
    def _write_download(stream, lpath, callback, hash_content):
        md5 = hashlib.md5(usedforsecurity=False) if hash_content else None
        reported_size = None
        with open(lpath, "wb") as fd:
            # A repeated read continues after the last byte written.
            for chunk in iter(_gdrive_retry_repeatable(stream.read), None):
                fd.write(chunk)
                if md5 is not None:
                    md5.update(chunk)
                del chunk
                if callback:
                    if stream.size not in (None, reported_size):
                        callback.set_size(stream.size)
                        reported_size = stream.size
                    callback.absolute_update(stream.progress)
        return stream.progress, md5.hexdigest() if md5 is not None else None

    def _download_stream(self, download, block_size):
        item = self.client.CreateFile({"id": download.item_id})
        chunksize = (
            block_size
            if block_size not in (None, "default") and block_size > 0
            else self.blocksize
        )
        return _gdrive_retry_repeatable(item._GetContentStream)(
            chunksize,
            acknowledge_abuse=self._acknowledge_abuse,
            export_type=download.export_type,
        )

    def _open_reader(self, download, block_size):
        with self._download_errors(download, None):
            stream = self._download_stream(download, block_size)

        read_chunk = _gdrive_retry_repeatable(stream.read)

        def read():
            with self._download_errors(download, None):
                return read_chunk()

        return IterStream(iter(read, None), on_close=stream.close)

    def _open(self, path, mode, block_size=None, **kwargs):
        if mode not in {"rb", "wb"}:
            raise ValueError(
                f"Mode {mode!r} is not supported. Open with 'rb' or 'wb'."
            )
        if mode == "wb":
            self._split_file_path(path)
            return GDriveBufferedWriter(self, path)
        with _translate_not_found(path):
            # Drive serves a trashed file by its ID, so a read by ID does too.
            root, base = self._split_mounted_path(path)
            if (
                base
                or root in _ROOT_ALIASES
                or self._root_metadata.get("mimeType")
            ):
                download = self._readable(path, allow_trashed=True)
            else:
                # An uploaded file needs only the media request. A refused
                # first chunk lets us look up the export or shortcut target.
                try:
                    return self._open_reader(_Download(path, root), block_size)
                except ApiRequestError as exc:
                    if not exc._is_media_refusal():
                        raise
                    download = self._readable(path, allow_trashed=True)
                    if not download.export_type and not download.shortcut:
                        raise
            return self._open_reader(download, block_size)

    def du(self, path, total=True, maxdepth=None, withdirs=False, **kwargs):
        """Bytes used below a path, from one listing of the tree.

        An item that Drive gives no size, such as a shortcut, counts as 0.
        """
        # File and directory keys are distinct even when Drive gives them the same name.
        found = self._find(
            path,
            maxdepth,
            withdirs and not total,
            True,
            directory_suffix="/",
            refresh=kwargs.get("refresh", False),
        )
        if total:
            return sum(entry["size"] or 0 for entry in found.values())
        return {name: entry["size"] or 0 for name, entry in found.items()}

    def cat_file(self, path, start=None, end=None, **kwargs):
        """Return the file's bytes, or bytes start to end, as a slice would.

        A range is read with one request, not by downloading the whole file.
        """
        # Options such as compression change the bytes, so fsspec reads them.
        if (start is None and end is None) or kwargs.get("compression"):
            return super().cat_file(path, start=start, end=end, **kwargs)
        first, last = start or 0, end
        # Only a range from the end to a position from the start needs the
        # size, and a Google Workspace file has none that fits its export.
        empty = (
            last is not None and (first < 0) == (last < 0) and last <= first
        )
        need_size = first < 0 and last is not None and last >= 0
        with _translate_not_found(path):
            root, base = self._split_mounted_path(path)
            cold_id = (
                not base
                and root not in _ROOT_ALIASES
                and not self._root_metadata.get("mimeType")
            )
            try_media_first = cold_id and not empty and not need_size
            # Drive serves a trashed file by its ID, so ranged reads by ID do too.
            download = (
                _Download(path, root)
                if try_media_first
                else self._readable(
                    path, allow_trashed=True, need_size=need_size
                )
            )
            if empty:
                return b""
            size = _content_size(download.size, download.checksum)
            if need_size and download.shortcut and not download.export_type:
                target = self.client.CreateFile({"id": download.item_id})
                with self._download_errors(download, None):
                    _gdrive_retry_repeatable(target.FetchMetadata)(
                        fields="size,md5Checksum"
                    )
                size = _content_size(
                    target.get("size"), target.get("md5Checksum")
                )
            if size is not None:
                first, last, _ = slice(first, last).indices(size)
                if last <= first:
                    return b""

            def read_range(target):
                file = self.client.CreateFile({"id": target.item_id})
                cut = last if last is not None and last < 0 else None
                with self._download_errors(target, None):
                    data = _gdrive_retry_repeatable(file._GetContentRange)(
                        first,
                        None if last is None or cut else last - 1,
                        acknowledge_abuse=self._acknowledge_abuse,
                    )
                return data[:cut]

            if not download.export_type and not (need_size and size is None):
                try:
                    return read_range(download)
                except ApiRequestError as error:
                    if not try_media_first or not error._is_media_refusal():
                        raise
                    download = self._readable(path, allow_trashed=True)
                    if download.shortcut and not download.export_type:
                        return read_range(download)
                    if not download.export_type:
                        raise
            with self._open_reader(
                download, kwargs.get("block_size")
            ) as reader:
                return reader.read()[start:end]

    def head(self, path, size=1024):
        if size is None or size < 0:
            return self.cat_file(path)
        return self.cat_file(path, 0, size)

    def tail(self, path, size=1024):
        # As in fsspec, no size or a negative one returns nothing.
        if size <= 0:
            return self.cat_file(path, 0, 0)
        return self.cat_file(path, -size)

    def rmdir(self, path):
        """Remove one empty Drive folder, honoring the trash_only setting."""
        root, base = self._split_mounted_path(path)
        if base:
            # Check uniqueness on Drive before removing a directory by name.
            resolver = _PathResolver(self, fresh=True)
            if (
                self.base
                and base != self.base
                and not base.startswith(self.base + "/")
            ):
                resolver.directory(self.base)
            match = resolver.directory(base)
            if len(match.ids) != 1:
                raise FileExistsError(
                    errno.EEXIST,
                    "Ambiguous Drive path; use the folder ID",
                    path,
                )
            item_id = match.folders[0]
        else:
            item = self._refuse_drive_root(path)
            if item.get("mimeType") != FOLDER_MIME_TYPE:
                raise NotADirectoryError(
                    errno.ENOTDIR, os.strerror(errno.ENOTDIR), path
                )
            item_id = root

        self._remove(item_id, path, is_folder=True, require_empty=True)

    def _check_empty_folder(self, item_id, path):
        query = f"{_quote_query_value(item_id)} in parents"
        if self._trash_only:
            query += " and trashed=false"
        params = self._list_params
        pages = self.client.ListFile(
            dict(
                params,
                q=query,
                pageSize=1,
                fields="nextPageToken,incompleteSearch,files(id)",
            )
        )
        get_page = _gdrive_retry_repeatable(lambda: next(pages, None))
        for page in iter(get_page, None):
            if pages.metadata.get("incompleteSearch"):
                raise OSError(errno.EIO, "Incomplete Drive listing", path)
            if page:
                raise _DirectoryNotEmpty(
                    errno.ENOTEMPTY, os.strerror(errno.ENOTEMPTY), path
                )
        self._require_scopes_that_list_everything(path)

    def _require_scopes_that_list_everything(self, path):
        # drive.file can return an empty, complete page while hiding children.
        credentials = self.client.auth.credentials
        if isinstance(credentials, service_account.Credentials):
            scopes = credentials.scopes
        else:
            scopes = getattr(credentials, "granted_scopes", None)
        required = (
            _APP_DATA_SCOPES
            if self._list_params.get("spaces") == "appDataFolder"
            else _LIST_ALL_SCOPES
        )
        if required.isdisjoint(scopes or ()):
            raise PermissionError(
                errno.EACCES,
                "Cannot verify what this folder contains with these OAuth scopes",
                path,
            )

    def _lookup_literal_files(self, items, listed):
        """Resolve sibling names in batches under each unambiguous parent."""
        if not listed.use_file_ids:
            return
        by_parent: dict[str, dict[str, str]] = {}
        for item in items:
            _, base = self._split_mounted_path(item)
            if not base or item in listed.ids:
                continue
            parent, name = posixpath.split(base)
            by_parent.setdefault(parent, {})[name] = item

        if not by_parent:
            return
        resolver = self._resolver()
        for parent, wanted in by_parent.items():
            match = resolver.resolve(parent, folders_only=True)
            if not resolver.complete:
                break
            if len(match.folders) != 1:
                continue
            parent_id = match.folders[0]
            # Drive can report the same ID on several pages after a rename.
            rows = {}
            for batch in _batches(wanted, _MAX_QUERY_TERMS):
                for raw in self._query_children(
                    [parent_id], batch, fields=_NAME_FIELDS
                ):
                    rows[raw["id"]] = raw
            for raw in rows.values():
                if raw["name"] in wanted:
                    listed.record(
                        wanted[raw["name"]],
                        _ListedChild.from_drive(parent_id, raw),
                    )

    def _lookup_removal_target(self, path, *, recursive=False, listed=None):
        """Return the ID, folder flag and any file entry needed for eviction."""
        root, base = self._split_mounted_path(path)
        if not base:
            is_folder = (
                root in _ROOT_ALIASES
                or self._get_root_metadata(path).get("mimeType")
                == FOLDER_MIME_TYPE
            )
            return root, is_folder, None
        if listed is not None and (file := listed.unique_file(path)):
            return file.id, False, file
        match, _ = self._lookup_path(base)
        item_id = _select_item_id(path, match.ids)
        is_folder = item_id in match.folders
        if len(match.ids) > 1 and match.folders and (is_folder or recursive):
            raise FileExistsError(
                errno.EEXIST, "Ambiguous Drive path; use the folder ID", path
            )
        file = next((item for item in match.files if item.id == item_id), None)
        return item_id, is_folder, file

    def rm(self, path, recursive=False, maxdepth=None):
        """Remove files and empty folders.

        Set ``recursive=True`` to remove a folder and its contents. With
        ``maxdepth``, remove files and empty folders through that depth,
        counting the starting folder as depth zero.
        """
        operands = (
            [path] if isinstance(path, (str, os.PathLike)) else list(path)
        )
        # Check an explicit root before expanding its contents.
        checked_root = self.root in map(self._canonical_path, operands)
        if checked_root:
            self._refuse_drive_root(self.root)
        elif self._root_metadata.get("mimeType") == FOLDER_MIME_TYPE:
            # A trashed mount can still list its children.
            self._get_root_metadata(self.root, fresh=True)
        bounded = maxdepth is not None
        # Keep same-name files and folders visible so removal can detect
        # ambiguity even when a transfer would prefer the folder.
        listed = _ListedItems(
            download=False, recursive=False, use_file_ids=True, removal=True
        )
        capture = listed if self._uses_default("expand_path") else None
        with self._capturing_listing(capture):
            items = self.expand_path(
                operands, recursive=recursive and bounded, maxdepth=maxdepth
            )
        if capture is None:
            # Custom expansions may include a protocol or put children first.
            items = sorted({self._canonical_path(item) for item in items})
        if not checked_root and items and items[0] == self.root:
            self._refuse_drive_root(self.root)
        if not recursive:
            default_rm = self._uses_default("rm_file")
            if default_rm and len(items) > 1:
                self._lookup_literal_files(items, listed)
            for item in reversed(items):
                if default_rm and (file := listed.unique_file(item)):
                    self._remove(file.id, item, is_folder=False, file=file)
                else:
                    self.rm_file(item)
            return
        if bounded:
            self._rm_bounded(items, listed)
            return
        targets: dict[str, tuple[str, bool, _ListedChild | None]] = {}
        folders: set[str] = set()
        # A folder sorts before what is in it, which goes with the folder.
        for item in items:
            if not folders.isdisjoint(_ancestors(item)):
                continue
            # Like rmdir, refuse a path that two folders share.
            item_id, is_folder, file = self._lookup_removal_target(
                item, recursive=True, listed=listed
            )
            targets.setdefault(item_id, (item, is_folder, file))
            if is_folder:
                folders.add(item)
        for item_id, (item, is_folder, _) in targets.items():
            if is_folder:
                self._check_removable_folder(item_id, item)
        for item_id, (item, is_folder, file) in targets.items():
            self._remove(item_id, item, is_folder=is_folder, file=file)

    def _rm_bounded(self, paths, listed):
        folders: dict[str, str] = {}
        targets: dict[str, tuple[str, bool, _ListedChild | None]] = {}
        for path in paths:  # expand_path sorts parents before their children.
            file: _ListedChild | None
            if parent_id := folders.get(posixpath.dirname(path)):
                match = listed.unique_child(path, parent_id)
                if match is None:
                    _, base = self._split_mounted_path(path)
                    match, _ = _PathResolver(self, fresh=True).child(
                        [parent_id],
                        base,
                        posixpath.basename(base),
                        folders_only=False,
                    )
                if not match:
                    raise FileNotFoundError(
                        errno.ENOENT, os.strerror(errno.ENOENT), path
                    )
                if len(match.folders) > 1:
                    raise FileExistsError(
                        errno.EEXIST,
                        "Ambiguous Drive path; use the folder ID",
                        path,
                    )
                # expand_path collapses duplicate names. Inside a selected
                # folder each same-name file is part of its contents.
                for entry in match.files:
                    targets[entry.id] = (path, False, entry)
                if not match.folders:
                    continue
                item_id, is_folder, file = match.folders[0], True, None
            else:
                item_id, is_folder, file = self._lookup_removal_target(
                    path, recursive=True, listed=listed
                )
            if is_folder:
                self._require_scopes_that_list_everything(path)
                folders[path] = item_id
            targets[item_id] = (path, is_folder, file)

        for item_id, (path, is_folder, file) in reversed(targets.items()):
            try:
                self._remove(
                    item_id,
                    path,
                    is_folder=is_folder,
                    file=file,
                    require_empty=is_folder,
                )
            except _DirectoryNotEmpty:
                # Its remaining children and their ancestors stay in place.
                continue

    def _refuse_drive_root(self, path, *, action="remove"):
        """Raise for a Drive root, else return the metadata of a mount root."""
        root, base = self._split_mounted_path(path)
        if base:
            return None
        if root not in _ROOT_ALIASES:
            metadata = self._get_root_metadata(
                path,
                fresh=True,
                fields="driveId,mimeType,parents,trashed",
            )
            alias = (
                "appDataFolder"
                if "appDataFolder" in metadata.get("spaces", ())
                else "root"
            )
            if metadata.get("driveId") != root and not (
                metadata.get("mimeType") == FOLDER_MIME_TYPE
                and not metadata.get("driveId")
                and not metadata.get("parents")
                and root == self._canonical_id(alias)
            ):
                return metadata
        raise PermissionError(
            errno.EPERM, f"Cannot {action} a Drive root", path
        )

    def _check_removable_folder(self, item_id, path):
        capability = "canTrash" if self._trash_only else "canDelete"
        action = "moved to the trash" if self._trash_only else "deleted"
        self._require_scopes_that_list_everything(path)
        folder = self.client.CreateFile({"id": item_id})
        with self._forget_if_gone(item_id, path, is_folder=True):
            _gdrive_retry_repeatable(folder.FetchMetadata)(
                fields=f"trashed,capabilities/{capability}"
            )
            if folder.get("trashed"):
                raise FileNotFoundError(
                    errno.ENOENT, os.strerror(errno.ENOENT), path
                )
        if not folder.get("capabilities", {}).get(capability):
            raise PermissionError(
                errno.EACCES, f"This account cannot have it {action}", path
            )
        stays = self._item_that_would_stay(item_id, path, capability)
        if stays is not None:
            raise PermissionError(
                errno.EACCES,
                f"Nothing was removed: this account cannot have {stays} "
                f"{action}",
                path,
            )

    def _item_that_would_stay(self, folder_id, path, capability):
        """The first path below a folder that removing it would leave."""
        fields = (
            "nextPageToken,incompleteSearch,"
            f"files(id,name,mimeType,parents,capabilities/{capability})"
        )
        frontier = {folder_id: path.rstrip("/")}
        visited = set(frontier)
        while frontier:
            batch = dict(islice(frontier.items(), _MAX_QUERY_TERMS))
            for parent in batch:
                del frontier[parent]
            # A permanent removal also deletes what is already in the trash.
            children = self._query_children(
                batch, fields=fields, trashed=not self._trash_only
            )
            for item in children:
                parents = [p for p in item.get("parents", ()) if p in batch]
                parent_path = batch[parents[0]] if parents else path
                item_path = posixpath.join(parent_path, item["name"])
                if not item.get("capabilities", {}).get(capability):
                    return item_path
                is_folder = item["mimeType"] == FOLDER_MIME_TYPE
                if is_folder and item["id"] not in visited:
                    visited.add(item["id"])
                    frontier[item["id"]] = item_path
        return None

    def rm_file(self, path):
        self._refuse_drive_root(path)
        item_id, is_folder, file = self._lookup_removal_target(path)
        # Like rmdir, a folder is removed only when it is empty.
        self._remove(
            item_id,
            path,
            is_folder=is_folder,
            file=file,
            require_empty=is_folder,
        )

    def _remove(
        self, item_id, path, *, is_folder, file=None, require_empty=False
    ):
        with self._forget_if_gone(
            item_id, path, is_folder=is_folder, file=file
        ):
            self._gdrive_delete_file(
                item_id, path, require_empty=require_empty
            )
        self._forget_removed(item_id, path, is_folder=is_folder, file=file)

    @contextmanager
    def _forget_if_gone(self, item_id, path, *, is_folder, file=None):
        """Raise FileNotFoundError for an item another client removed."""
        try:
            with _translate_not_found(path):
                yield
        except FileNotFoundError:
            self._forget_removed(item_id, path, is_folder=is_folder, file=file)
            raise

    def _gdrive_delete_file(self, item_id, path, *, require_empty=False):
        attempts = count()
        with _unwrap_not_retried():
            _gdrive_retry(
                self._gdrive_delete_once,
                connection_failures=True,
                delete_conflict_retries=0 if self._trash_only else 2,
            )(item_id, path, require_empty, attempts)

    def _gdrive_delete_once(self, item_id, path, require_empty, attempts):
        # it does not create a file on the remote
        item = self.client.CreateFile({"id": item_id})
        # On a repeat, a 404 means that an earlier attempt deleted the file
        # and its answer was lost.
        done_if_gone = next(attempts) > 0 and not self._trash_only

        if require_empty:
            try:
                self._check_empty_folder(item_id, path)
            except Exception as exc:
                if done_if_gone and _is_not_found(exc):
                    return
                # The check repeats its own reads.
                raise _NotRetried from exc
        try:
            item.Trash() if self._trash_only else item.Delete()
        except ApiRequestError as exc:
            if done_if_gone and _is_not_found(exc):
                return
            http_error_code = exc.error.get("code", 0)
            if (
                http_error_code == 403
                and self._list_params["corpora"] == "drive"
                and (
                    exc.GetField("reason") == "insufficientFilePermissions"
                    or exc.GetField("location") == "file.permissions"
                )
            ):
                raise PermissionError(
                    errno.EACCES,
                    "Insufficient permissions to {}. You should have {} "
                    "access level for the used shared drive. More details "
                    "at {}.".format(
                        "move the file into Trash"
                        if self._trash_only
                        else "permanently delete the file",
                        "Manager or Content Manager"
                        if self._trash_only
                        else "Manager",
                        "https://support.google.com/a/answer/7337554",
                    ),
                    path,
                ) from exc
            raise


class GDriveBufferedWriter(io.BufferedIOBase):
    """Stage a seekable body for the upload and send it on close."""

    def __init__(self, fs, path):
        super().__init__()
        self.fs = fs
        self.path = path
        self._memory_limit: int | None = fs.blocksize
        # The writer owns the spool until close(), including failed uploads.
        self.buffer = tempfile.SpooledTemporaryFile(  # noqa: SIM115
            max_size=fs.blocksize
        )

    def writable(self):
        return self.buffer.writable()

    def write(self, data):
        self._checkClosed()
        # Roll before copying data into BytesIO. Once on disk, skip the size check.
        if self._memory_limit is not None and (
            self.buffer.tell() + memoryview(data).nbytes > self._memory_limit
        ):
            self.buffer.rollover()
            self._memory_limit = None
        return self.buffer.write(data)

    def flush(self):
        self.buffer.flush()

    def close(self):
        if self.closed:
            return
        with self.buffer:
            try:
                self.buffer.seek(0)
                self.fs.upload_fobj(self.buffer, self.path)
            finally:
                super().close()
