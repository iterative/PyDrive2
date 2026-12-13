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

    def __init__(self, root: str, file_limit: int, folder_limit: int = 50_000):
        self.root = root
        self.folder_limit = folder_limit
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
        # Track cached child counts and LRU order of leaf folders for eviction.
        self._child_counts: dict[str, int] = {}
        self._leaves: OrderedDict[str, None] = OrderedDict()
        # A mutation can leave the set of matching folders uncertain.
        self.incomplete: set[tuple[str, str]] = set()

        # A file with this name matters only when selecting the final item ID.
        self.file_collisions: set[tuple[str, str]] = set()

    def _touch(self, folder_ids):
        for folder_id in folder_ids:
            if folder_id in self._leaves:
                self._leaves.move_to_end(folder_id)

    def _adjust_child_count(
        self, parent: str, delta: int, *, front: bool = False
    ):
        if not delta:
            return
        remaining = self._child_counts.get(parent, 0) + delta
        if remaining > 0:
            self._child_counts[parent] = remaining
            self._leaves.pop(parent, None)
        else:
            self._child_counts.pop(parent, None)
            if parent in self.parents:
                self._leaves[parent] = None
                if front:
                    self._leaves.move_to_end(parent, last=False)

    def _sibling_parents(self, parent: str) -> tuple[str, ...]:
        parts: list[str] = []
        current = parent
        while current != self.root:
            loc = self.parents.get(current)
            if loc is None:
                return ()
            parts.append(loc.name)
            current = loc.parent
        return self._known_folder_parts(reversed(parts)) if parts else ()

    def _discard_empty_for(self, parents, name):
        """An empty sibling is useful only while another parent has this folder."""
        if len(parents) > 1 and not any(
            self.children.get(parent, {}).get(name) for parent in parents
        ):
            for parent in parents:
                self._remove_name(parent, name)

    def _evict_excess(self) -> int | None:
        evicted: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
        max_rev: int | None = None
        while len(self.parents) > self.folder_limit and self._leaves:
            folder_id, _ = self._leaves.popitem(last=False)
            old = self.parents.pop(folder_id)
            if max_rev is None or old.revision > max_rev:
                max_rev = old.revision
            evicted[old.parent, old.name].add(folder_id)
            self._adjust_child_count(old.parent, -1, front=True)
            self._listed_parents.pop(old.parent, None)
            self.known_files.forget_children(folder_id)
            self._listed_parents.pop(folder_id, None)
            self._child_counts.pop(folder_id, None)
            for name in self.children.pop(folder_id, ()):
                self.incomplete.discard((folder_id, name))
                self.file_collisions.discard((folder_id, name))
        if not evicted:
            return None
        emptied: list[tuple[str, str]] = []
        for (parent, name), leaving in evicted.items():
            names = self.children.get(parent)
            if not names or name not in names:
                continue
            self._unlink(parent, name, leaving, adjust_count=False)
            if self.children.get(parent, {}).get(name):
                self.incomplete.add((parent, name))
            elif parent in self.parents:
                emptied.append((parent, name))
        if emptied:
            sibling_cache: dict[str, tuple[str, ...]] = {}
            for parent, name in emptied:
                siblings = sibling_cache.get(parent)
                if siblings is None:
                    siblings = sibling_cache[parent] = self._sibling_parents(
                        parent
                    )
                self._discard_empty_for(siblings, name)
        return max_rev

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
        if not result:
            return None
        self._touch(result)
        return result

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

    def warm_parents(
        self,
        roots,
        maxdepth,
        generation,
        limit: int | None = None,
        *,
        exclude=(),
    ):
        """Include only parents whose contents can contribute to this walk."""
        with self.lock:
            if limit is not None and limit <= 0:
                return {}
            parents: dict[str, None] = {}
            for root in roots:
                if root not in parents:
                    parents[root] = None
                    if limit is not None and len(parents) >= limit:
                        return parents
            if generation != self.generation:
                return parents
            frontier = list(parents)
            depth = 1
            while frontier and (maxdepth is None or depth < maxdepth):
                following = []
                for parent in frontier:
                    for ids in self.children.get(parent, {}).values():
                        for child in ids:
                            if child not in parents and child not in exclude:
                                parents[child] = None
                                if limit is not None and len(parents) >= limit:
                                    return parents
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
        if ids:
            self._adjust_child_count(parent, -len(ids))
        return ids

    def _unlink(self, parent, name, leaving, *, adjust_count: bool = True):
        ids = self.children[parent][name]
        remaining = tuple(i for i in ids if i not in leaving)
        removed = len(ids) - len(remaining)
        if not remaining:
            self.incomplete.discard((parent, name))
            self.file_collisions.discard((parent, name))
            names = self.children[parent]
            del names[name]
            if not names:
                del self.children[parent]
        else:
            self.children[parent][name] = remaining
        if adjust_count and removed:
            self._adjust_child_count(parent, -removed)

    def _drop_subtrees(self, roots):
        pending = list(roots)
        while pending:
            parent = pending.pop()
            self.known_files.forget_children(parent)
            self.parents.pop(parent, None)
            self._listed_parents.pop(parent, None)
            self._child_counts.pop(parent, None)
            self._leaves.pop(parent, None)
            for name, ids in self.children.pop(parent, {}).items():
                self.incomplete.discard((parent, name))
                self.file_collisions.discard((parent, name))
                pending.extend(ids)

    def _known_folder_parts(self, parts, *, verified=False) -> tuple[str, ...]:
        ids: tuple[str, ...] = (self.root,)
        for part in parts:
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

    def _known_folder_ids(self, path, *, verified=False) -> tuple[str, ...]:
        return self._known_folder_parts(
            path.split("/") if path else (), verified=verified
        )

    def has_directory(self, path, mount, *, folders_only=True):
        # One known folder suffices for exists and makedirs. Operations that
        # select a specific Drive ID must resolve all same-name matches.
        with self.lock:
            if mount and not self._known_folder_ids(mount, verified=True):
                return False
            parent_path, _, name = path.rpartition("/")
            parents = self._known_folder_ids(parent_path, verified=True)
            if not folders_only:
                if len(parents) == 1:
                    return bool(
                        self._folders(parents, name, folders_only=False)
                    )
                # A full listing only records file names that collided with a
                # folder in that same listing. A separately listed sibling
                # might contain a file even if its folder map lacks this name.
                folder_revisions: set[int] = set()
                missing_revisions: set[int | None] = set()
                found_ids: list[str] = []
                for parent in parents:
                    edge = (parent, name)
                    if edge in self.file_collisions or edge in self.incomplete:
                        return False
                    ids = self.children.get(parent, {}).get(name)
                    if ids is None:
                        missing_revisions.add(self._listed_parents.get(parent))
                    else:
                        found_ids.extend(ids)
                        folder_revisions.update(
                            self.parents[i].revision for i in ids
                        )
                if folder_revisions and missing_revisions <= folder_revisions:
                    self._touch(found_ids)
                    return True
                return False
            matched = [
                folder_id
                for parent in parents
                if (parent, name) not in self.incomplete
                for folder_id in self.children.get(parent, {}).get(name, ())
            ]
            self._touch(matched)
            return bool(matched)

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
                self._child_counts.clear()
                self._leaves.clear()
                self.incomplete.clear()
                self.file_collisions.clear()
                return
            parents, name = self._parents_of_path(path)
            if not folders_only:
                self.known_files.forget_path(path, parents, name)
            for parent in parents:
                self._listed_parents.pop(parent, None)
                self._drop_subtrees(self._remove_name(parent, name))

    def removed(self, item_id, path):
        """Discard this folder and recheck any same-name siblings."""
        with self.lock:
            self.generation += 1
            if old := self.parents.get(item_id):
                self._unlink(old.parent, old.name, (item_id,))
            self._drop_subtrees([item_id])
            self.known_files.forget_unplaced(path)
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
        parents, name = self._parents_of_path(path)
        self._discard_empty_for(parents, name)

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
            self._adjust_child_count(parent, 1)
            self.parents[item_id] = FolderLocation(
                parent, name, next(self._revisions)
            )
            self._touch((item_id,))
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
                ids = tuple(dict.fromkeys(matches))
                before = previous.get(key, ())
                if before and before != ids:
                    retired.extend(set(before).difference(ids))
                self.children.setdefault(parent, {})[key] = ids
                self._adjust_child_count(parent, len(ids) - len(before))
                location = FolderLocation(parent, key, listing.revision)
                for item_id in ids:
                    self.parents[item_id] = location
                    if not self._child_counts.get(item_id):
                        self._leaves[item_id] = None
                        self._leaves.move_to_end(item_id)
                edge = (parent, key)
                self.incomplete.discard(edge)
                if edge in listing.files:
                    self.file_collisions.add(edge)
                else:
                    self.file_collisions.discard(edge)
        self._drop_subtrees(retired)
        evicted_rev = self._evict_excess()
        # Retired or evicted IDs have no reverse entry left to check against an
        # older result. Any pending read older than an evicted entry or before
        # this observation (when retiring/overlapping) needs that barrier.
        barrier = (
            max(evicted_rev, listing.revision)
            if evicted_rev is not None
            else None
        )
        for pending in self._pending:
            if pending is listing:
                if barrier is None:
                    break
                continue
            if (barrier is not None and pending.revision < barrier) or (
                pending.revision < listing.revision
                and (retired or pending.overlaps(listing.folders, name))
            ):
                pending.generation = None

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
        self._files: OrderedDict[tuple[str, str], _CachedFile] = OrderedDict()

    def add(self, parent, path, file_id: str, mime_type):
        """Remember the lowest known file ID for a parent and name."""
        with self._dirs.lock:
            self._add(
                (parent, path.rpartition("/")[2]), path, file_id, mime_type
            )

    def add_replacement(
        self, parent, path, file_id, mime_type, parents, observed
    ):
        """Remember a replacement unless an overtaken lookup left a lower ID cached."""
        with self._dirs.lock:
            if parents and observed != self.removal_state:
                cached = self.get(parents, path.rpartition("/")[2])
                if cached is not None and (
                    cached.needs_lookup or cached.id < file_id
                ):
                    self.require_lookup(parents, path)
                    return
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
        return self._dirs.generation, self._last_removal

    def discard_item(self, item, *, observed=None):
        return self.discard(
            item.parent,
            item.name,
            file_id=item.id,
            aliases_of=item.id
            if item.ambiguous or item.parent is None
            else None,
            observed=observed,
        )

    def discard(
        self, parent, name, *, file_id=None, aliases_of=None, observed=None
    ):
        """Forget a target and advance a current observation past our own removal."""
        with self._dirs.lock:
            current = observed is not None and observed == self.removal_state
            key = (parent, name)
            known = self._files.get(key)
            if (
                file_id is not None
                and known is not None
                and known.id != file_id
            ):
                # A later lookup learned a different file or requested a recheck.
                current = False
            else:
                self._forget(key)
            if aliases_of is not None:
                # An externally renamed file may still be cached under an old name.
                for key in [
                    k
                    for k, (file_id, _, _) in self._files.items()
                    if file_id == aliases_of
                ]:
                    self._forget(key)
            self.revision += 1
            self._last_removal = self.revision
            return self.removal_state if current else None

    def clear(self):
        # DirectoryCache holds the lock and advances its generation.
        self._files.clear()
        self._by_parent.clear()
        self._unplaced.clear()
