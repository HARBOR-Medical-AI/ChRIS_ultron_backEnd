import abc
import contextlib
from concurrent.futures import (
    FIRST_COMPLETED,
    FIRST_EXCEPTION,
    Future,
    ThreadPoolExecutor,
    wait,
)
from typing import (
    AnyStr,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    override,
)


class StorageObject(NamedTuple):
    """An object in storage: its path and its size in bytes."""

    path: str
    size: int


class IrregularFile(StorageObject):
    """A thing a filesystem walk meets that is neither a regular file nor a folder.

    It may be a symbolic link (whatever it points to), a FIFO, a socket or a device. It
    is no object, and only ``walk(..., irregular=True)`` yields one. Its size is its
    own: a link's is the length of the path it holds.
    """

    __slots__ = ()


def sanitized_name(name: str) -> str:
    """Return a file or folder name as ChRIS names it, without its commas."""
    name = name.replace(",", "")
    # the empty string when nothing but white space is left
    return name if name.strip() else ""


def is_plain_path(path: str) -> bool:
    """Return whether a path is plain: no name in it is empty, '.' or '..'."""
    # So a plain path neither starts nor ends with a slash. It names the same place on
    # every storage, while '..' names the folder above only on a filesystem.
    return all(name not in ("", ".", "..") for name in path.split("/"))


def in_tree(path: str, folder: str) -> bool:
    """Return whether a path is a given folder or a path under it."""
    # a/data/x is in the tree of a/data, but a/data_2/x is not
    folder = folder.rstrip("/")
    return path.rstrip("/") == folder or path.startswith(folder + "/")


def tree_relative(path: str, folder: str) -> Optional[str]:
    """Return a path relative to a folder it is below, or None."""
    # x/y for a/data/x/y in a/data. None for the folder itself, and for a path outside
    # its tree such as a/data_old/x.
    folder, path = folder.rstrip("/"), path.rstrip("/")
    return path[len(folder) + 1 :] if path.startswith(folder + "/") else None


def sanitized_path(path: str) -> str:
    """Return a path as ChRIS names it, each of its names sanitized."""
    # The path is relative to the folder whose objects are sanitized.
    # StorageManager.sanitize_obj_names renames objects to these paths.
    names = [sanitized_name(name) for name in path.split("/")]

    if not names[-1]:
        return ""  # the object's own name comes out empty: it is deleted
    return "/".join(name for name in names if name)  # empty folder names left out


def each_at_once(function: Callable, items: Iterable[tuple], workers: int) -> None:
    """Call ``function(*item)`` for each of ``items``, on ``workers`` threads.

    ``items`` may be a generator of any length. At most twice as many items as threads
    are submitted and not done at any time. A call that raises stops it: the calls not
    started are cancelled, and those already running are waited for. Then its
    exception is raised. An exception raised by ``items``, or in the calling thread
    while it waits (a task's soft time limit), stops it the same way. It too is raised
    only once the running calls have ended, so that nothing they do comes after it.
    """
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending: Set[Future] = set()
        try:
            for item in items:
                if len(pending) >= 2 * workers:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    _raise_failure(done)
                pending.add(pool.submit(function, *item))
            done, pending = wait(pending, return_when=FIRST_EXCEPTION)
            _raise_failure(done)
        except BaseException:
            for future in pending:
                future.cancel()
            raise


def _raise_failure(done: Set[Future]) -> None:
    """Raise the exception of a finished call that raised, if any did."""
    for future in done:
        future.result()


class StorageManager(abc.ABC):
    """Interface between ChRIS and its file storage backend.

    ``StorageManager`` methods implement helper functions for browsing stored files and
    retrieving file data. These functions are analogous to ``ls``, ``stat``, and
    ``cat`` commands.

    A path names an object or a folder on every backend, as on a filesystem. The
    operations on paths reach the object at the path and the objects under the folder
    it names. That holds for ls and path_exists, and for copy_path, move_path and
    delete_path. They never reach the objects of a sibling whose name only starts with
    it (``a/data_2`` beside ``a/data``). A path that ends with a slash names a folder
    only, and the empty path names nothing.
    """

    @abc.abstractmethod
    def create_container(self) -> None:
        """Create the container where all ChRIS file data is to be stored.

        For Swift, a container is... a container. For S3, a container is a bucket.

        For a plain filesystem, a container is simply the top-level/parent directory.
        """
        ...

    @abc.abstractmethod
    def ls(self, path: str, limit: Optional[int] = None) -> List[str]:
        """Return the object at ``path`` and the objects under the folder ``path``.

        With ``limit`` (1 or more), it returns that many at most, in no given order. The
        listing stops there, however many there are.
        """
        ...

    @abc.abstractmethod
    def tree(self, path: str) -> Iterator[StorageObject]:
        """Yield what ``ls(path)`` lists, with sizes, as the listing reads them.

        These are the object at ``path`` and the objects under the folder ``path``.
        Swift and S3 leave out every key that ends with a slash (the marker of a
        folder), as ``walk`` does.
        """
        ...

    @abc.abstractmethod
    def walk(self, folder: str, *, irregular: bool = False) -> Iterator[StorageObject]:
        """Yield every object under ``folder`` with its size, in no given order.

        It goes as the listing goes. It holds a page of the listing at a time, not every
        object. On a filesystem, it holds the list of folders still to read. Unlike
        ``ls``, it leaves out an object at ``folder`` itself. Swift and S3 leave out the
        markers of empty folders (keys ending in ``/``). A filesystem leaves out what is
        neither a regular file nor a folder. With ``irregular`` it yields that too, as
        an ``IrregularFile``, which is not an object. Object storage ignores the flag.
        """
        ...

    @abc.abstractmethod
    def path_exists(self, path: str) -> bool:
        """Return whether an object is at ``path`` or under the folder ``path``."""
        ...

    def crosses_link(self, path: str) -> bool:
        """Return whether a symbolic link is at a path or above it."""
        # What is stored there would land where the link points. Only filesystem storage
        # has symbolic links: a plugin's output holds those it wrote until its
        # registration deletes them. Object storage answers False, without a request.
        return False

    @abc.abstractmethod
    def obj_exists(self, file_path: str) -> bool:
        """Return whether the given path is an existing file."""
        ...

    def upload_obj(
        self, file_path: str, contents: AnyStr, content_type: Optional[str] = None
    ) -> None:
        """Upload file data to the storage service.

        :param file_path: file path to upload to
        :param contents: file data
        :param content_type: optional media type, e.g. "text/plain"
        """
        ...

    @abc.abstractmethod
    def download_obj(self, file_path: str) -> bytes:
        """Download file data from the storage service."""
        ...

    def copy_obj(self, src: str, dst: str) -> None:
        """Copy file data to a new path.

        Implementations may create links or shallow copies instead, for efficiency.
        """
        ...

    def copy_objs(self, pairs: Iterable[Tuple[str, str]]) -> None:
        """Copy each (source, destination) pair, one at a time."""
        # A copy that fails raises, and the pairs after it might not be copied. The
        # managers copy faster than one at a time where they can.
        for src, dst in pairs:
            self.copy_obj(src, dst)

    def delete_obj(self, file_path: str) -> None:
        """Delete the object at ``file_path``.

        One that is not there counts as deleted (by another task, say). That is no
        error, and no request is made again for it.
        """
        ...

    def is_missing(self, error: Exception) -> bool:
        """Return whether an error of this manager says that an object is not there."""
        # a filesystem's FileNotFoundError: Swift and S3 say it their own way
        return isinstance(error, FileNotFoundError)

    def copy_path(self, src: str, dst: str) -> None:
        """Copy the object at ``src``, or the folder ``src``, to ``dst``.

        What is not there is nothing to copy: no error.
        """
        ...

    def move_path(self, src: str, dst: str) -> None:
        """Move the object at ``src``, or the folder ``src``, to ``dst``.

        What is not there (a folder never written to, say) is nothing to move: no error.
        """
        ...

    def delete_path(self, path: str) -> None:
        """Delete the object at ``path`` and every object under the folder ``path``.

        What is not there counts as deleted: no error.
        """
        ...

    def sanitize_obj_names(self, path: str) -> Dict[str, str]:
        """Remove commas from the names of all files and folders under the input path.

        It handles special cases:

        - Files with names that only contain commas and white spaces are deleted.
        - Folders with names that only contain commas and white spaces are removed
          after moving their contents to the parent folder.

        Returns a dictionary that only contains the modified file paths. Keys are the
        original file paths and values are the new file paths. Deleted files have
        the empty string as their value.

        Objects have no folders to rename: each object whose path changes
        (``sanitized_path``) is copied to its new path and deleted. An object that a
        listing shows but that is not there (``is_missing``) is taken as renamed
        already. Another task renamed it, or deleted it a moment before the listing.
        """
        folder = path.rstrip("/")
        changes = {}

        for obj in self.walk(folder):
            relative = obj.path[len(folder) + 1 :]
            new = sanitized_path(relative)

            if new != relative:
                changes[obj.path] = f"{folder}/{new}" if new else ""

        for old, new in changes.items():  # once listed: a listing may meet a new path
            try:
                if new:
                    self.copy_obj(old, new)
                self.delete_obj(old)
            except Exception as error:
                if not self.is_missing(error):
                    raise
        return changes


class ObjectStorageManager(StorageManager):
    """What Swift and S3 do alike.

    They list objects by a raw prefix of their names. So the listing of ``a/data``
    holds the objects of ``a/data_2`` too. The operations on paths list a path's
    objects with ``_tree``, which keeps to the path.
    """

    #: how many copies ``copy_objs`` asks the service for at once
    COPY_THREADS = 8

    @abc.abstractmethod
    def _objects(
        self, prefix: str, limit: Optional[int] = None
    ) -> Iterator[StorageObject]:
        """Yield every object whose name starts with ``prefix``, with its size.

        They come in the order of their names, ``limit`` of them at most when given. A
        page of a listing is read at a time.
        """
        ...

    def _tree(self, path: str, limit: Optional[int] = None) -> Iterator[StorageObject]:
        """Yield the object at ``path``, then the objects under the folder ``path``.

        It yields ``limit`` of them at most. Swift and S3 list names in their binary
        order, where a name comes before every longer name that starts with it. So a
        listing of one object by the prefix ``path`` holds the object at ``path`` when
        there is one. A ``path`` that ends with a slash names the folder only.
        """
        folder = path.rstrip("/")
        if not folder:
            return

        if path == folder:
            first = next(self._objects(folder, 1), None)

            if first is not None and first.path == folder:
                yield first
                if limit is not None:
                    limit -= 1

        if limit is None or limit > 0:
            yield from self._objects(folder + "/", limit)

    @override
    def ls(self, path: str, limit: Optional[int] = None) -> List[str]:
        return [obj.path for obj in self._tree(path, limit)]

    @override
    def tree(self, path: str) -> Iterator[StorageObject]:
        return (obj for obj in self._tree(path) if not obj.path.endswith("/"))

    @override
    def walk(self, folder: str, *, irregular: bool = False) -> Iterator[StorageObject]:
        for obj in self._objects(folder.rstrip("/") + "/"):
            if not obj.path.endswith("/"):  # not the marker of a folder
                yield obj

    @override
    def path_exists(self, path: str) -> bool:
        return next(self._tree(path, 1), None) is not None

    @override
    def copy_objs(self, pairs: Iterable[Tuple[str, str]]) -> None:
        """Copy each (source, destination) pair, several at once."""
        # The service copies the bytes itself, so a copy's time is spent waiting on one
        # request. Several requests in flight finish the copies sooner.
        with self._copier() as copy:
            # Each thread copies with what _copier gives it. A copy that fails is raised
            # once the copies already running end. The pairs not started are not copied.
            each_at_once(copy, pairs, self.COPY_THREADS)

    @contextlib.contextmanager
    def _copier(self) -> Iterator[Callable[[str, str], None]]:
        """Yield the callable that copies a pair in the threads of ``copy_objs``."""
        # copy_obj, for a manager whose client the threads may share
        yield self.copy_obj

    @override
    def copy_path(self, src: str, dst: str) -> None:
        self.copy_objs(self._renamed(src, dst))

    @override
    def move_path(self, src: str, dst: str) -> None:
        for path, new_path in self._renamed(src, dst):
            self.copy_obj(path, new_path)
            self.delete_obj(path)

    @override
    def delete_path(self, path: str) -> None:
        for obj in self._tree(path):
            self.delete_obj(obj.path)

    def _renamed(self, src: str, dst: str) -> List[Tuple[str, str]]:
        """Pair each object at or under a source with its path under a destination."""
        # All are listed first: a copy may land where the listing has yet to go.
        old, new = src.rstrip("/"), dst.rstrip("/")
        return [(obj.path, new + obj.path[len(old) :]) for obj in self._tree(src)]
