"""Directory edges learned from Drive queries, scoped to one filesystem."""

from collections import OrderedDict, defaultdict
from contextlib import contextmanager
from itertools import count
from threading import RLock
from typing import NamedTuple


class FolderLocation(NamedTuple):
    parent: str
    name: str
    revision: int


class FolderListing:
    """Accumulate one logical listing across all pages and parent batches."""

    def __init__(self, parents, name, generation, revision):
        self.revision = revision
        self.name = name
        self.generation = generation
        self.folders: dict[str, dict[str, list[str]]] = {
            p: {} for p in parents
        }
        self.files: set[tuple[str, str]] = set()
        self.complete = True

    def overlaps(self, parents, name):
        return (
            name is None or self.name is None or self.name == name
        ) and not self.folders.keys().isdisjoint(parents)

    def observe(self, children):
        if not self.complete:
            return
        for child in children:
            if child.parent is None or (
                child.ambiguous and (child.is_folder or len(self.folders) > 1)
            ):
                self.complete = False
                return
            if child.is_folder:
                self.folders[child.parent].setdefault(child.name, []).append(
                    child.id
                )

        if not any(self.folders.values()):
            return

        # A displayed path can span several physical parent folders. Mark the
        # folder edges as well as the file's own edge on a named lookup.
        folder_names = {
            name for names in self.folders.values() for name in names
        }
        colliding = set()
        for child in children:
            if not child.is_folder and child.name in folder_names:
                colliding.add(child.name)
                if self.name is not None:
                    self.files.add((child.parent, child.name))
        if colliding:
            self.files.update(
                (parent, name)
                for parent, names in self.folders.items()
                for name in names.keys() & colliding
            )


class DirectoryCache:
    """Keep children attached to Drive IDs across moves.

    Mutations can invalidate an operation's generation. Reads are ordered by
    when each listing started, including when an ID appears under a new name.
    """

    def __init__(self, root: str, file_limit: int):
        self.root = root
        self.lock = RLock()
        self.known_files = KnownFiles(file_limit, self)
        self.generation = 0
        self._revisions = count()
        # Publication compares overlapping reads in their start order.
        self._pending: dict[FolderListing, None] = {}
        self.children: dict[str, dict[str, tuple[str, ...]]] = {}
        # A full listing accounts for absent folder names under this parent.
        self._listed_parents: dict[str, int] = {}
        # Each child records its parent/name and the revision that placed it.
        self.parents: dict[str, FolderLocation] = {}
        # A mutation can leave the set of matching folders uncertain.
        self.incomplete: set[tuple[str, str]] = set()

        # A file with this name matters only when selecting the final item ID.
        self.file_collisions: set[tuple[str, str]] = set()

    def _folders(self, parents, name, *, folders_only):
        result: list[str] = []
        for parent in parents:
            ids = self.children.get(parent, {}).get(name)
            if ids is None and folders_only and parent in self._listed_parents:
                continue
            edge = (parent, name)
            if (
                ids is None
                or edge in self.incomplete
                or (not folders_only and edge in self.file_collisions)
            ):
                return None
            result.extend(ids)
        return result or None

    def lookup(self, parents, name, generation, *, folders_only):
        with self.lock:
            if generation == self.generation:
                return self._folders(parents, name, folders_only=folders_only)
            return None

    def prefix(self, path, generation, *, folders_only=False):
        parts = path.split("/") if path else []
        folders = [self.root]
        with self.lock:
            if generation != self.generation:
                return "", folders, parts
            for i, name in enumerate(parts):
                found = self._folders(
                    folders,
                    name,
                    folders_only=folders_only or i < len(parts) - 1,
                )
                if not found:
                    return "/".join(parts[:i]), folders, parts[i:]
                folders = found
        return path, folders, []

    def contains(self, path, generation):
        return not self.prefix(path, generation, folders_only=True)[2]

    def warm_parents(self, roots, maxdepth, generation):
        """Include only parents whose contents can contribute to this walk."""
        with self.lock:
            parents = dict.fromkeys(roots)
            if generation != self.generation:
                return parents
            frontier = list(parents)
            depth = 1
            while frontier and (maxdepth is None or depth < maxdepth):
                following = []
                for parent in frontier:
                    for ids in self.children.get(parent, {}).values():
                        for child in ids:
                            if child not in parents:
                                parents[child] = None
                                following.append(child)
                frontier = following
                depth += 1
            return parents

    def _remove_name(self, parent, name):
        self.incomplete.discard((parent, name))
        self.file_collisions.discard((parent, name))
        names = self.children.get(parent)
        if not names:
            return ()
        ids = names.pop(name, ())
        if not names:
            del self.children[parent]
        return ids

    def _unlink(self, parent, name, leaving):
        ids = self.children[parent][name]
        if len(ids) == len(leaving):
            self._remove_name(parent, name)
        else:
            self.children[parent][name] = tuple(
                i for i in ids if i not in leaving
            )

    def _drop_subtrees(self, roots):
        pending = list(roots)
        while pending:
            parent = pending.pop()
            self.known_files.forget_children(parent)
            self.parents.pop(parent, None)
            self._listed_parents.pop(parent, None)
            for name, ids in self.children.pop(parent, {}).items():
                self.incomplete.discard((parent, name))
                self.file_collisions.discard((parent, name))
                pending.extend(ids)

    def _known_folder_ids(self, path, *, verified=False) -> tuple[str, ...]:
        ids: tuple[str, ...] = (self.root,)
        for part in path.split("/") if path else ():
            if len(ids) == 1:
                if verified and (ids[0], part) in self.incomplete:
                    return ()
                ids = self.children.get(ids[0], {}).get(part, ())
            else:
                ids = tuple(
                    child
                    for parent in ids
                    if not verified or (parent, part) not in self.incomplete
                    for child in self.children.get(parent, {}).get(part, ())
                )
            if not ids:
                break
        return ids

    def has_directory(self, path, mount, *, folders_only=True):
        # One known folder suffices for folders_only callers (makedirs, mv).
        # exists() passes folders_only=False so every ancestor sibling must be
        # verified and a colliding lower-ID file is not missed.
        with self.lock:
            if mount and not self._known_folder_ids(mount, verified=True):
                return False
            parent_path, _, name = path.rpartition("/")
            if not folders_only:
                _, parents, remaining = self.prefix(
                    parent_path, self.generation, folders_only=True
                )
                if remaining:
                    return False
                if len(parents) == 1:
                    return bool(
                        self._folders(parents, name, folders_only=False)
                    )
                # A full listing only records file names that collided with a
                # folder in that same listing. A separately listed sibling
                # might contain a file even if its folder map lacks this name.
                folder_revisions: set[int] = set()
                missing_revisions: set[int | None] = set()
                for parent in parents:
                    edge = (parent, name)
                    if edge in self.file_collisions or edge in self.incomplete:
                        return False
                    ids = self.children.get(parent, {}).get(name)
                    if ids is None:
                        missing_revisions.add(self._listed_parents.get(parent))
                    else:
                        folder_revisions.update(
                            self.parents[i].revision for i in ids
                        )
                return (
                    bool(folder_revisions)
                    and missing_revisions <= folder_revisions
                )
            known_parents = self._known_folder_ids(parent_path, verified=True)
            return any(
                (parent, name) not in self.incomplete
                and self.children.get(parent, {}).get(name)
                for parent in known_parents
            )

    def first_child_folder(self, parents, name):
        """Return the lowest known folder ID for this name across the parents."""
        with self.lock:
            return min(
                (
                    folder_id
                    for parent in parents
                    for folder_id in self.children.get(parent, {}).get(
                        name, ()
                    )
                ),
                default=None,
            )

    def _parents_of_path(self, path):
        parent, _, name = path.rpartition("/")
        return self._known_folder_ids(parent), name

    def invalidate(self, path, *, folders_only=False):
        with self.lock:
            self.generation += 1
            if not path:
                self.known_files.clear()
                self.children.clear()
                self._listed_parents.clear()
                self.parents.clear()
                self.incomplete.clear()
                self.file_collisions.clear()
                return
            parents, name = self._parents_of_path(path)
            if not folders_only:
                self.known_files.forget_path(path, parents, name)
            for parent in parents:
                self._listed_parents.pop(parent, None)
                self._drop_subtrees(self._remove_name(parent, name))

    def refresh(self, path):
        """Force re-resolution of path and its ancestors without dropping siblings."""
        with self.lock:
            self.invalidate(path)
            while "/" in path:
                path = path.rpartition("/")[0]
                self._recheck_path(path)

    def removed(self, item_id, path):
        """Discard this folder and recheck any same-name siblings."""
        with self.lock:
            self.generation += 1
            if old := self.parents.get(item_id):
                self._unlink(old.parent, old.name, (item_id,))
            self._drop_subtrees([item_id])
            self.known_files.forget_path(path, *self._parents_of_path(path))
            self._recheck_path(path)

    def _recheck_name(self, parent, name):
        # An uncertain empty match tells us nothing. A surviving folder still
        # anchors its cached descendants while Drive rechecks its siblings.
        if self.children.get(parent, {}).get(name):
            self.incomplete.add((parent, name))
        else:
            self._listed_parents.pop(parent, None)
            self._remove_name(parent, name)

    def _recheck_path(self, path):
        parents, name = self._parents_of_path(path)
        for parent in parents:
            self._recheck_name(parent, name)

    def _discard_empty_siblings(self, path):
        """An empty sibling is useful only while another parent has this folder."""
        parents, name = self._parents_of_path(path)
        if len(parents) > 1 and not any(
            self.children.get(parent, {}).get(name) for parent in parents
        ):
            for parent in parents:
                self._remove_name(parent, name)

    def moved(
        self,
        generation,
        item_id,
        parent,
        source,
        destination,
        *,
        unique_source,
    ):
        """Relink the folder by ID, keeping its descendants warm."""
        name = destination.rpartition("/")[2]
        with self.lock:
            old = self.parents.get(item_id)
            if parent is None and old is not None:
                parent = old.parent
            if (
                generation != self.generation
                or old is None
                or (
                    parent != old.parent
                    and not self._rooted_moves({item_id: parent})
                )
            ):
                self.removed(item_id, source)
                self._recheck_path(destination)
                # A caller can resolve a physical parent through an uncached path.
                if parent is not None:
                    self._recheck_name(parent, name)
                return
            self._unlink(old.parent, old.name, (item_id,))
            names = self.children.setdefault(parent, {})
            names[name] = (*names.get(name, ()), item_id)
            self.parents[item_id] = FolderLocation(
                parent, name, next(self._revisions)
            )
            self.incomplete.add((parent, name))
            self.known_files.move_unplaced(source, destination, unique_source)
            self._discard_empty_siblings(source)
            self.generation += 1

    def created(self, listing, parent, item_id):
        # The empty name lookup and the folder POST share this listing. A
        # concurrent file write can supersede it until the POST has finished.
        with self.lock:
            self._invalidate_pending_reads(
                (parent,), listing.name, keep=listing
            )
            if listing.generation != self.generation:
                self._recheck_name(parent, listing.name)
            self._listed_parents.pop(parent, None)
            listing.folders[parent][listing.name] = [item_id]

    def _invalidate_pending_reads(self, parents, name, *, keep=None):
        for pending in self._pending:
            if pending is not keep and pending.overlaps(parents, name):
                pending.generation = None

    def file_added(self, parent_id, name, *, parent_path):
        with self.lock:
            # A rename can leave the physical parent unchanged without ever
            # requesting its ID. Recheck the name under each possible parent.
            parents = set(self._known_folder_ids(parent_path))
            if parent_id is not None:
                parents.add(parent_id)
            self._invalidate_pending_reads(parents, name)
            for parent in parents:
                if name in self.children.get(parent, {}):
                    self.file_collisions.add((parent, name))

    @contextmanager
    def listing(self, generation, parents, *, name=None):
        with self.lock:
            listing = FolderListing(
                parents, name, generation, next(self._revisions)
            )
            self._pending[listing] = None
        try:
            yield listing
            with self.lock:
                if listing.generation == self.generation:
                    if listing.complete:
                        self._publish(listing)
                    else:
                        for parent in listing.folders:
                            self._listed_parents.pop(parent, None)
        finally:
            with self.lock:
                del self._pending[listing]

    def _publish(self, listing):
        name = listing.name
        # Only publish under parents that are still attached to this root.
        groups = {
            parent: names
            for parent, names in listing.folders.items()
            if parent == self.root or parent in self.parents
        }
        if not self._relink(groups, listing.revision):
            listing.generation = None
            return

        retired = []
        has_folder = any(groups.values())
        for parent, names in groups.items():
            previous = self.children.get(parent, {})
            if name is None:
                self._listed_parents[parent] = listing.revision
                for missing in previous.keys() - names.keys():
                    retired.extend(self._remove_name(parent, missing))
            elif has_folder:
                # An empty sibling matters only when another parent has this folder.
                names.setdefault(name, [])
            else:
                retired.extend(self._remove_name(parent, name))

            for key, matches in names.items():
                ids = tuple(matches)
                before = previous.get(key)
                if before and before != ids:
                    retired.extend(set(before).difference(ids))
                self.children.setdefault(parent, {})[key] = ids
                location = FolderLocation(parent, key, listing.revision)
                for item_id in ids:
                    self.parents[item_id] = location
                edge = (parent, key)
                self.incomplete.discard(edge)
                if edge in listing.files:
                    self.file_collisions.add(edge)
                else:
                    self.file_collisions.discard(edge)
        self._drop_subtrees(retired)
        # Retired IDs have no reverse entry left to check against an older
        # result. Only reads started before this observation need that barrier.
        for older in self._pending:
            if older is listing:
                break
            if retired or older.overlaps(listing.folders, name):
                older.generation = None

    def _rooted_moves(self, moves):
        """Check proposed parent changes together, following each link once."""
        rooted = {self.root}
        for folder in moves:
            path = set()
            while folder not in rooted:
                if folder in path:
                    return False
                path.add(folder)
                if folder in moves:
                    folder = moves[folder]
                elif location := self.parents.get(folder):
                    folder = location.parent
                else:
                    return False
            rooted.update(path)
        return self.root not in moves

    def _relink(self, groups, revision):
        # Unlink moved IDs before pruning absent names. Their children stay
        # attached to the same ID even when an ancestor changes name or parent.
        moved = defaultdict(set)
        new_parents = {}
        for parent, names in groups.items():
            for name, ids in names.items():
                for item_id in ids:
                    old = self.parents.get(item_id)
                    if item_id == self.root or (old and old.parent != parent):
                        new_parents[item_id] = parent
                    if old is not None and (
                        old.parent != parent or old.name != name
                    ):
                        if old.revision > revision:
                            return False
                        moved[old.parent, old.name].add(item_id)
        if new_parents and not self._rooted_moves(new_parents):
            # A partial view of an external move can put a folder below itself.
            self.invalidate("")
            return False
        for (parent, name), leaving in moved.items():
            self._unlink(parent, name, leaving)
        return True


class _CachedFile(NamedTuple):
    id: str | None
    mime_type: str | None
    revision: int


class KnownFile(NamedTuple):
    id: str | None
    mime_type: str | None
    parent: str

    @property
    def needs_lookup(self):
        return self.id is None


class KnownFiles:
    """The latest files written or found by path, by parent ID and name."""

    def __init__(self, limit: int, directories: DirectoryCache):
        self.limit = limit
        self._dirs = directories
        self._by_parent: dict[str, set[str]] = {}
        # A Drive query can resolve a folder without revealing its parent.
        # Keep the spelling used for files outside the cached directory tree.
        self._unplaced: dict[tuple[str, str], str] = {}
        # File additions and removals share a clock with path lookups.
        self.revision = 0
        self._last_removal = 0
        self._creating: set[tuple[str, str]] = set()
        self._files: OrderedDict[tuple[str, str], _CachedFile] = OrderedDict()

    @contextmanager
    def creating(self, parent, name):
        """Track removals during a create by physical parent, even across renames."""
        key = (parent, name)
        with self._dirs.lock:
            self._creating.add(key)
        try:
            yield
        finally:
            with self._dirs.lock:
                self._creating.discard(key)

    def add_created(self, parent, path, file_id, mime_type, generation):
        key = (parent, path.rpartition("/")[2])
        with self._dirs.lock:
            known = self._files.get(key)
            if (
                generation != self._dirs.generation
                or key not in self._creating
                # A concurrent removal may still be waiting to forget the
                # lower ID. Don't let it erase all trace of this new file.
                or (
                    known is not None
                    and known.id is not None
                    and known.id < file_id
                )
            ):
                self.require_lookup([parent], path)
            else:
                self.add(parent, path, file_id, mime_type)

    def add(self, parent, path, file_id: str, mime_type):
        """Remember the lowest known file ID for a parent and name."""
        with self._dirs.lock:
            self._add(
                (parent, path.rpartition("/")[2]), path, file_id, mime_type
            )

    def add_replacement(self, parent, path, file_id, mime_type, observed):
        """Remember a replacement unless a concurrent mutation overtook it."""
        with self._dirs.lock:
            if observed != self.removal_state:
                self.require_lookup([parent], path)
            else:
                self.add(parent, path, file_id, mime_type)

    def require_lookup(self, parents, path):
        """Check these parents again before writing to this path."""
        name = path.rpartition("/")[2]
        with self._dirs.lock:
            for parent in parents:
                self._add((parent, name), path, None, None)

    def found(self, path, match, generation, revision):
        """Publish a lookup unless a folder change or file removal overtook it."""
        name = path.rpartition("/")[2]
        with self._dirs.lock:
            if (
                generation != self._dirs.generation
                or revision < self._last_removal
            ):
                return
            if any(item.parent is None for item in match.files):
                # A placed sibling may have a higher ID than the hidden one.
                self.require_lookup(match.searched, path)
                return
            # Keep files learned since this lookup began.
            for parent in match.searched:
                known = self._files.get((parent, name))
                if known is not None and known.revision <= revision:
                    self._forget((parent, name))
            for item in match.files:
                self._add((item.parent, name), path, item.id, item.mime_type)

    def _add(self, key, path, file_id, mime_type):
        parent, name = key
        known = self._files.get(key)
        if known is None:
            self._by_parent.setdefault(parent, set()).add(name)
        if parent != self._dirs.root and parent not in self._dirs.parents:
            self._unplaced[key] = path
        else:
            self._unplaced.pop(key, None)
        if (
            known is None
            or file_id is None
            or (known.id is not None and file_id < known.id)
        ):
            self.revision += 1
            self._files[key] = _CachedFile(file_id, mime_type, self.revision)
        self._files.move_to_end(key)
        if len(self._files) > self.limit:
            self._forget(next(iter(self._files)))

    def _forget(self, key):
        if self._files.pop(key, None) is not None:
            parent, name = key
            names = self._by_parent[parent]
            names.remove(name)
            if not names:
                del self._by_parent[parent]
            self._unplaced.pop(key, None)

    def forget_children(self, parent):
        # DirectoryCache holds the shared lock while detaching this folder.
        for name in self._by_parent.pop(parent, ()):
            del self._files[parent, name]
            self._unplaced.pop((parent, name), None)

    def forget_path(self, path, parents, name):
        for parent in parents:
            self._forget((parent, name))
        self.forget_unplaced(path)

    def move_unplaced(self, source, destination, unique_source):
        """Update stored spellings below a folder whose descendants lack parent edges."""
        for key, path in list(self._unplaced.items()):
            if path.startswith(source + "/"):
                if unique_source:
                    self._unplaced[key] = destination + path[len(source) :]
                else:
                    # The same spelling could belong to a folder left behind.
                    self._forget(key)

    def forget_unplaced(self, path):
        prefix = path + "/"
        for key in [
            key
            for key, location in self._unplaced.items()
            if location == path or location.startswith(prefix)
        ]:
            self._forget(key)

    def get(self, parents, name):
        """Return (ID, type, parent). A missing ID requests a fresh lookup."""
        found: list[KnownFile] = []
        with self._dirs.lock:
            for parent in parents:
                key = (parent, name)
                if key in self._files:
                    self._files.move_to_end(key)
                    file_id, mime_type, _ = self._files[key]
                    if file_id is None:
                        return KnownFile(None, None, parent)
                    found.append(KnownFile(file_id, mime_type, parent))
        return min(found, default=None)

    @property
    def removal_state(self):
        """Identify the last invalidation and removal seen by a replacement."""
        with self._dirs.lock:
            return self._dirs.generation, self._last_removal

    def _is_current_removal(self, parent, name, file_id, observed):
        if observed is None or observed != self.removal_state:
            return False
        known = self._files.get((parent, name))
        return file_id is None or known is None or known.id == file_id

    def discard_from_match(
        self, item, path, match, *, match_observed, observed=None
    ):
        """Forget a removed or moved file and preserve surviving duplicates."""
        with self._dirs.lock:
            if item.parent is None or item.ambiguous:
                # Drive did not identify a unique parent.
                self._creating.difference_update(
                    [k for k in self._creating if k[1] == item.name]
                )
            else:
                self._creating.discard((item.parent, item.name))
            match_current = self._is_current_removal(
                item.parent, item.name, item.id, match_observed
            )
            result = self.discard(
                item.parent,
                item.name,
                file_id=item.id,
                observed=observed,
                aliases_of=item.id
                if item.ambiguous or item.parent is None or not match_current
                else None,
            )
            if match is None:
                # A listed ID bypasses found(). A different cached ID may
                # belong to a file that moved before its replacement was removed.
                if (item.parent, item.name) in self._files:
                    self.require_lookup([item.parent], path)
                return result
            survivors = [other for other in match.files if other.id != item.id]
            if not survivors:
                return result
            if match_current and all(
                other.parent is not None for other in survivors
            ):
                for other in survivors:
                    self.add(other.parent, path, other.id, other.mime_type)
            else:
                self.require_lookup(match.searched, path)
            return result

    def discard(
        self,
        parent,
        name,
        *,
        file_id=None,
        aliases_of=None,
        keep_name=None,
        observed=None,
    ):
        """Forget a target and advance a current observation past our own removal."""
        with self._dirs.lock:
            current = self._is_current_removal(parent, name, file_id, observed)
            key = (parent, name)
            known = self._files.get(key)
            if file_id is None or known is None or known.id == file_id:
                self._forget(key)
            if aliases_of is not None:
                # An externally renamed file may still be cached under an old name.
                for key in [
                    k
                    for k, (cached_id, _, _) in self._files.items()
                    if cached_id == aliases_of and k[1] != keep_name
                ]:
                    # A concurrent move may have given this file a new name.
                    self.require_lookup(
                        [key[0]], self._unplaced.get(key, key[1])
                    )
            self.revision += 1
            self._last_removal = self.revision
            return self.removal_state if current else None

    def clear(self):
        # DirectoryCache holds the lock and advances its generation.
        self._files.clear()
        self._by_parent.clear()
        self._unplaced.clear()
