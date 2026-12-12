import errno
from itertools import islice
import os
from pathlib import Path
import shutil
import stat
from typing import Union, List, Dict, AnyStr, Iterator, Optional, Set, Tuple, override

from core.storage.storagemanager import (
    StorageManager,
    StorageObject,
    IrregularFile,
    sanitized_name,
    sanitized_path,
)

#: what an ``lstat`` raises when nothing is at the path: a name missing or too long, or
#: something on the way that is not a folder
_ABSENT = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG, errno.ELOOP})


def _raise_unless_missing(function, path, error):
    """The ``onexc`` handler of ``shutil.rmtree``: an error that says that what it deletes
    is gone already (another task deleted it) is ignored, any other is raised.
    """
    if not isinstance(error, FileNotFoundError):
        raise error


def _lstat(path: str | os.PathLike[str]) -> Optional[os.stat_result]:
    """The ``lstat`` of what is at ``path`` (a symbolic link's own) or None when nothing is
    there (``_ABSENT``).
    """
    try:
        return os.lstat(path)
    except OSError as e:
        if e.errno in _ABSENT:
            return None
        raise


def _mode(path: str | os.PathLike[str]) -> Optional[int]:
    """The type and permissions (``st_mode``) of what is at ``path``, a symbolic link's own
    (``lstat``), or None when nothing is there (``_ABSENT``).
    """
    info = _lstat(path)
    return None if info is None else info.st_mode


def _irregular_names(folder, names):
    """The names in ``folder`` that ``shutil.copytree`` leaves out (its ``ignore``): what is
    neither a regular file nor a folder, a symbolic link say, which is no object.
    """
    ignored = set()
    for name in names:
        mode = _mode(os.path.join(folder, name))
        if mode is None or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            ignored.add(name)
    return ignored


class FilesystemManager(StorageManager):
    """The simplest manager, something everyone has.

    ``FilesystemManager`` is for storing files on disk as-is, no magic involved.
    More technically, ``FilesystemManager`` methods adapt method calls of ``pathlib`` to
    the ``StoreManager`` interface.

    This code can be used as a reference for how to implement ``StorageManager``
    for other file storage services.

    An object is a regular file. A symbolic link is never one, whatever it points to: a
    plugin can write one pointing anywhere, another user's files included (the
    registration of an output deletes those it finds). No listing yields a link as an
    object, no operation goes through one on its way (``crosses_link``), and none opens
    one as the file. A FIFO, a socket or a device is no object either.
    """

    def __init__(self, base: Union[str, Path]):
        self.__base = Path(base)
        self.__base_name = str(self.__base)
        # the folders found to have no symbolic link at them or above, each checked once
        # in the life of the manager (a job's, a request's), sources and destinations
        # alike. This relies on none of them being swapped for a symbolic link later: a
        # plugin writes links in its own output only, which its registration reads once
        # the plugin has ended, and an assembly reads no output whose plugin CUBE counts
        # as possibly running (may_write_output, LinkTargets)
        self.__unlinked_folders: Set[str] = set()

    @override
    def create_container(self) -> None:
        self.__base.mkdir(exist_ok=True, parents=True)

    @override
    def ls(self, path: str, limit: Optional[int] = None) -> List[str]:
        named = self.__named(path)
        if named is None:
            return []

        if self.obj_exists(path.strip("/")):
            return [path.strip("/")]

        files = (
            name
            for name, entry in self.__entries(path.strip("/"))
            if entry.is_file(follow_symlinks=False)
        )
        return list(islice(files, limit))

    @override
    def tree(self, path: str) -> Iterator[StorageObject]:
        named = self.__named(path)
        info = None if named is None else _lstat(named)

        if info is None:
            return

        if stat.S_ISREG(info.st_mode):
            yield StorageObject(path.strip("/"), info.st_size)
        elif stat.S_ISDIR(info.st_mode):
            yield from self.walk(path.strip("/"))

    @override
    def walk(self, folder: str, *, irregular: bool = False) -> Iterator[StorageObject]:
        for path, entry in self.__entries(folder):
            regular = entry.is_file(follow_symlinks=False)

            if regular or irregular:
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                except FileNotFoundError:  # deleted since its folder was read
                    continue
                yield (
                    StorageObject(path, size) if regular else IrregularFile(path, size)
                )

    def __entries(self, folder: str) -> Iterator[Tuple[str, os.DirEntry]]:
        """The entries under ``folder`` other than directories (regular files, symbolic
        links whatever they point to, FIFOs...), with their paths relative to the base,
        read lazily one directory at a time: unlike ``rglob``, which reads each directory
        whole, it stops reading once its caller has enough. Nothing for a folder with a
        symbolic link at it or above it. Their types come with the entries, at no cost
        where the filesystem gives them (``d_type``). Like ``rglob`` it skips a directory
        it may not read.
        """
        if self.crosses_link(folder):
            return

        top = self.__resolve(folder)
        relative = top.relative_to(self.__base).as_posix()
        prefix = "" if relative == "." else relative + "/"
        start = (
            len(str(top)) + 1
        )  # an entry's path is its directory's, a slash, its name
        dirs = [str(top)]

        while dirs:
            try:
                entries = os.scandir(dirs.pop())
            except (FileNotFoundError, NotADirectoryError, PermissionError):
                continue
            with entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append(entry.path)
                    else:
                        yield prefix + entry.path[start:], entry

    @staticmethod
    def __check_inside(path: str) -> None:
        """Raise ValueError for a path that would leave the base: absolute, or with a '..'
        name in it. The string is searched, and split only when it holds '..': every
        operation checks its paths, and parsing them as ``PurePosixPath`` would take over
        three times as long.
        """
        if path.startswith("/") or (".." in path and ".." in path.split("/")):
            raise ValueError(f"The path '{path}' leaves the storage.")

    def __resolve(self, path: str) -> Path:
        """``path`` under the base (``__checked``)."""
        return Path(self.__checked(path))

    def __checked(self, path: str) -> str:
        """``path`` under the base, as a string. One that would leave the base
        (``__check_inside``), or whose folder has a symbolic link at it or above it,
        raises ValueError. The folders are checked once each in the life of the manager
        (``__unlinked_folders``): a set lookup per path, and an ``lstat`` per folder not
        met before, which keeps the check of each source of a merge cheap. A copy's
        destination is checked by ``__make_folders`` instead.
        """
        self.__check_inside(path)
        folder = path.rpartition("/")[0]
        if folder and folder not in self.__unlinked_folders:
            self.__check_folder(folder, path)
        return f"{self.__base_name}/{path}"

    def __check_folder(self, folder: str, path: str) -> None:
        """Raise ValueError for ``path`` when a name in its ``folder`` is a symbolic link:
        only the folders below the nearest one known to have none are looked at, top
        down, and those found are known from then on. One that is not there is not:
        nothing under it is there either, and it is looked at again once it is.
        """
        known, unknown = self.__unlinked_folders, []
        while folder and folder not in known:
            unknown.append(folder)
            folder = folder.rpartition("/")[0]

        for name in reversed(unknown):
            mode = _mode(f"{self.__base_name}/{name}")
            if mode is None:
                return
            if stat.S_ISLNK(mode):
                raise ValueError(f"The path '{path}' goes through a symbolic link.")
            known.add(name)

    def __make_folders(self, folder: str, path: str) -> None:
        """Make ``folder`` (the folder of ``path``) and every folder above it that is not
        known yet (``__unlinked_folders``), top down, with one ``mkdir`` each. When one is
        there already, an ``lstat`` checks it: a symbolic link raises ValueError, anything
        but a folder ``FileExistsError``. Every folder made or found is known from then
        on. A known folder deleted since raises ``FileNotFoundError`` when one under it
        is made.
        """
        known, unknown = self.__unlinked_folders, []
        while folder and folder not in known:
            unknown.append(folder)
            folder = folder.rpartition("/")[0]

        for name in reversed(unknown):
            target = f"{self.__base_name}/{name}"
            try:
                os.mkdir(target)
            except FileExistsError:
                mode = _mode(target)
                if mode is not None and stat.S_ISLNK(mode):
                    raise ValueError(f"The path '{path}' goes through a symbolic link.")
                if mode is None or not stat.S_ISDIR(mode):
                    raise
            known.add(name)

    def __unlinked(self, path: str) -> Path:
        """``path`` under the base, where something is to be stored: one with a symbolic
        link at it or above it (``crosses_link``) raises ValueError.
        """
        if self.crosses_link(path):
            raise ValueError(f"The path '{path}' goes through a symbolic link.")
        return self.__resolve(path)

    def __named(self, path: str) -> Optional[Path]:
        """What ``path`` names under the base, as the operations on paths take a path (see
        ``StorageManager``): None, nothing, for the empty path, for a path that ends with
        a slash but is not a directory, and for a path with a symbolic link at it or
        above it (``crosses_link``): what a link points to is none of the storage's.
        """
        relative = path.strip("/")
        if not relative or self.crosses_link(relative):
            return None

        named = self.__resolve(relative)
        if path.endswith("/") and not named.is_dir():
            return None
        return named

    @override
    def crosses_link(self, path: str) -> bool:
        """See ``StorageManager.crosses_link``. One ``lstat`` per name in ``path``, stopping
        at the first that is not there: listings and the operations on paths check once
        a call, the operations on one object once a folder (``__resolve``).
        """
        relative = path.strip("/")
        if not relative:
            return False

        self.__check_inside(relative)
        return self.__link_on(relative)

    def __link_on(self, relative: str) -> bool:
        """Whether a name in ``relative`` (under the base) is a symbolic link. The paths are
        strings: joining ``Path`` objects parses the whole path again at each name.
        """
        current = self.__base_name
        for name in relative.split("/"):
            current = f"{current}/{name}"
            mode = _mode(current)

            if mode is None:
                return False  # nothing there, so nothing under it either

            if stat.S_ISLNK(mode):
                return True
        return False

    @override
    def path_exists(self, path: str) -> bool:
        named = self.__named(path)
        mode = None if named is None else _mode(named)
        return mode is not None and (stat.S_ISREG(mode) or stat.S_ISDIR(mode))

    @override
    def obj_exists(self, file_path: str) -> bool:
        """Whether a regular file is at ``file_path``: one ``lstat``, the cost of
        ``Path.is_file``'s ``stat``, and a symbolic link is never a file.
        """
        mode = _mode(self.__resolve(file_path))
        return mode is not None and stat.S_ISREG(mode)

    @override
    def upload_obj(
        self, file_path: str, contents: AnyStr, content_type: Optional[str] = None
    ) -> None:
        """Write ``contents`` at ``file_path``, text in UTF-8, as Swift and S3 do. A symbolic
        link there is not followed: the write raises OSError (``O_NOFOLLOW``).
        """
        dst = self.__resolve(file_path)
        dst.parent.mkdir(exist_ok=True, parents=True)
        data = contents.encode() if isinstance(contents, str) else contents
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        with open(os.open(dst, flags, 0o666), "wb") as f:
            f.write(data)

    @override
    def download_obj(self, file_path: str) -> bytes:
        """The contents of the file at ``file_path``. A symbolic link there is not followed:
        the read raises OSError (``O_NOFOLLOW``).
        """
        with open(
            os.open(self.__resolve(file_path), os.O_RDONLY | os.O_NOFOLLOW), "rb"
        ) as f:
            return f.read()

    @override
    def copy_obj(self, src: str, dst: str) -> None:
        """Make ``dst`` a hard link to ``src``. A hard link to the same file already at
        ``dst`` counts as the copy (another task made it); anything else there raises
        ``FileExistsError``. The copy must be a regular file: when ``src`` is a symbolic
        link, or was swapped for one after it was listed, the hard link is to the
        symbolic link itself, so the copy is deleted and ValueError raised. Checking the
        copy, not the source, leaves no race for that last name of ``src``, since the
        type of a file never changes. The folders above ``src`` and ``dst`` are checked
        once in the life of the manager (``__checked``, ``__make_folders``), and
        ``os.link``, like the ``lstat`` of the copy, would follow a symbolic link put in
        place of one of them later. The copies rely on that not happening: only a running
        plugin writes symbolic links in storage, in its own output; a registration copies
        into the output of a plugin that has ended; an assembly reads no output whose
        plugin CUBE counts as possibly running (``may_write_output``, ``LinkTargets``);
        and a move goes to no path in use (``path_in_use``).
        With ``copy_objs`` an object costs its hard link and one ``lstat`` of the copy,
        plus one ``lstat`` per source folder and one ``mkdir`` per destination folder the
        first time each is met.
        """
        src_name = self.__checked(src)
        self.__check_inside(dst)
        folder = dst.rpartition("/")[0]
        dst_name = f"{self.__base_name}/{dst}"

        try:
            self.__make_folders(folder, dst)
            self.__hard_link(src_name, dst_name)
        except FileNotFoundError:
            # a folder known to be there may have been deleted since: the folders are
            # made again, and the link once more; if the destination's folder is there,
            # the source is missing
            if not folder or _mode(f"{self.__base_name}/{folder}") is not None:
                raise
            self.__forget(folder)
            self.__make_folders(folder, dst)
            self.__hard_link(src_name, dst_name)

        if not stat.S_ISREG(os.lstat(dst_name).st_mode):
            os.unlink(dst_name)
            raise ValueError(f"The object '{src}' is not a regular file.")

    @staticmethod
    def __hard_link(src_name: str, dst_name: str) -> None:
        """A hard link at ``dst_name`` to ``src_name`` (to the link itself when
        ``src_name`` is a symbolic link). A hard link to the same file there already
        counts as the copy; anything else there raises ``FileExistsError``.
        """
        try:
            os.link(src_name, dst_name, follow_symlinks=False)
        except FileExistsError:
            if not os.path.samestat(os.lstat(dst_name), os.lstat(src_name)):
                raise

    def __forget(self, folder: str) -> None:
        """Forget that ``folder`` and the folders above it are known."""
        while folder:
            self.__unlinked_folders.discard(folder)
            folder = folder.rpartition("/")[0]

    @override
    def delete_obj(self, file_path: str) -> None:
        self.__resolve(file_path).unlink(missing_ok=True)

    @override
    def copy_path(self, src: str, dst: str) -> None:
        src_path = self.__named(src)
        if src_path is None or not src_path.exists():
            return
        dst_path = self.__unlinked(dst.strip("/"))

        if src_path.is_dir():
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src_path, dst_path, ignore=_irregular_names)  # objects only
        else:
            self.copy_obj(src.strip("/"), dst.strip("/"))

    @override
    def move_path(self, src: str, dst: str) -> None:
        src_path = self.__named(src)
        if src_path is None or not src_path.exists():
            return

        dst_path = self.__unlinked(dst.strip("/"))

        if src_path.is_dir():
            if src_path.parent == dst_path.parent:  # just a renaming
                src_path.rename(dst_path)
            else:
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(src_path, dst_path)
        else:
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            src_path.rename(dst_path)

    @override
    def delete_path(self, path: str) -> None:
        named = self.__named(path)
        if named is None:
            return  # not the whole storage, nor a file named as a folder

        if named.is_dir():
            shutil.rmtree(named, onexc=_raise_unless_missing)
        else:
            named.unlink(missing_ok=True)

    @override
    def sanitize_obj_names(self, path: str) -> Dict[str, str]:
        """Removes commas from the names of all files and folders under the specified
        input folder path.
        Handles special cases:
            - Files with names that only contain commas and white spaces are deleted.
            - Folders with names that only contain commas and white spaces are removed
            after moving their contents to the parent folder.

        Returns a dictionary that only contains modified file paths. Keys are the
        original file paths and values are the new file paths. Deleted files have
        the empty string as the value.

        A symbolic link is left alone, whatever its name: a link to a folder elsewhere
        would otherwise be taken for a folder, and that folder's files moved here. A
        ``path`` with a link at it or above it has nothing to rename (``crosses_link``).
        """
        new_file_paths: Dict[str, str] = {}
        if self.crosses_link(path):
            return new_file_paths

        p = self.__resolve(path)
        p_rel = Path(path)

        if p.is_dir():
            for item in sorted(p.rglob("*"), key=lambda i: len(i.parts), reverse=True):
                # Sorted by depth (deepest paths first) to handle files and subfolders
                # before their parent folders
                if item.is_symlink():
                    continue
                new_name = sanitized_name(item.name)

                if item.is_file():
                    item_rel_path = str(item.relative_to(self.__base))
                    new_rel_path = sanitized_path(str(item.relative_to(p)))

                    if not new_rel_path:
                        item.unlink()  # Delete the file
                        new_file_paths[item_rel_path] = ""
                    else:
                        if item.name != new_name:
                            new_path = item.with_name(new_name)
                            item.rename(new_path)  # Filesystem op

                        new_item_rel_path = str(p_rel / new_rel_path)
                        if (
                            new_item_rel_path != item_rel_path
                        ):  # Final file path changes
                            new_file_paths[item_rel_path] = new_item_rel_path

                elif item.is_dir():
                    if not new_name:
                        # Move contents to the parent folder
                        parent = item.parent
                        for subitem in item.iterdir():
                            shutil.move(str(subitem), str(parent))
                        item.rmdir()  # Remove the now-empty folder
                    else:
                        if item.name != new_name:
                            new_path = item.with_name(new_name)
                            item.rename(new_path)  # Filesystem op
        return new_file_paths
