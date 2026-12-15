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

#: The errors of an ``lstat`` when nothing is at the path. A name is missing or too
#: long, or something on the way is no folder or loops through links.
_ABSENT = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG, errno.ELOOP})


def _raise_unless_missing(function, path, error):
    """Raise an error of ``shutil.rmtree`` unless what it deletes is gone already."""
    # the onexc handler: another task deleted what is gone, so that error is ignored
    if not isinstance(error, FileNotFoundError):
        raise error


def _lstat(path: str | os.PathLike[str]) -> Optional[os.stat_result]:
    """Return the ``lstat`` of what is at a path, or None when nothing is there.

    For a symbolic link it is the link's own. Nothing is there when ``lstat`` fails with
    an error in ``_ABSENT``.
    """
    try:
        return os.lstat(path)
    except OSError as e:
        if e.errno in _ABSENT:
            return None
        raise


def _mode(path: str | os.PathLike[str]) -> Optional[int]:
    """Return the type and permissions of what is at a path, or None if nothing is."""
    # a symbolic link's own, from lstat, or None for an lstat error in _ABSENT
    info = _lstat(path)
    return None if info is None else info.st_mode


def _irregular_names(folder, names):
    """Return the names that ``shutil.copytree`` is to leave out of a folder's copy.

    The copy takes this function as its ``ignore``. Each one names what is no object:
    neither a regular file nor a folder, a symbolic link say.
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
    the ``StorageManager`` interface.

    This code can be used as a reference for how to implement ``StorageManager``
    for other file storage services.

    An object is a regular file. A symbolic link is never one, whatever it points to.
    A plugin can write one pointing anywhere, another user's files included. The
    registration of an output deletes those it finds. No listing yields a link as an
    object, no operation goes through one on its way (``crosses_link``), and none opens
    one as the file. A FIFO, a socket or a device is no object either.

    The manager knows the folders found to have no symbolic link at them or above. It
    checks each once in its life (a job's, a request's), sources and destinations
    alike. This relies on none of them being swapped for a symbolic link later. A
    plugin writes links in its own output only, which its registration reads once the
    plugin has ended. An assembly reads no output whose plugin CUBE counts as possibly
    running (``may_write_output``, ``LinkTargets``).
    """

    def __init__(self, base: Union[str, Path]):
        self.__base = Path(base)
        self.__base_name = str(self.__base)
        # the folders known to have no symbolic link at them or above: see the class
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
        """Yield the entries under ``folder`` that are not directories, with paths.

        The entries are regular files, symbolic links whatever they point to, FIFOs and
        so on. Their paths are relative to the base. They are read lazily, one
        directory at a time. Unlike ``rglob``, which reads each directory whole, it
        stops reading once its caller has enough. Nothing comes for a folder with a
        symbolic link at it or above it. Their types come with the entries, at no cost
        where the filesystem gives them (``d_type``). Like ``rglob`` it skips a
        directory it may not read.
        """
        if self.crosses_link(folder):
            return

        top = self.__resolve(folder)
        relative = top.relative_to(self.__base).as_posix()
        prefix = "" if relative == "." else relative + "/"
        # an entry's path is its directory's, a slash, its name
        start = len(str(top)) + 1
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
        """Raise ValueError for a path that would leave the base."""
        # Absolute, or with a '..' name. The string is searched, and split only
        # when it holds '..'. Every operation checks its paths, and parsing them as
        # PurePosixPath would take over three times as long.
        if path.startswith("/") or (".." in path and ".." in path.split("/")):
            raise ValueError(f"The path '{path}' leaves the storage.")

    def __resolve(self, path: str) -> Path:
        """Return a path under the base as a path object, checked."""
        return Path(self.__checked(path))

    def __checked(self, path: str) -> str:
        """Return a string path under the base, or raise ValueError if it is unsafe."""
        self.__check_inside(path)
        # A folder with a symbolic link at it or above raises too. Each is checked once
        # in the manager's life: a set lookup per path, and an lstat per new folder.
        # That keeps the check of each source of a merge cheap.
        folder = path.rpartition("/")[0]
        if folder and folder not in self.__unlinked_folders:
            self.__check_folder(folder, path)
        return f"{self.__base_name}/{path}"

    def __check_folder(self, folder: str, path: str) -> None:
        """Raise ValueError when a name in the folder of ``path`` is a symbolic link.

        Only the folders below the nearest one known to have none are looked at, top
        down. Those found are known from then on. One that is not there is not known:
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
        """Make the folder of ``path`` and the folders above it that are not known yet.

        The known folders are in ``__unlinked_folders``. The others are made top down,
        with one ``mkdir`` each. When one is there already, an ``lstat`` checks it. A
        symbolic link raises ValueError, and anything but a folder ``FileExistsError``.
        Every folder made or found is known from then on. A known folder deleted since
        raises ``FileNotFoundError`` when one under it is made. A copy's destination is
        checked here rather than by ``__checked``.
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
        """Return where to store a path, or raise ValueError if it crosses a link."""
        if self.crosses_link(path):
            raise ValueError(f"The path '{path}' goes through a symbolic link.")
        return self.__resolve(path)

    def __named(self, path: str) -> Optional[Path]:
        """Return what a path names under the base, or None when it names nothing.

        The operations on paths take a path this way (see ``StorageManager``). Nothing
        is named by the empty path, or by a path that ends with a slash but is not a
        directory. Nor is anything named by a path with a symbolic link at it or above
        it (``crosses_link``). What a link points to is none of the storage's.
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
        """Return whether a symbolic link is at or above a path (see StorageManager)."""
        relative = path.strip("/")
        if not relative:
            return False

        self.__check_inside(relative)
        # One lstat per name, up to the first that is not there. Listings and path
        # operations check once a call, and operations on one object once a folder.
        return self.__link_on(relative)

    def __link_on(self, relative: str) -> bool:
        """Return whether a name in a path under the base is a symbolic link.

        The paths are strings: joining ``Path`` objects parses the whole path again at
        each name.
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
        """Return whether a regular file is at a path."""
        # One lstat, the cost of the stat of Path.is_file. A symbolic link is never
        # a file.
        mode = _mode(self.__resolve(file_path))
        return mode is not None and stat.S_ISREG(mode)

    @override
    def upload_obj(
        self, file_path: str, contents: AnyStr, content_type: Optional[str] = None
    ) -> None:
        """Write ``contents`` at ``file_path``, text in UTF-8, as Swift and S3 do.

        A symbolic link there is not followed: the write raises OSError (O_NOFOLLOW).
        """
        dst = self.__resolve(file_path)
        dst.parent.mkdir(exist_ok=True, parents=True)
        data = contents.encode() if isinstance(contents, str) else contents
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        with open(os.open(dst, flags, 0o666), "wb") as f:
            f.write(data)

    @override
    def download_obj(self, file_path: str) -> bytes:
        """Return the contents of the file at a path."""
        # A symbolic link there is not followed: the read raises OSError (O_NOFOLLOW).
        with open(
            os.open(self.__resolve(file_path), os.O_RDONLY | os.O_NOFOLLOW), "rb"
        ) as f:
            return f.read()

    @override
    def copy_obj(self, src: str, dst: str) -> None:
        """Make ``dst`` a hard link to ``src``.

        A hard link to the same file already at ``dst`` counts as the copy (another task
        made it). Anything else there raises ``FileExistsError``.

        The copy must be a regular file. When ``src`` is a symbolic link, or was swapped
        for one after it was listed, the hard link is to the symbolic link itself. So
        the copy is deleted and ValueError raised. Checking the copy, not the source,
        leaves no race for that last name of ``src``: a file's type never changes.

        The folders above ``src`` and ``dst`` are checked once in the life of the
        manager (``__checked``, ``__make_folders``). ``os.link``, like the ``lstat`` of
        the copy, would follow a symbolic link put in place of one of them later. The
        copies rely on that not happening:

        - only a running plugin writes symbolic links in storage, in its own output;
        - a registration copies into the output of a plugin that has ended;
        - an assembly reads no output whose plugin CUBE counts as possibly running
          (``may_write_output``, ``LinkTargets``);
        - and a move goes to no path in use (``path_in_use``).

        With ``copy_objs`` an object costs its hard link and one ``lstat`` of the copy.
        The first time each folder is met, a source folder costs one ``lstat`` and a
        destination folder one ``mkdir``.
        """
        src_name = self.__checked(src)
        self.__check_inside(dst)
        folder = dst.rpartition("/")[0]
        dst_name = f"{self.__base_name}/{dst}"

        try:
            self.__make_folders(folder, dst)
            self.__hard_link(src_name, dst_name)
        except FileNotFoundError:
            # A folder known to be there may have been deleted since. The folders are
            # made again, and the link once more. If the destination's folder is there,
            # the source is missing.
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
        """Make a destination a hard link to a source, as a copy does."""
        try:
            # to a symbolic link itself, not to what it points to
            os.link(src_name, dst_name, follow_symlinks=False)
        except FileExistsError:
            # The same file there already counts as the copy. Anything else raises.
            if not os.path.samestat(os.lstat(dst_name), os.lstat(src_name)):
                raise

    def __forget(self, folder: str) -> None:
        """Forget that a folder and the folders above it are known."""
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
        """Remove commas from the names of all files and folders under a folder path.

        It handles special cases:

        - Files with names that only contain commas and white spaces are deleted.
        - Folders with names that only contain commas and white spaces are removed
          after moving their contents to the parent folder.

        It returns a dictionary that only contains modified file paths. Keys are the
        original file paths and values are the new file paths. Deleted files have the
        empty string as the value.

        A symbolic link is left alone, whatever its name. Otherwise a link to a folder
        elsewhere would be taken for a folder, and that folder's files moved here. A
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
                        # only the paths that change are returned
                        if new_item_rel_path != item_rel_path:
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
