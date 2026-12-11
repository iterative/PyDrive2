import copy
import ctypes
import errno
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
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from functools import wraps
from http.client import IncompleteRead
from itertools import count, islice, pairwise
from operator import attrgetter
from weakref import WeakValueDictionary

from fsspec.callbacks import DEFAULT_CALLBACK
from fsspec.spec import AbstractFileSystem
from google.auth.exceptions import TransportError
from google.oauth2 import service_account
from httplib2 import ServerNotFoundError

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
from pydrive2.fs.cache import DirectoryCache
from pydrive2.fs.utils import IterStream
from pydrive2.settings import InvalidConfigError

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
_DOWNLOAD_NAMES = (
    "nextPageToken,incompleteSearch,"
    f"files(id,name,parents,mimeType,{_SHORTCUT_FIELDS})"
)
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
)
_CSIDL_LOCAL_APPDATA = 28
_ROOT_ALIASES = {"root", "appDataFolder"}
_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
_LIST_ALL_SCOPES = {
    _DRIVE_SCOPE + suffix
    for suffix in ("", ".readonly", ".metadata", ".metadata.readonly")
}
_APP_DATA_SCOPES = {_DRIVE_SCOPE + ".appdata", _DRIVE_SCOPE + ".appfolder"}
_GOOGLE_MIME_PREFIX = "application/vnd.google-apps."
_EXPORT_REFUSALS = _EXPORT_FORMAT_REFUSALS | {
    "cannotDownloadFile",
    "exportSizeLimitExceeded",
}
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

COMMON_SETTINGS = {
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
    written: set[str] = field(default_factory=set)
    file_ids: set[tuple[int, int]] = field(default_factory=set)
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
            for parent, children in mount._walk_folders(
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
                    yield parent, children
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
                yield parent, rows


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


def _download_of(path, item_id, mime_type, target_id=None, target_type=None):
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
    if mime_type and mime_type.startswith(_GOOGLE_MIME_PREFIX):
        raise FileNotDownloadableError(
            f"Drive has no download for {path} ({mime_type})"
        )
    return _Download(path, item_id, shortcut=shortcut)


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

            match = _PathMatch([], searched=list(parents))
            with cache.listing(self.generation, parents, name=name) as listing:
                for item in self.fs._list_children(listing):
                    if item.is_folder:
                        match.folders.append(item.id)
                    else:
                        match.files.append(item)
                created = create and not match
                if created:
                    item_id = self.fs._gdrive_create_dir(parent, name)["id"]
                    cache.created(listing, parent, item_id)
                    match.folders.append(item_id)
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


def _quote_query_value(value):
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _ancestors(path):
    path = path.rstrip("/")
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        yield path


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
    # A certificate that fails verification will fail again.
    return isinstance(exc, _CONNECTION_ERRORS) and not isinstance(
        exc, ssl.SSLCertVerificationError
    )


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


def _download_path(destination):
    path = os.fsdecode(destination)
    if not path:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
    parent, name = os.path.split(path)
    if name in ("", ".", ".."):
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), path)
    parent = os.path.realpath(parent or ".")
    destination = os.path.join(parent, name)
    _destination_mode(destination)
    return destination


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
def _translate_not_found(path):
    try:
        yield
    except ApiRequestError as exc:
        if exc.error.get("code") != 404:
            raise
        raise FileNotFoundError(
            errno.ENOENT, os.strerror(errno.ENOENT), path
        ) from exc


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
            cache_dir = os.path.join(
                _user_cache_dir("pydrive2fs"),
                "v2",
                client_id,
            )
            os.makedirs(cache_dir, exist_ok=True)

            profile = profile or "default"
            creds_file = os.path.join(cache_dir, f"{profile}.json")

        save_settings = {
            "save_credentials_backend": "file",
            "save_credentials_file": creds_file,
        }

    settings = {
        **copy.deepcopy(COMMON_SETTINGS),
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
        **copy.deepcopy(COMMON_SETTINGS),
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
        :raises: GDriveAuthError
        """
        super().__init__(**kwargs)
        self.path = path
        self.root, self.base = self.split_path(path)
        self._dirs = DirectoryCache(self.root, _KNOWN_FILES_LIMIT)
        self._mount_lock = threading.RLock()
        self._root_lock = threading.RLock()
        self._root_metadata: dict = {}
        self._creation_locks: WeakValueDictionary = WeakValueDictionary()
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
        return {} if root in {"", "root"} else {"path": root}

    def split_path(self, path):
        path = self._strip_protocol(path)
        if "//" in path:
            path = re.sub(r"/{2,}", "/", path)
        root, _, base = path.partition("/")
        return root or "root", base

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
                        os.strerror(errno.ENOENT),
                        f"Confirm {self.path} exists and you can access it",
                    )
        return resolver

    def invalidate_cache(self, path=None):
        base = self._split_mounted_path(path)[1] if path else ""
        super().invalidate_cache(path)
        with self._dirs.lock:
            if not base:
                self._root_metadata = {}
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
            try:
                with _translate_not_found(self.root):
                    item.FetchMetadata(f"{fields},spaces")
            except FileNotFoundError as exc:
                with self._dirs.lock:
                    if self._root_metadata is cached:
                        self.invalidate_cache(self.root)
                if missing_error is FileNotFoundError:
                    raise
                raise missing_error from exc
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
                    errno.ENOENT, os.strerror(errno.ENOENT), path or self.root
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

    def _lookup_path(self, path, *, folders_only=False):
        if not path:
            return _PathMatch([self.root]), self._dirs.generation
        known_files = self._dirs.known_files
        revision = known_files.revision
        resolver = self._resolver()
        match = resolver.resolve(path, folders_only=folders_only)
        if not folders_only:
            known_files.found(path, match, resolver.generation, revision)
        return match, resolver.generation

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

    def _lookup_item(self, path, *, lazy_root=False):
        """Return the selected ID and its MIME type from the same lookup."""
        root, base = self._split_mounted_path(path)
        if not base:
            if root in _ROOT_ALIASES:
                return root, FOLDER_MIME_TYPE
            metadata = (
                self._root_metadata
                if lazy_root
                else self._get_root_metadata(path)
            )
            return root, metadata.get("mimeType")
        match, _ = self._lookup_path(base)
        item_id = _select_item_id(path, match.ids)
        if item_id in match.folders:
            return item_id, FOLDER_MIME_TYPE
        item = next(item for item in match.files if item.id == item_id)
        return item_id, item.mime_type

    def _readable(self, path, *, allow_trashed=False):
        """The download a read of the path makes, from its name lookup."""
        _, base = self._split_mounted_path(path)
        if base or self.root in _ROOT_ALIASES:
            match, _ = self._lookup_path(base)
            item_id = _select_item_id(path, match.ids)
            if item_id in match.folders:
                raise IsADirectoryError(
                    errno.EISDIR, os.strerror(errno.EISDIR), path
                )
            item = next(item for item in match.files if item.id == item_id)
            return _download_of(
                path,
                item_id,
                item.mime_type,
                item.target_id,
                item.target_mime_type,
            )
        # A filesystem opened at a file ID knows its type from the root.
        metadata = self._get_root_metadata(path, allow_trashed=allow_trashed)
        mime_type = metadata.get("mimeType")
        if mime_type == FOLDER_MIME_TYPE:
            raise IsADirectoryError(
                errno.EISDIR, os.strerror(errno.EISDIR), path
            )
        if mime_type != SHORTCUT_MIME_TYPE:
            return _download_of(path, self.root, mime_type)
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
            metadata = self._get_root_metadata(root, fresh=True)
            if metadata.get("mimeType") != FOLDER_MIME_TYPE:
                if base:
                    raise NotADirectoryError(
                        errno.ENOTDIR, os.strerror(errno.ENOTDIR), root
                    )
                raise FileExistsError(path)
        if not base or cached:
            if not exist_ok:
                raise FileExistsError(path)
            return

        resolver = self._resolver()
        parent, name = posixpath.split(base)
        parent_match = resolver.directory(parent, create=create_parents)
        leaf, created = resolver.child(
            parent_match.folders, base, name, folders_only=True, create=True
        )
        if not leaf.folders or (not exist_ok and not created):
            raise FileExistsError(path)

    def exists(self, path):
        root, base = self._split_mounted_path(path)
        if base and self._dirs.has_directory(
            base, self.base, folders_only=False
        ):
            return True
        try:
            if not base and root not in _ROOT_ALIASES:
                self.info(path)
            else:
                with _translate_not_found(path):
                    self._get_item_id(path)
        except FileNotFoundError:
            return False
        else:
            return True

    def info(self, path):
        bucket, base = self._split_mounted_path(path)
        if not base and bucket not in _ROOT_ALIASES:
            gdrive_file = self._get_root_metadata(
                path, fresh=True, fields=f"driveId,trashed,{_INFO_FIELDS}"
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
                item_id = self._get_item_id(path)
                gdrive_file = self.client.CreateFile({"id": item_id})
                _gdrive_retry_repeatable(gdrive_file.FetchMetadata)(
                    fields=_INFO_FIELDS
                )

        return _file_entry(
            posixpath.join(bucket, base).rstrip("/"), gdrive_file
        )

    def ls(self, path, detail=False):
        bucket, base = self._split_mounted_path(path)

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
            if to_list:
                with self._dirs.listing(generation, to_list) as listing:
                    children.update((parent, []) for parent in to_list)
                    for item in self._list_children(
                        listing, require_parent=True, fields=fields
                    ):
                        children[item.parent].append(item)
                generation = listing.generation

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
                yield from by_path.items()
                return

            visited.update(frontier)
            following = {}
            for parent_path, siblings in by_path.items():
                for item in siblings:
                    if item.is_folder and item.id not in visited:
                        following[item.id] = posixpath.join(
                            parent_path, item.name
                        )
                yield parent_path, siblings
            frontier = following
            to_list = {
                item_id: None
                for item_id in frontier
                if item_id not in children
            }

    def find(
        self, path, maxdepth=None, withdirs=False, detail=False, **kwargs
    ):
        return self._find(
            path, maxdepth, withdirs, detail, call=kwargs.get("_get_call")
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
        file = min(match.files, key=lambda item: item.id, default=None)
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
                return {start: file.entry(start)} if detail else [start]

        if call:
            call.real_dirs.add(start)
        contents = []
        if withdirs:
            name = start + directory_suffix
            contents.append(_directory_entry(name) if detail else name)
        if (
            not call
            and file is not None
            and (
                directory_suffix
                or (withdirs and detail and file.id < min(match.folders))
            )
        ):
            # A detailed find uses the lower ID at start. du keeps both names.
            contents.append(file.entry(start))
        fields = _LIST_FIELDS if detail else _NAME_FIELDS
        walk = (
            call.walk(
                self,
                start,
                match.folders,
                generation,
                maxdepth,
                _LIST_FIELDS if detail else _DOWNLOAD_NAMES,
            )
            if call
            else self._walk_folders(
                start, match.folders, generation, maxdepth, fields
            )
        )
        for parent, children in walk:
            if children:
                check_empty_root = False
            preferred = (
                _preferred_ids(children, withdirs and not directory_suffix)
                if detail
                else {}
            )
            for item in _drain(children):
                name = item.name
                if item.is_folder:
                    if not withdirs:
                        continue
                    name += directory_suffix
                if preferred and item.id != preferred.get(name, item.id):
                    continue
                contents.append(
                    item.entry(posixpath.join(parent, name), detail)
                )

        if check_empty_root:
            try:
                self.info(path)
            except FileNotFoundError:
                return {} if detail else []

        if detail:
            contents.sort(key=lambda entry: entry["name"])
            return {entry["name"]: entry for entry in _drain(contents)}
        contents.sort()
        return contents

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
        with self._creation_lock(parent_id, name):
            candidates = list(parents)
            with _unwrap_not_retried():
                while True:
                    known = self._dirs.known_files.get(candidates, name)
                    folder = self._dirs.first_child_folder(parents, name)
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
                posixpath.join(parent_base, name),
                item["id"],
                item.get("mimeType"),
            )
            return item

    def _gdrive_replace_known(self, path, name, known, stream):
        """Replace a known file's content, or return None if it has left."""
        file_id, mime_type, parent = known
        if (mime_type or "").startswith(_WORKSPACE_TYPE_PREFIX):
            raise PermissionError(
                errno.EPERM,
                "Drive cannot replace a Google Workspace file or a "
                "shortcut with bytes",
                path,
            )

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

    def cp_file(self, lpath, rpath, **kwargs):
        """Ask Drive to copy the file directly into the destination folder."""
        _, destination = self._split_mounted_path(rpath)
        source_id, mime_type = self._lookup_item(lpath)
        if mime_type == FOLDER_MIME_TYPE:
            self.makedirs(rpath, exist_ok=True)
            return
        parent, name = self._split_file_path(rpath)
        parent_id = self._get_item_id(parent, create=True)
        item = self._gdrive_copy_file(source_id, parent_id, name)
        self._dirs.file_added(
            parent_id, name, parent_path=destination.rpartition("/")[0]
        )
        self._dirs.known_files.add(
            parent_id, destination, item["id"], item.get("mimeType")
        )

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

        path1 = posixpath.join(*self._split_mounted_path(path1)).rstrip("/")
        path2 = posixpath.join(*self._split_mounted_path(path2)).rstrip("/")
        src_name = posixpath.basename(path1)
        src_parent = self._parent(path1)

        _, target = self._split_mounted_path(path2)
        if (
            target and self._dirs.has_directory(target, self.base)
        ) or self.exists(path2):
            dst_name = src_name
            dst_parent = path2
        else:
            dst_name = posixpath.basename(path2)
            dst_parent = self._parent(path2)

        _, source = self._split_mounted_path(path1)
        _, parent_path = self._split_mounted_path(dst_parent)
        match, generation = self._lookup_path(source)
        file1_id = _select_item_id(path1, match.ids)
        file1 = self.client.CreateFile({"id": file1_id})

        destination_parent = None
        if src_parent != dst_parent:
            parent_match, _ = self._lookup_path(parent_path, folders_only=True)
            if parent_match.files and not parent_match.folders:
                raise NotADirectoryError(dst_parent)
            destination_parent = _select_item_id(
                dst_parent, parent_match.folders
            )
            # The move needs the current parents and the root's real ID.
            # Read both here, where a failed read is repeated.
            _gdrive_retry_repeatable(file1.FetchMetadata)(fields="parents")
            file1["parents"] = [self._canonical_id(destination_parent)]
        if src_name != dst_name:
            file1["name"] = dst_name

        # Drive accepts the same move or rename a second time.
        _gdrive_retry_repeatable(file1.Upload)()
        if (
            file1_id in match.folders
            or file1.get("mimeType") == FOLDER_MIME_TYPE
        ):
            destination = posixpath.join(dst_parent, dst_name)
            if file1_id == self.root:
                self.invalidate_cache(self.root)
            else:
                self._dirs.moved(
                    generation,
                    file1_id,
                    destination_parent,
                    source,
                    posixpath.join(parent_path, dst_name),
                    unique_source=len(match.folders) == 1,
                )
                super().invalidate_cache(path1)
                super().invalidate_cache(destination)
        else:
            if destination_parent is None:
                destination_parent = next(
                    (
                        item.parent
                        for item in match.files
                        if item.id == file1_id and not item.ambiguous
                    ),
                    None,
                )
            self._dirs.file_added(
                destination_parent, dst_name, parent_path=parent_path
            )
            moved = next(item for item in match.files if item.id == file1_id)
            self._dirs.known_files.discard_item(moved)
            # A rename keeps every parent, including the one it was found in.
            if (parent := destination_parent or moved.parent) is not None:
                self._dirs.known_files.add(
                    parent,
                    posixpath.join(parent_path, dst_name),
                    file1_id,
                    moved.mime_type,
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
        get = _RecursiveDownload(self, call).get if recursive else super().get
        get(
            rpath,
            lpath,
            recursive,
            callback,
            maxdepth,
            _get_call=call,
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
                os.makedirs(lpath, exist_ok=True)
                return
            item = call.linked_files.get(rpath) if call else None
            if item is None:
                download = self._readable(rpath)
            else:
                download = _download_of(
                    rpath,
                    item.id,
                    item.mime_type,
                    item.target_id,
                    item.target_mime_type,
                )
        except FileNotDownloadableError as exc:
            if discovered is None:
                raise
            logger.warning("Skipping %s: %s", rpath, exc)
            return
        except IsADirectoryError:
            os.makedirs(lpath, exist_ok=True)
            return
        if call is not None:
            remote_name = posixpath.basename(rpath.rstrip("/"))
            if os.path.basename(
                lpath
            ) == remote_name and not remote_name.casefold().endswith(
                download.extension
            ):
                lpath += download.extension
            # A Doc named "a" and a file named "a.docx" share a local name.
            local_key = os.path.normcase(os.path.abspath(lpath))
            # The volume may ignore case even when normcase preserves it.
            collision = local_key in call.written
            if not collision and call.file_ids:
                with suppress(FileNotFoundError):
                    existing = (
                        os.lstat(lpath)
                        if download.export_type
                        else os.stat(lpath)
                    )
                    collision = (
                        existing.st_dev,
                        existing.st_ino,
                    ) in call.file_ids
            if collision:
                logger.warning(
                    "Skipping %s: another item was saved as %s", rpath, lpath
                )
                return
        destination = (
            _local_download(_download_path(lpath))
            if download.export_type
            else nullcontext(lpath)
        )
        stream, chunks = self._download_stream(
            download, block_size, discovered
        )
        if not download.export_type:
            parent = os.path.dirname(lpath)
            if parent:
                os.makedirs(parent, exist_ok=True)
        reported_size = None
        with destination as output, open(output, "wb") as fd:
            for chunk in chunks:
                fd.write(chunk)
                del chunk
                if callback:
                    if stream.size not in (None, reported_size):
                        callback.set_size(stream.size)
                        reported_size = stream.size
                    callback.absolute_update(stream.progress)
        if call is not None:
            call.written.add(local_key)
            saved = os.stat(lpath)
            if saved.st_ino:
                call.file_ids.add((saved.st_dev, saved.st_ino))

    def _download_stream(self, download, block_size, discovered=None):
        gdrive_file = self.client.CreateFile({"id": download.item_id})

        options = {
            "acknowledge_abuse": self._acknowledge_abuse,
            "export_type": download.export_type,
        }
        if block_size not in (None, "default") and block_size > 0:
            options["chunksize"] = block_size

        # Each chunk is retried by itself, so a failure resumes the download.
        with self._download_errors(download, discovered):
            stream = _gdrive_retry_repeatable(gdrive_file._OpenContentStream)(
                **options
            )

        read = _gdrive_retry_repeatable(stream.read)

        def read_chunk():
            with self._download_errors(download, discovered):
                return read()

        return stream, iter(read_chunk, None)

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
                    _, chunks = self._download_stream(
                        _Download(path, root), block_size
                    )
                except ApiRequestError as exc:
                    if not exc._is_media_refusal():
                        raise
                    download = self._readable(path, allow_trashed=True)
                    if not download.export_type and not download.shortcut:
                        raise
                else:
                    return IterStream(chunks)
            _, chunks = self._download_stream(download, block_size)
            return IterStream(chunks)

    def du(self, path, total=True, maxdepth=None, withdirs=False, **kwargs):
        """Bytes used below a path, from one listing of the tree.

        An item that Drive gives no size, such as a shortcut, counts as 0.
        """
        # File and directory keys are distinct even when Drive gives them the same name.
        found = self._find(
            path, maxdepth, withdirs and not total, True, directory_suffix="/"
        )
        if total:
            return sum(entry["size"] or 0 for entry in found.values())
        return {name: entry["size"] or 0 for name, entry in found.items()}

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
            item = self._refuse_drive_root(path, fresh=True)
            if item.get("mimeType") != FOLDER_MIME_TYPE:
                raise NotADirectoryError(
                    errno.ENOTDIR, os.strerror(errno.ENOTDIR), path
                )
            item_id = root

        self._remove(item_id, path, is_folder=True, empty_directory=path)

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

    def _lookup_removal_target(self, path, *, recursive=False):
        """Return the ID, folder flag and any file entry needed for eviction."""
        root, base = self._split_mounted_path(path)
        if not base:
            is_folder = (
                root in _ROOT_ALIASES
                or self._get_root_metadata(path).get("mimeType")
                == FOLDER_MIME_TYPE
            )
            return root, is_folder, None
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
        """Remove files, and with recursive=True whole folders.

        Without a depth limit, check the subtree and remove the folder in
        one request. With a limit, remove files and empty folders through
        that depth and leave folders that still contain children.
        """
        operands = (
            [path] if isinstance(path, (str, os.PathLike)) else list(path)
        )
        # A root named outright is refused before any request.
        checked_root = False
        for operand in operands:
            if (
                self._refuse_drive_root(
                    self._strip_protocol(os.fspath(operand)),
                    fresh=not checked_root,
                )
                is not None
            ):
                checked_root = True
        bounded = maxdepth is not None
        expanded = self.expand_path(
            operands, recursive=recursive and bounded, maxdepth=maxdepth
        )
        items = sorted(
            {
                posixpath.join(*self._split_mounted_path(item)).rstrip("/")
                for item in expanded
            }
        )
        if not checked_root and items and items[0] == self.root:
            self._refuse_drive_root(self.root, fresh=not recursive or bounded)
        if not recursive:
            for item in reversed(items):
                self.rm_file(item)
            return
        if bounded:
            self._rm_bounded(items)
            return
        targets: dict[str, tuple[str, bool, _ListedChild | None]] = {}
        folders: set[str] = set()
        # A folder sorts before what is in it, which goes with the folder.
        for item in items:
            if not folders.isdisjoint(_ancestors(item)):
                continue
            # Like rmdir, refuse a path that two folders share.
            item_id, is_folder, file = self._lookup_removal_target(
                item, recursive=True
            )
            targets.setdefault(item_id, (item, is_folder, file))
            if is_folder:
                folders.add(item)
        for item_id, (item, is_folder, _) in targets.items():
            if is_folder:
                self._check_removable_folder(item_id, item)
        for item_id, (item, is_folder, file) in targets.items():
            self._remove(item_id, item, is_folder=is_folder, file=file)

    def _rm_bounded(self, paths):
        folders = set()
        targets: dict[str, tuple[str, bool, _ListedChild | None]] = {}
        for path in paths:  # expand_path sorts parents before their children.
            if posixpath.dirname(path) in folders:
                # expand_path collapses duplicate names. Inside a selected
                # folder each same-name file is part of its contents.
                _, base = self._split_mounted_path(path)
                match, _ = self._lookup_path(base)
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
                for entry in match.files:
                    targets[entry.id] = (path, False, entry)
                if not match.folders:
                    continue
                item_id, is_folder, file = match.folders[0], True, None
            else:
                item_id, is_folder, file = self._lookup_removal_target(
                    path, recursive=True
                )
            if is_folder:
                self._require_scopes_that_list_everything(path)
                folders.add(path)
            targets[item_id] = (path, is_folder, file)

        for item_id, (path, is_folder, file) in reversed(targets.items()):
            try:
                self._remove(
                    item_id,
                    path,
                    is_folder=is_folder,
                    file=file,
                    empty_directory=path if is_folder else None,
                )
            except _DirectoryNotEmpty:
                # Its remaining children and their ancestors stay in place.
                continue

    def _refuse_drive_root(self, path, *, fresh=False):
        """Raise for a Drive root, else return the metadata of a mount root."""
        root, base = self._split_mounted_path(path)
        if base:
            return None
        if root not in _ROOT_ALIASES:
            metadata = self._get_root_metadata(path, fresh=fresh)
            if metadata.get("driveId") != root:
                return metadata
        raise PermissionError(errno.EPERM, "Cannot remove a Drive root", path)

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
        self._refuse_drive_root(path, fresh=True)
        item_id, is_folder, file = self._lookup_removal_target(path)
        # Like rmdir, a folder is removed only when it is empty.
        self._remove(
            item_id,
            path,
            is_folder=is_folder,
            file=file,
            empty_directory=path if is_folder else None,
        )

    def _remove(
        self, item_id, path, *, is_folder, file=None, empty_directory=None
    ):
        with self._forget_if_gone(
            item_id, path, is_folder=is_folder, file=file
        ):
            self._gdrive_delete_file(item_id, empty_directory=empty_directory)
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

    def _gdrive_delete_file(self, item_id, *, empty_directory=None):
        attempts = count()
        with _unwrap_not_retried():
            _gdrive_retry(
                self._gdrive_delete_once,
                connection_failures=True,
                delete_conflict_retries=0 if self._trash_only else 2,
            )(item_id, empty_directory, attempts)

    def _gdrive_delete_once(self, item_id, empty_directory, attempts):
        # it does not create a file on the remote
        item = self.client.CreateFile({"id": item_id})
        # On a repeat, a 404 means that an earlier attempt deleted the file
        # and its answer was lost.
        done_if_gone = next(attempts) > 0 and not self._trash_only

        if empty_directory is not None:
            try:
                self._check_empty_folder(item_id, empty_directory)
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
                    )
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
