"""Registration of a tree of storage objects as DB rows, in batches whatever its size.

The rows are the tree's folders (``ChrisFolder``), files (``ChrisFile`` or a proxy of
it) and link files (``ChrisLinkFile``).

- ``FolderIndex`` maps the folders of one tree to their ids. It creates the missing ones
  level by level.
- ``FileRegistrar`` takes the files one at a time, as a storage walk yields them. It
  inserts them a batch at a time, each batch committed on its own.
- ``LinkFileRegistrar`` does the same for link files, whose objects it writes.
- ``BatchSizer`` sizes the batches by the time the last insert took.
- ``registered_path`` gives the path a file is registered under, relative to its tree.
  It gives the empty string, so no row, for a link file. The registration of a plugin's
  output deletes those the plugin wrote, and those CUBE writes get their rows from
  ``LinkFileRegistrar``.

They know nothing of plugin instances. The registration of a plugin instance's output
uses them, and so can any other registration of a tree of objects.
"""

import time
from collections import defaultdict
from typing import Callable, Dict, Iterable, List, Optional, Set

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import Q

from core.models import ChrisFile, ChrisFolder, ChrisLinkFile
from core.storage import StorageManager, is_plain_path, sanitized_path


class BatchSizer:
    """The size of the next insert, by the time the last one took.

    ``size`` is how many rows the next insert takes. It is as many as one statement
    inserts in ``target`` seconds, at the rate of the last insert of ``least`` rows or
    more (``took``). It stays between ``least`` and ``most`` rows, and at most twice the
    last size. The time of a smaller insert (a batch's few new folders) is mostly round
    trips to the database. That says little about the rate of a large one.

    Why by time: PostgreSQL logs every statement slower than
    ``log_min_duration_statement`` (1 s in ``postgres/cube.conf``). Django binds a bulk
    insert's values in the client, so a slow insert lands in the log with every path in
    it. Inserts run at very different rates: 37 µs a row into a small table, 200 µs into
    a large one under load. So a fixed number of rows is either too many for one or too
    few for the other.
    """

    def __init__(
        self,
        first: int = 1000,
        *,
        target: float = 0.25,
        least: int = 250,
        most: int = 5000,
    ):
        self.size = first
        self.target, self.least, self.most = target, least, most

    def took(self, rows: int, seconds: float) -> None:
        """Size the next batch after an insert of ``rows`` rows in ``seconds``."""
        if rows < self.least:
            return
        rate = rows / max(seconds, 1e-6)
        self.size = int(
            max(self.least, min(self.most, 2 * self.size, rate * self.target))
        )


def insert_rows(
    model: type[ChrisFile | ChrisFolder | ChrisLinkFile], rows: list, sizer: BatchSizer
) -> None:
    """Insert ``rows`` of ``model`` in one statement, timed for ``sizer``.

    Rows that are there already (another run inserted them) are left as they are. The
    plain INSERT fails on them, waiting first for the other run's transaction to end if
    it is still open. Then the insert runs again, skipping them. The plain INSERT comes
    first because one that skips conflicting rows checks every row before writing it.
    That makes the insert of a large batch about three-quarters longer.
    """
    started = time.monotonic()
    try:
        with transaction.atomic():
            model.objects.bulk_create(rows)
    except IntegrityError:
        model.objects.bulk_create(rows, ignore_conflicts=True)
    sizer.took(len(rows), time.monotonic() - started)


def parent_path(path: str) -> str:
    """Return the path of the folder that holds a file or folder."""
    return path.rpartition("/")[0]


def registered_path(path: str) -> str:
    """Return the path a file is registered under in its tree, or the empty string."""
    # A file whose own name is only commas and white space comes out empty. Renaming
    # deletes it, so it gets no row. Such a folder name is just left out.
    path = sanitized_path(path)
    # No row for a link file, nor for a '.' or '..' name, which no row may have. The
    # rows are inserted in bulk, without the check of ChrisFile.save.
    if path and is_plain_path(path) and not path.endswith(".chrislink"):
        return path
    return ""


class FolderIndex:
    """The ids of the folders of the tree at ``root`` by path, read with one query.

    Its ``ensure`` creates the folders that are missing, owned by ``owner``. It creates
    a level of the tree at a time, in statements that ``sizer`` sizes.
    ``ChrisFolder.save`` instead creates a folder's missing ancestors one by one.
    """

    def __init__(
        self, root: str, owner: User, sizer: Optional[BatchSizer] = None
    ) -> None:
        self.root, self.owner = root, owner
        self.sizer = sizer if sizer is not None else BatchSizer()
        self._prefix = root + "/"

        self._ids = dict(
            ChrisFolder.objects.filter(Q(path=root) | Q(path__startswith=self._prefix))
            .order_by()
            .values_list("path", "id")
        )

        if root not in self._ids:  # creates its missing ancestors too
            (folder, _) = ChrisFolder.objects.get_or_create(
                path=root, defaults={"owner": owner}
            )
            self._ids[root] = folder.id

    def __len__(self) -> int:
        return len(self._ids)

    def id(self, path: str) -> int:
        """Return the id of a folder that the index has (see ``ensure``)."""
        return self._ids[path]

    def ensure(self, paths: Iterable[str]) -> None:
        """Create the missing folders at ``paths`` and their missing ancestors.

        They are created level by level from the root. Each level's folders go in
        statements of their own, sorted by path. Folders another run created meanwhile
        are taken as they are.
        """
        missing = set()

        for path in paths:
            while path not in self._ids and path not in missing:
                if not path.startswith(self._prefix):
                    raise ValueError(f"{path} is not under {self.root}")

                missing.add(path)
                path = parent_path(path)

        levels = defaultdict(list)
        for path in missing:
            levels[path.count("/")].append(path)

        for depth in sorted(levels):
            level = sorted(levels[depth])
            start = 0

            while start < len(level):  # the sizer sizes each statement after the last
                end = start + self.sizer.size
                self._create(level[start:end])
                start = end

    def _create(self, paths: list) -> None:
        rows = [
            ChrisFolder(
                path=path, owner=self.owner, parent_id=self._ids[parent_path(path)]
            )
            for path in paths
        ]
        insert_rows(ChrisFolder, rows, self.sizer)

        if all(row.id is not None for row in rows):
            self._ids.update((row.path, row.id) for row in rows)
        else:  # some were there already: the rows skipped have no id
            self._ids.update(
                ChrisFolder.objects.filter(path__in=paths)
                .order_by()
                .values_list("path", "id")
            )


class Stopped(Exception):
    """Raised to stop a registration that must write nothing more.

    ``FileRegistrar`` raises it when its ``should_stop`` says so before a batch.
    """


class FileRegistrar:
    """Register the files of a tree as rows of ``model``, owned by ``owner``.

    The tree is that of ``folders``, and ``model`` is ``ChrisFile`` or a proxy of it.
    The files are given one at a time with ``add``, as a storage walk yields them. They
    are inserted a batch at a time, the last one by ``close``. A batch is
    ``folders.sizer``'s size unless another ``sizer`` is given. Each is one statement
    committed on its own, after its folders (``FolderIndex.ensure``). Its files are
    sorted by path: two registrations of one tree at once lock their rows in one order.

    ``should_stop`` is asked before each batch, which raises ``Stopped`` instead when it
    answers true, so the registration writes nothing more. With ``resume`` each batch
    leaves out the files that have a row already, which an earlier registration of the
    tree that did not finish inserted. Only the files whose caller did not say whether
    they have a row (``add``'s ``row``) are asked about, in one query a batch. A file
    whose caller says it has a row is left out, resumed or not.

    ``files`` and ``bytes`` count the files of the batches written, registered by this
    registration or an earlier one.
    """

    def __init__(
        self,
        model: type[ChrisFile],
        owner: User,
        folders: FolderIndex,
        *,
        resume: bool = False,
        should_stop: Optional[Callable[[], bool]] = None,
        sizer: Optional[BatchSizer] = None,
    ) -> None:
        self.model, self.owner, self.folders = model, owner, folders
        self.resume, self.should_stop = resume, should_stop
        self.sizer = sizer if sizer is not None else folders.sizer
        self.files = self.bytes = 0
        self._batch: list = []

    def add(self, path: str, size: int, *, row: Optional[bool] = None) -> None:
        """Register a file and its size in bytes, with the batch it fills."""
        # row says whether the file has a row already, when the caller knows
        self._batch.append((path, size, row))

        if len(self._batch) >= self.sizer.size:
            self.flush()

    def close(self) -> None:
        """Register the files of the batch still open."""
        self.flush()

    def flush(self) -> None:
        """Register the files of the batch so far, if any."""
        if not self._batch:
            return

        batch, self._batch = sorted(self._batch, key=lambda entry: entry[0]), []
        if self.should_stop is not None and self.should_stop():
            raise Stopped()

        self.folders.ensure({parent_path(path) for path, _, _ in batch})
        paths = [path for path, _, row in batch if not row]

        if self.resume:
            unknown = [path for path, _, row in batch if row is None]
            registered = self.registered(unknown) if unknown else set()
            paths = [path for path in paths if path not in registered]

        if paths:
            rows = [
                self.model(
                    fname=path,
                    owner=self.owner,
                    parent_folder_id=self.folders.id(parent_path(path)),
                )
                for path in paths
            ]
            insert_rows(self.model, rows, self.sizer)

        self.files += len(batch)
        self.bytes += sum(size for _, size, _ in batch)

    @staticmethod
    def registered(paths: List[str]) -> Set[str]:
        """Return the files among some paths that have a row already."""
        return set(
            ChrisFile.objects.filter(fname__in=paths)
            .order_by()
            .values_list("fname", flat=True)
        )


class LinkFileRegistrar:
    """Register link files in the tree of ``folders`` as ``ChrisLinkFile`` rows.

    They are owned by ``owner``. ``add(fname, path)`` gives one: the link file's own
    path and the path it links. They are registered a batch at a time, as by
    ``FileRegistrar``. First each object is written in ``storage``, holding the path it
    links (``ChrisLinkFile.write_object``). Then come the batch's folders and rows. A
    link file given again is written and counted once.

    A link file that has a row already keeps the row: an earlier registration of the
    tree that did not finish inserted it. Its object is written again, since a remote
    may have deleted it. ``ValueError`` is raised:

    - when that row links another path, before any object of the batch is written
      (unless another run inserted the row meanwhile);
    - when one link file is given with two paths (two paths whose link files are named
      alike);
    - when the path of a link file is not plain (``is_plain_path``).

    A crash between the writes of a batch's objects and the insert of its rows leaves
    objects without rows. The next registration of a plugin's output deletes them
    before it writes them again.

    ``should_stop`` is asked before each batch, as by ``FileRegistrar``. ``files`` and
    ``bytes`` count the link files written and the bytes of their objects.
    """

    def __init__(
        self,
        owner: User,
        folders: FolderIndex,
        storage: StorageManager,
        *,
        should_stop: Optional[Callable[[], bool]] = None,
        sizer: Optional[BatchSizer] = None,
    ) -> None:
        self.owner, self.folders, self.storage = owner, folders, storage
        self.should_stop = should_stop
        self.sizer = sizer if sizer is not None else folders.sizer
        self.files = self.bytes = 0
        self._batch: Dict[str, str] = {}
        # the path each link file already written links, by link file
        self._written: Dict[str, str] = {}

    def add(self, fname: str, path: str) -> None:
        """Register the link file at ``fname`` to ``path``, with the batch it fills."""
        if not is_plain_path(fname):
            raise ValueError(f"The path '{fname}' is not plain.")

        written = fname in self._written
        linked = (
            self._written[fname] if written else self._batch.setdefault(fname, path)
        )

        if linked != path:
            raise ValueError(f"{fname} links {linked}, not {path}")

        if not written and len(self._batch) >= self.sizer.size:
            self.flush()

    def close(self) -> None:
        """Register the link files of the batch still open."""
        self.flush()

    def flush(self) -> None:
        """Register the link files of the batch so far, if any."""
        if not self._batch:
            return

        batch, self._batch = dict(sorted(self._batch.items())), {}

        if self.should_stop is not None and self.should_stop():
            raise Stopped()

        registered = self._linked(batch)
        for fname, path in batch.items():
            ChrisLinkFile.write_object(self.storage, fname, path)

        new = [fname for fname in batch if fname not in registered]
        self.folders.ensure({parent_path(fname) for fname in new})
        rows = [
            ChrisLinkFile(
                path=batch[fname],
                fname=fname,
                owner=self.owner,
                parent_folder_id=self.folders.id(parent_path(fname)),
            )
            for fname in new
        ]

        if rows:
            insert_rows(ChrisLinkFile, rows, self.sizer)
            if not all(row.id is not None for row in rows):  # another run inserted some
                self._linked({fname: batch[fname] for fname in new})

        self._written.update(batch)
        self.files += len(batch)
        self.bytes += sum(len(path.encode()) for path in batch.values())

    @staticmethod
    def _linked(batch: Dict[str, str]) -> Dict[str, str]:
        """Return what each link file of ``batch`` with a row links, by link file.

        Raise ``ValueError`` when a row links another path than the one ``batch`` gives.
        """
        registered = dict(
            ChrisLinkFile.objects.filter(fname__in=list(batch))
            .order_by()
            .values_list("fname", "path")
        )

        for fname, path in registered.items():
            if path != batch[fname]:
                raise ValueError(f"{fname} links {path}, not {batch[fname]}")
        return registered
