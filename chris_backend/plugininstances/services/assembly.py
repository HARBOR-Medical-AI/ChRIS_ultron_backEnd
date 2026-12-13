"""Assemble a plugin instance's output from objects elsewhere in storage.

Once the registration of the output has found every file the plugin wrote, it copies
objects into the output. It also writes link files there, and registers them with the
plugin's files. The output of a 'ts' plugin instance is assembled whole from the outputs
of its input instances (``TopologicalMerge``). The 'unextpath' parameters of a plugin
add link files to their paths, or copies of their objects (``PluginInstanceAppJob`` in
``pluginjobs``).

Each object costs one entry of a listing, which gives its size. It also costs one copy
and one row in a batch. On filesystem storage a copy is a hard link, whose type is
checked. On object storage it is a server-side copy, several at once. Neither a copy's
source nor its destination is looked for, and no copy is listed again. A walk reads each
link file it meets once. Each path that link files lead to, or whose objects are copied,
is checked once (``LinkTargets``).

A step that fails calls the job's ``fail(code, message)``. That logs the message under
the error code and sets the code on the instance. The step then raises. The codes are:

- CODE05 for a missing input instance;
- CODE06 for a listing;
- CODE08 for the read of a link file;
- CODE09 for a copy or the write of a link file;
- CODE17 for a path the assembly may not read or link (``LinkTargets``).

Neither a task's soft time limit nor ``Stopped`` is one of these: they reach the task as
they are.
"""

import logging
import os
import re
from collections import deque
from itertools import chain, islice
from typing import (
    Callable,
    Dict,
    Iterator,
    List,
    NamedTuple,
    NoReturn,
    Optional,
    Set,
    Tuple,
)

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.auth.models import User
from django.db.models import BooleanField, ExpressionWrapper

from core.models import (
    ChrisFolder,
    PathAccessError,
    holds_running_output,
    in_feed_folder,
    in_output,
    in_running_output,
    validate_path_access,
)
from core.registration import FileRegistrar, LinkFileRegistrar, Stopped, registered_path
from core.storage import StorageManager, StorageObject, in_tree, tree_relative
from plugininstances.enums import may_write_output
from plugininstances.models import PluginInstance

logger = logging.getLogger(__name__)

#: what a failing step reports: the error code of the instance, and the message logged
Fail = Callable[[str, str], None]


def _held_by(path: str, folders: Set[str]) -> Optional[str]:
    """Return the nearest folder above a path among the given ones, or None."""
    above = path.rpartition("/")[0]
    while above and above not in folders:
        above = above.rpartition("/")[0]
    return above or None


class InputObject(NamedTuple):
    """An object that a walk of an input meets, with its path and size.

    A link file also has the path it links (``link``), which the walk checked
    (``LinkTargets``).
    """

    path: str
    size: int
    link: Optional[str] = None


class LinkTargets:
    """Checks the paths that an assembly of the output folder ``output`` reads or links.

    They are the paths that the link files the assembly meets lead to, and those its own
    link files lead to. They are also the paths whose objects it copies. The zip of a
    job's inputs uses one too, for the paths the link files it meets lead to. Each
    distinct path is checked once, as the access rule reads it.

    A path is refused, with ``ValueError`` and CODE17, in two cases (``check``):

    - ``owner`` may not access it (``validate_path_access``). That is the rule of the
      submission, applied again because a link file can hold any path.
    - Its tree meets the output's: it is the output folder, a folder above it or a path
      in it. A walk of it, now or when a link to it is followed, would meet the copies
      being made.

    A path whose objects are read is also refused when it is in a running output. That
    is the output folder of a plugin instance whose plugin may still write it
    (``in_running_output``). While it runs, the plugin can put a symbolic link in place
    of any folder of its output, which a copy would follow.

    A plugin instance created after a path's check puts its output folder in a feed's
    folder (``in_feed_folder``). So a path in a feed's folder and in no output folder is
    read only within the output folders its check found (``trees``). It is read as
    nothing, with a warning, when there is none. Of those output folders, the ones whose
    plugin may still write them are left out, with what they hold and a warning. The
    path is refused when an output folder it would read holds one of them.

    Any other path, such as an output folder or a folder a feed's folder was moved into,
    is read whole. It is refused when it holds the output folder of a plugin instance
    whose plugin may still write it (``holds_running_output``). The output folder of an
    input instance is refused in that case too (``check_input``). Whether a path is
    there (``exists``) is found once too.
    """

    def __init__(
        self, storage: StorageManager, output: str, owner: User, fail: Fail
    ) -> None:
        self._storage = storage
        self._output = output
        self._owner = owner
        self._fail = fail
        # The path each target leads to, by target and by path. The folders a read of
        # each path walks, by path. Whether each path is there.
        self._paths: Dict[str, str] = {}
        self._trees: Dict[str, List[str]] = {}
        self._existing: Dict[str, bool] = {}

    def check(self, target: str) -> str:
        """Check ``target`` as a path that a link file may lead to, and return it.

        It returns the path as ``validate_path_access`` normalizes it: white space, then
        slashes, stripped from both ends.
        """
        path = self._paths.get(target)
        if path is not None:
            return path

        try:
            path = validate_path_access(self._owner, target)
        except PathAccessError:
            path = None

        if path is None:
            self._refuse(
                target,
                f"Found unauthorized input path {target} that the plugin instance owner "
                f"is not allowed to access",
            )

        if in_tree(self._output, path) or in_tree(path, self._output):
            self._refuse(
                target,
                f"Found invalid input path {target} pointing to the output dir "
                f"{self._output}, a folder above it or a path in it",
            )

        self._paths[target] = self._paths[path] = path
        return path

    def trees(self, target: str) -> Tuple[str, List[str]]:
        """Check ``target`` as a path whose objects are read.

        The check is ``check``, then the refusal of a path in an output that may still
        be written. It returns the checked path with the folders whose walks list its
        objects (``_read_trees``).
        """
        path = self.check(target)
        trees = self._trees.get(path)

        if trees is None:
            if in_running_output(path):
                self._refuse(
                    target,
                    f"Found invalid input path {target} in the output dir of a plugin "
                    f"instance whose job may still be running",
                )
            trees = self._trees[path] = self._read_trees(target, path)
        return path, trees

    def _read_trees(self, target: str, path: str) -> List[str]:
        """Return the folders to walk for the objects of a checked target path."""
        # in a feed's folder and in no output folder: the output folders found under it
        if in_feed_folder(path) and not in_output(path):
            return self._outputs(target, path)

        # Any other path is walked whole. It is refused when it holds an output that
        # may still be written. No path above feeds' folders gets here: the access rule
        # refuses home, a user's home folder and its feeds folder.
        self._refuse_holding(target, path)
        return [path]

    def _outputs(self, target: str, path: str) -> List[str]:
        """Return the output folders under ``path``, the checked path of ``target``.

        They come in path order. Those whose plugins may still write them are left out
        with what they hold, and a warning. ``target`` is refused, with CODE17, when an
        output folder left in holds one of those. A path with no output folder under it
        gives none, with a warning too.
        """
        outputs = (
            PluginInstance.objects.filter(output_folder__path__startswith=path + "/")
            .annotate(
                running=ExpressionWrapper(
                    may_write_output(), output_field=BooleanField()
                )
            )
            .order_by("output_folder__path")
            .values_list("output_folder__path", "running")
        )
        ended: List[str] = []
        running: List[str] = []

        for folder, writes in outputs:
            (running if writes else ended).append(folder)

        if not ended and not running:
            logger.warning(
                "Reading nothing of %s for the output dir %s: in a feed's folder only "
                "output dirs are read, and there is none under it",
                path,
                self._output,
            )
            return []

        held = set(running)
        read = [folder for folder in ended if _held_by(folder, held) is None]
        kept = set(read)

        for folder in running:
            above = _held_by(folder, kept)
            if above is not None:
                self._refuse(
                    target,
                    f"Found invalid input path {target} whose output dir {above} holds "
                    f"the output dir of a plugin instance whose job may still be running",
                )

        if running:
            shown = ", ".join(running[:5])
            more = f" and {len(running) - 5} more" if len(running) > 5 else ""
            logger.warning(
                "Reading %s for the output dir %s without the output dirs of plugin "
                "instances whose job may still be running: %s%s",
                path,
                self._output,
                shown,
                more,
            )
        return read

    def check_input(self, path: str) -> None:
        """Check the output folder of an input instance, whose own job has ended."""
        # refused, with CODE17, when it holds an output that a plugin may still write
        self._refuse_holding(path, path)

    def _refuse_holding(self, target: str, path: str) -> None:
        """Refuse ``target``, with CODE17, when its checked path holds a running output.

        The checked path is ``path``. The output is the output folder of a plugin
        instance whose plugin may still write it (``holds_running_output``).
        """
        if holds_running_output(path):
            self._refuse(
                target,
                f"Found invalid input path {target} holding the output dir of a plugin "
                f"instance whose job may still be running",
            )

    def _refuse(self, target: str, message: str) -> NoReturn:
        self._fail("CODE17", message)
        raise ValueError(f"Invalid input path: {target}")

    def exists(self, path: str) -> bool:
        """Tell whether a folder or a file is at a checked path, asking once."""
        if path not in self._existing:
            # a folder's row, or else the file's object in storage
            self._existing[path] = ChrisFolder.objects.filter(
                path=path
            ).exists() or self._storage.obj_exists(path)
        return self._existing[path]


class InputWalker:
    """The objects of a path in storage and of the paths its link files lead to.

    They come as their listings go (``objects``). A walker reads each link file once
    (``target``). What it links is checked (``LinkTargets.trees``) and walked after the
    listing that met it. It is not walked when it is in the tree of a path walked
    already in the same walk. That also ends a loop of links. A path that the walks of
    several inputs lead to is walked in each.
    """

    def __init__(self, storage: StorageManager, targets: LinkTargets, fail: Fail):
        self._storage, self._targets, self._fail = storage, targets, fail
        # the path each link file read links, by link file
        self._linked: Dict[str, str] = {}

    def objects(self, path: str) -> Iterator[InputObject]:
        """Yield every object of ``path`` and of the paths its link files lead to.

        An object in the trees of two link targets that overlap is met twice when the
        inner one is walked first.
        """
        walked: List[str] = []
        pending = deque([path])

        while pending:
            top = pending.popleft()
            if any(in_tree(top, folder) for folder in walked):
                continue

            walked.append(top.rstrip("/"))

            for obj in self.listed(top):
                if obj.path.endswith(".chrislink"):
                    target, trees = self._targets.trees(self.target(obj.path))
                    pending.extend(trees)
                    yield InputObject(obj.path, obj.size, target)
                else:
                    yield InputObject(obj.path, obj.size)

    def listed(self, path: str) -> Iterator[StorageObject]:
        """Yield what ``StorageManager.tree`` lists at ``path``.

        A listing that fails is logged and raised, with CODE06.
        """
        try:
            yield from self._storage.tree(path)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            self._fail(
                "CODE06",
                f"Error while listing storage files in {path}, detail: {str(e)}",
            )
            raise

    def read(self, path: str) -> bytes:
        """Return the contents of the object at ``path``.

        A read that fails is logged and raised, with CODE08.
        """
        try:
            return self._storage.download_obj(path)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            self._fail(
                "CODE08",
                f"Error while downloading file {path} from storage, detail: {str(e)}",
            )
            raise

    def target(self, path: str) -> str:
        """Return the path the link file at ``path`` links, read once.

        A link file whose contents are not UTF-8 fails as a read does, with CODE08.
        """
        linked = self._linked.get(path)

        if linked is None:
            contents = self.read(path)
            try:
                linked = self._linked[path] = contents.decode().strip()
            except UnicodeDecodeError as e:
                self._fail(
                    "CODE08", f"Error while reading link file {path}, detail: {str(e)}"
                )
                raise
        return linked


class OutputAssembly:
    """Add copies and link files to the output folder ``output`` while it is registered.

    They come from elsewhere in storage, once the registration has found the files the
    plugin wrote (``plugin_files``, their paths in the folder). ``copy`` adds copies of
    objects and ``link`` adds link files. ``files`` and ``links`` insert their rows.

    A copy goes to the path a plugin's file there would be registered under
    (``registered_path``). A path with none gets no copy. A path where the plugin wrote
    a file keeps that file. A path filled already keeps the first copy that filled it.
    ``scope`` forgets the paths filled so far, for copies that go to a folder of their
    own. A link file goes in the folder ``link`` is given, named after the path it
    links.

    The copies go out a chunk at a time:

    1. The registration's claim is checked: when ``should_stop`` answers true,
       ``Stopped`` is raised.
    2. The chunk is copied (``StorageManager.copy_objs``).
    3. Its files are given to ``files`` with the sizes of their sources.

    A copy is always made before its row. So every row that a run resuming another
    (``files.resume``) finds has its object. Such a run copies only what has no row: one
    query a chunk, which ``files`` then does not make again. A copy an earlier run made
    without its row is made again. On a filesystem the hard link there is kept. On
    object storage the same bytes are written again.
    """

    #: how many copies go out at once
    CHUNK = 1000

    def __init__(
        self,
        storage: StorageManager,
        output: str,
        files: FileRegistrar,
        links: LinkFileRegistrar,
        targets: LinkTargets,
        plugin_files: Set[str],
        should_stop: Callable[[], bool],
        fail: Fail,
    ):
        self.storage = storage
        self.output = output
        self.targets = targets
        self.walker = InputWalker(storage, targets, fail)
        self._files = files
        self._links = links
        self._plugin_files = plugin_files
        self._should_stop = should_stop
        self._fail = fail
        self._filled: Set[str] = set()
        self._chunk: List[Tuple[str, str, int]] = []
        # the copies it made (not those an earlier run made with their rows)
        self.copies = 0

    def scope(self) -> None:
        """Forget the paths filled so far, for copies that cannot land on them."""
        # such as the copies into a folder of the output for each input
        self._filled = set()

    def copy(self, source: StorageObject, destination: str) -> None:
        """Have the object ``source`` copied to ``destination`` in the output folder.

        The copy goes with the chunk it fills. It is skipped when that destination keeps
        what it has or gets no copy.
        """
        path = registered_path(destination[len(self.output) + 1 :])
        if not path or path in self._plugin_files or path in self._filled:
            return

        self._filled.add(path)
        self._chunk.append((source.path, f"{self.output}/{path}", source.size))

        if len(self._chunk) >= self.CHUNK:
            self._copy_chunk()

    def copy_tree(self, path: str) -> None:
        """Copy what is at the path ``path`` leads to into a folder of the output.

        That is the object there, or the objects under the folder there. The folder of
        the output is named after that folder, its slashes replaced by underscores. For
        an object it is named after the folder the object is in. For a path in a feed's
        folder but in no output folder, only the objects of the output folders under it
        are copied. Those whose job may still run are left out (``LinkTargets.trees``).
        Link files are neither followed nor copied (``registered_path`` gives them no
        copy).
        """
        path, trees = self.targets.trees(path)
        objs = chain.from_iterable(self.walker.listed(tree) for tree in trees)
        first = list(islice(objs, 2))

        if len(first) == 1 and first[0].path == path:  # the path of an object
            path = os.path.dirname(path)
        prefix = f"{self.output}/{path.replace('/', '_')}"

        for obj in chain(first, objs):
            self.copy(obj, f"{prefix}/{obj.path[len(path) :].lstrip('/')}")

    def link(self, target: str, folder: str) -> None:
        """Write a link file in ``folder`` to the path ``target`` leads to.

        The folder is the output folder or one under it. The path is checked
        (``LinkTargets.check``), and the link file is written only if a folder or a file
        is there. It is named after that path, its slashes replaced: a link file per
        path and folder.
        """
        path = self.targets.check(target)
        try:
            if self.targets.exists(path):
                self._links.add(f"{folder}/{path.replace('/', '_')}.chrislink", path)
        except (SoftTimeLimitExceeded, Stopped):
            raise
        except Exception as e:
            self._fail(
                "CODE09",
                f"Error while creating link file to {path} from "
                f"{folder} in storage, detail: {str(e)}",
            )
            raise

    def close(self) -> None:
        """Make the copies and write the link files still due."""
        self._copy_chunk()
        try:
            self._links.close()
        except (SoftTimeLimitExceeded, Stopped):
            raise
        except Exception as e:
            self._fail(
                "CODE09",
                f"Error while creating link files in {self.output} in "
                f"storage, detail: {str(e)}",
            )
            raise

    def _copy_chunk(self) -> None:
        chunk, self._chunk = self._chunk, []
        if not chunk:
            return

        if self._should_stop():
            raise Stopped()

        registered = (
            self._files.registered([destination for _, destination, _ in chunk])
            if self._files.resume
            else set()
        )
        pairs = [
            (source, destination)
            for source, destination, _ in chunk
            if destination not in registered
        ]

        try:
            self.storage.copy_objs(pairs)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            self._fail(
                "CODE09",
                f"Error while copying files from storage into "
                f"{self.output}, detail: {str(e)}",
            )
            raise

        self.copies += len(pairs)
        for _, destination, size in chunk:
            # without resume nothing was asked: whether there is a row is not known
            row = destination in registered if self._files.resume else None
            self._files.add(destination, size, row=row)


class TopologicalMerge:
    """The output of a 'ts' plugin instance, which CUBE assembles itself.

    CUBE assembles it from the outputs of its input instances (``inputs``): the plugin's
    container is not given them. They come in the order of its 'plugininstances'
    parameter. Each has the regular expression of its 'filter' parameter at the same
    position, or None for every object.

    Every object of an input's output whose path the input's regular expression finds is
    copied into the output. The same goes for every such object of the paths its link
    files lead to (``InputWalker``). An object goes at its path relative to the input's
    output, and a linked object at its whole path. With ``group_by_instance`` it goes
    under a folder named after the input's id. A path where the plugin wrote a file of
    its own keeps that file (``OutputAssembly``). A link file gets a link file of its
    own, to the same path, in the folder its copy would have. An input's output may hold
    the output folder of a plugin instance whose job may still be running. Such an
    output fails the merge with CODE17 before it is walked
    (``LinkTargets.check_input``).
    """

    def __init__(
        self,
        inputs: List[Tuple[PluginInstance, Optional[re.Pattern]]],
        group_by_instance: bool,
        assembly: OutputAssembly,
    ):
        self.inputs, self.group_by_instance = inputs, group_by_instance
        self.assembly = assembly

    @classmethod
    def of(
        cls,
        ids: List[str],
        regexes: List[str],
        group_by_instance: bool,
        assembly: OutputAssembly,
        fail: Fail,
    ) -> "TopologicalMerge":
        """Return the merge of the input instances with ``ids``.

        Each has the regular expression at its position in ``regexes``: an empty one, or
        none, for every object. An id given twice is one input, with the expression of
        its last position. An input instance that is not there fails the merge, with
        CODE05, before any of its inputs is copied.
        """
        expressions: Dict[int, Optional[re.Pattern]] = {}
        for i, ident in enumerate(ids):
            regex = regexes[i] if i < len(regexes) else ""
            expressions[int(ident)] = re.compile(regex) if regex else None

        found = (
            PluginInstance.objects.filter(pk__in=expressions)
            .select_related("output_folder")
            .in_bulk()
        )

        for pk in expressions:
            if pk not in found:
                fail(
                    "CODE05",
                    f"Couldn't find any plugin instance with id {pk} while "
                    f"processing the input instances of the 'ts' plugin "
                    f"instance with output {assembly.output}",
                )
                raise PluginInstance.DoesNotExist(f"No plugin instance {pk}")

        return cls(
            [(found[pk], expression) for pk, expression in expressions.items()],
            group_by_instance,
            assembly,
        )

    def run(self) -> None:
        assembly, output = self.assembly, self.assembly.output

        for inst, regex in self.inputs:
            source = inst.get_output_path()
            assembly.targets.check_input(source)
            folder = f"{output}/{inst.id}" if self.group_by_instance else output

            if self.group_by_instance:
                assembly.scope()

            for obj in assembly.walker.objects(source):
                if regex is not None and not regex.search(obj.path):
                    continue

                relative = tree_relative(obj.path, source)  # None for a linked object
                destination = os.path.join(
                    folder, obj.path.lstrip("/") if relative is None else relative
                )

                if obj.link is None:
                    assembly.copy(StorageObject(obj.path, obj.size), destination)
                else:
                    assembly.link(obj.link, os.path.dirname(destination))
