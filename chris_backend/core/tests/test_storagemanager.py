"""Unit tests for what every storage manager shares.

They test the paths ChRIS gives objects whose names have commas (``sanitized_path``).
On an object store kept in memory, they test what Swift and S3 share: the renames of
``sanitize_obj_names`` and the operations on paths.
"""

import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from typing import AnyStr, Iterator, Optional
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.test import SimpleTestCase

from core.storage import (
    StorageObject,
    in_tree,
    is_plain_path,
    sanitized_path,
    tree_relative,
)
from core.storage.storagemanager import (
    ObjectStorageManager,
    each_at_once,
    sanitized_name,
)
from core.tests.path_contract import PathContractTests


class SanitizedPathTests(SimpleTestCase):
    def test_a_name_loses_its_commas_and_one_of_white_space_only_is_empty(self):
        for name, expected in (
            ("a,b", "ab"),
            (" a ", " a "),
            (", ,", ""),
            ("  ", ""),
            ("", ""),
        ):
            with self.subTest(name=name):
                self.assertEqual(sanitized_name(name), expected)

    def test_names_lose_their_commas_and_blank_folders_go(self):
        for path, expected in (
            ("a.txt", "a.txt"),
            ("fi,le.txt", "file.txt"),
            ("SAG,T1/te,st.txt", "SAGT1/test.txt"),
            (", ,/SAG,T1,MPRAGE/test2.txt", "SAGT1MPRAGE/test2.txt"),
            ("a/,,/ ,/b", "a/b"),
            ("a//b", "a/b"),
            (",,.txt", ".txt"),
            (" x ,/y", " x /y"),
        ):
            with self.subTest(path=path):
                self.assertEqual(sanitized_path(path), expected)

    def test_an_object_whose_name_is_blank_without_commas_is_deleted(self):
        # a key ending in a slash (the marker of a folder) has an empty name
        for path in (",,", "a/, ,", "a,/ ", "a/"):
            with self.subTest(path=path):
                self.assertEqual(sanitized_path(path), "")

    def test_a_sanitized_path_is_its_own(self):
        for path in ("fi,le.txt", ", ,/SAG,T1/x", ",,.txt"):
            with self.subTest(path=path):
                once = sanitized_path(path)
                self.assertEqual(sanitized_path(once), once)


class MemoryStorage(ObjectStorageManager):
    """Objects in a dict: an object store as Swift and S3 are.

    Its listing of a prefix holds the names that start with it, in their order.
    """

    def __init__(self, *paths):
        self.objects = {path: path.encode() for path in paths}

    def create_container(self) -> None:
        pass

    def _objects(
        self, prefix: str, limit: Optional[int] = None
    ) -> Iterator[StorageObject]:
        names = (name for name in sorted(self.objects) if name.startswith(prefix))
        for name in islice(names, limit):
            yield StorageObject(name, len(self.objects[name]))

    def obj_exists(self, file_path: str) -> bool:
        return file_path in self.objects

    def upload_obj(
        self, file_path: str, contents: AnyStr, content_type: Optional[str] = None
    ):
        data = contents.encode() if isinstance(contents, str) else contents
        self.objects[file_path] = data

    def download_obj(self, file_path: str) -> bytes:
        if file_path not in self.objects:
            raise FileNotFoundError(file_path)
        return self.objects[file_path]

    def copy_obj(self, src: str, dst: str) -> None:
        if src not in self.objects:
            raise FileNotFoundError(src)
        self.objects[dst] = self.objects[src]

    def delete_obj(self, file_path: str) -> None:
        self.objects.pop(file_path, None)


class InTreeTests(SimpleTestCase):
    def test_a_path_is_in_the_tree_of_its_folders_not_of_a_sibling_that_starts_alike(
        self,
    ):
        for path, folder, expected in (
            ("a/data", "a/data", True),
            ("a/data/", "a/data", True),
            ("a/data/x", "a/data/", True),
            ("a/data_2", "a/data", False),
            ("a/data-x/y", "a/data", False),
            ("a", "a/data", False),
        ):
            with self.subTest(path=path, folder=folder):
                self.assertEqual(in_tree(path, folder), expected)

    def test_a_path_under_a_folder_is_relative_to_it_and_none_other_is(self):
        for path, folder, expected in (
            ("a/data/x", "a/data", "x"),
            ("a/data/x/y", "a/data/", "x/y"),
            ("a/data", "a/data", None),
            ("a/data/", "a/data", None),
            ("a/data_old/x", "a/data", None),
            ("b/a/data/x", "a/data", None),
        ):
            with self.subTest(path=path, folder=folder):
                self.assertEqual(tree_relative(path, folder), expected)


class IsPlainPathTests(SimpleTestCase):
    def test_a_path_is_plain_when_no_name_in_it_is_empty_dot_or_dot_dot(self):
        for path in ("home", "home/u/a.txt", "home/u/.hidden", "home/u/a..b"):
            with self.subTest(path=path):
                self.assertTrue(is_plain_path(path))
        for path in (
            "",
            "/home/u",
            "home/u/",
            "home//u",
            "home/./u",
            "home/u/..",
            "..",
        ):
            with self.subTest(path=path):
                self.assertFalse(is_plain_path(path))


class ObjectStoragePathTests(PathContractTests, SimpleTestCase):
    """The path contract on the code that Swift and S3 share.

    It also has the cases only an object store has.
    """

    def setUp(self):
        self.manager = MemoryStorage()

    def test_an_object_and_a_folder_of_one_name_are_one_path_a_slash_the_folder(self):
        self.upload("test/a", "test/a/x", "test/a-b")

        self.assertEqual(self.manager.ls("test/a"), ["test/a", "test/a/x"])
        self.assertEqual(self.manager.ls("test/a", limit=1), ["test/a"])
        self.assertEqual(self.manager.ls("test/a/"), ["test/a/x"])
        self.manager.delete_path("test/a/")
        self.assertEqual(sorted(self.manager.objects), ["test/a", "test/a-b"])

    def test_a_folder_moves_into_a_folder_of_its_own(self):
        self.upload("test/a/x", "test/a/sub/y")

        self.manager.move_path("test/a", "test/a/sub/moved")

        self.assertEqual(
            sorted(self.manager.objects),
            ["test/a/sub/moved/sub/y", "test/a/sub/moved/x"],
        )


class SanitizeObjNamesTests(SimpleTestCase):
    def test_objects_are_renamed_or_deleted_under_the_folder_only(self):
        storage = MemoryStorage(
            "out/fi,le.txt",
            "out/, ,/a,b/c.txt",
            "out/,,",
            "out/clean.txt",
            "out_2/x,y",
            "out",
        )

        for path in ("out", "out/"):
            with self.subTest(path=path):
                changes = storage.sanitize_obj_names(path)

                self.assertEqual(
                    changes,
                    {}
                    if path == "out/"
                    else {
                        "out/fi,le.txt": "out/file.txt",
                        "out/, ,/a,b/c.txt": "out/ab/c.txt",
                        "out/,,": "",
                    },
                )
        self.assertEqual(
            sorted(storage.objects),
            ["out", "out/ab/c.txt", "out/clean.txt", "out/file.txt", "out_2/x,y"],
        )
        self.assertEqual(storage.objects["out/file.txt"], b"out/fi,le.txt")

    def test_an_object_listed_but_gone_is_taken_as_renamed_already(self):
        storage = MemoryStorage("out/a,b", "out/c,d")
        walk = storage.walk

        def renamed_meanwhile(folder):  # by another task, once listed
            listed = list(walk(folder))
            storage.objects["out/ab"] = storage.objects.pop("out/a,b")
            return iter(listed)

        storage.walk = renamed_meanwhile
        storage.sanitize_obj_names("out")

        self.assertEqual(sorted(storage.objects), ["out/ab", "out/cd"])

    def test_any_other_failure_of_a_rename_raises(self):
        storage = MemoryStorage("out/a,b")

        def refused(src, dst):
            raise PermissionError(src)

        storage.copy_obj = refused

        with self.assertRaises(PermissionError):
            storage.sanitize_obj_names("out")


@contextlib.contextmanager
def released_at_shutdown(release: threading.Event):
    """Set ``release`` when ``each_at_once`` shuts its pool down.

    The calls under way wait for ``release``. It is set after ``each_at_once`` has
    cancelled the calls not started, and before the pool waits for those under way.
    """
    shutdown = ThreadPoolExecutor.shutdown

    def released(pool, *args, **kwargs):
        release.set()
        return shutdown(pool, *args, **kwargs)

    with mock.patch.object(
        ThreadPoolExecutor, "shutdown", autospec=True, side_effect=released
    ):
        yield


class EachAtOnceTests(SimpleTestCase):
    """Tests of ``each_at_once``, which object storage copies many objects with.

    It makes a bounded number of calls at once, and takes a bounded number of items
    ahead. A failure is raised once the calls under way end, those not started dropped.
    """

    def test_every_item_is_called_with_at_most_the_workers_at_once(self):
        lock, running, most, called = threading.Lock(), [0], [0], []

        def call(i):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(0.002)
            with lock:
                running[0] -= 1
                called.append(i)

        each_at_once(call, ((i,) for i in range(50)), 4)

        self.assertEqual(sorted(called), list(range(50)))
        self.assertLessEqual(most[0], 4)

    def test_the_first_failure_is_raised_and_the_items_after_are_not_taken(self):
        taken = []

        def items():
            for i in range(1000):
                taken.append(i)
                yield (i,)

        def call(i):
            if i == 0:
                raise OSError("refused")

        with self.assertRaisesRegex(OSError, "refused"):
            each_at_once(call, items(), 4)
        self.assertLessEqual(len(taken), 2 * 4 + 1)

    def test_a_failure_of_the_items_ends_it_with_the_calls_not_started_dropped(self):
        started, release, called = threading.Semaphore(0), threading.Event(), []

        def call(i):
            started.release()
            release.wait(5)
            called.append(i)

        def items():
            # two calls under way, two waiting for a thread, then the listing fails
            yield from ((i,) for i in range(4))
            for _ in range(2):
                started.acquire(timeout=5)
            raise RuntimeError("a listing failed")

        with (
            released_at_shutdown(release),
            self.assertRaisesRegex(RuntimeError, "a listing failed"),
        ):
            each_at_once(call, items(), 2)
        self.assertEqual(sorted(called), [0, 1])

    def test_a_failure_among_the_last_calls_drops_those_not_started(self):
        release, called = threading.Event(), []

        def call(i):
            if i == 0:
                raise OSError("refused")
            release.wait(5)
            called.append(i)

        # all four taken at once: the failure comes while the last ones are waited for
        with (
            released_at_shutdown(release),
            self.assertRaisesRegex(OSError, "refused"),
        ):
            each_at_once(call, ((i,) for i in range(4)), 2)
        self.assertNotIn(3, called)

    def test_an_exception_in_the_calling_thread_is_raised_once_the_calls_end(self):
        started, release, called = threading.Semaphore(0), threading.Event(), []

        def call(i):
            started.release()
            release.wait(5)
            called.append(i)

        def soft_time_limit(*args, **kwargs):
            for _ in range(2):
                started.acquire(timeout=5)
            raise SoftTimeLimitExceeded()  # while it waits for a call to end

        with (
            mock.patch("core.storage.storagemanager.wait", soft_time_limit),
            released_at_shutdown(release),
            self.assertRaises(SoftTimeLimitExceeded),
        ):
            each_at_once(call, ((i,) for i in range(6)), 2)
        # the two under way ended before it was raised, the two waiting never ran
        self.assertEqual(sorted(called), [0, 1])


class ObjectStorageTreeTests(SimpleTestCase):
    def test_a_tree_leaves_out_the_markers_of_folders(self):
        storage = MemoryStorage("test/a/", "test/a/x", "test/a/sub/", "test/a/sub/y")

        self.assertEqual(
            [(obj.path, obj.size) for obj in storage.tree("test/a")],
            [("test/a/sub/y", 12), ("test/a/x", 8)],
        )
        self.assertIn("test/a/", storage.ls("test/a"))  # a listing has the markers


class ObjectStorageCopiesTests(SimpleTestCase):
    def test_the_copies_of_many_objects_go_out_several_at_once(self):
        storage = MemoryStorage(*(f"test/s/{i}" for i in range(40)))
        threads = set()
        copy = storage.copy_obj

        def copy_obj(src, dst):
            threads.add(threading.get_ident())
            time.sleep(0.001)
            copy(src, dst)

        storage.copy_obj = copy_obj
        storage.copy_objs((f"test/s/{i}", f"test/d/{i}") for i in range(40))

        self.assertEqual(
            sorted(storage.ls("test/d")), sorted(f"test/d/{i}" for i in range(40))
        )
        self.assertGreater(len(threads), 1)
        self.assertLessEqual(len(threads), ObjectStorageManager.COPY_THREADS)
