"""Unit tests for FilesystemManager.

These tests always run regardless of STORAGE_ENV since FilesystemManager
operates on a local temporary directory with no external service dependency.

Run via justfile:
    just test-unit
"""

import os
import tempfile
from pathlib import Path
from unittest import mock

from django.test import TestCase

from core.storage import IrregularFile
from core.storage.plain_fs import FilesystemManager
from core.tests.path_contract import PathContractTests


class FilesystemManagerConnectionTests(TestCase):
    def test_create_container(self):
        """Container (base directory) creation should succeed and be idempotent."""
        with tempfile.TemporaryDirectory() as tmp:
            base = f"{tmp}/store"
            manager = FilesystemManager(base)
            manager.create_container()
            # call again to verify idempotency
            manager.create_container()


class FilesystemManagerCRUDTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.manager = FilesystemManager(cls._tmp.name)
        cls.manager.create_container()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        super().tearDownClass()

    def tearDown(self):
        super().tearDown()
        if self.manager.path_exists("test"):
            self.manager.delete_path("test")

    def test_upload_and_download_bytes(self):
        data = b"hello ChRIS from filesystem!"
        self.manager.upload_obj("test/hello.txt", data)
        result = self.manager.download_obj("test/hello.txt")
        self.assertEqual(result, data)

    def test_upload_and_download_str(self):
        data = "string content gets encoded to utf-8"
        self.manager.upload_obj("test/string.txt", data, content_type="text/plain")
        result = self.manager.download_obj("test/string.txt")
        self.assertEqual(result, data.encode("utf-8"))

    def test_obj_exists(self):
        self.assertFalse(self.manager.obj_exists("test/nonexistent.txt"))
        self.manager.upload_obj("test/exists.txt", b"data")
        self.assertTrue(self.manager.obj_exists("test/exists.txt"))

    def test_path_exists(self):
        self.assertFalse(self.manager.path_exists("test/subdir"))
        self.manager.upload_obj("test/subdir/file.txt", b"data")
        self.assertTrue(self.manager.path_exists("test/subdir"))
        self.assertTrue(self.manager.path_exists("test/subdir/file.txt"))

    def test_ls(self):
        self.manager.upload_obj("test/ls/a.txt", b"a")
        self.manager.upload_obj("test/ls/b.txt", b"b")
        self.manager.upload_obj("test/ls/sub/c.txt", b"c")
        result = self.manager.ls("test/ls")
        self.assertEqual(
            sorted(result), ["test/ls/a.txt", "test/ls/b.txt", "test/ls/sub/c.txt"]
        )

    def test_ls_single_file(self):
        """Listing an exact file path returns a list with just that path."""
        self.manager.upload_obj("test/single.txt", b"data")
        result = self.manager.ls("test/single.txt")
        self.assertEqual(result, ["test/single.txt"])

    def test_delete_obj(self):
        self.manager.upload_obj("test/del.txt", b"delete me")
        self.assertTrue(self.manager.obj_exists("test/del.txt"))
        self.manager.delete_obj("test/del.txt")
        self.assertFalse(self.manager.obj_exists("test/del.txt"))

    def test_copy_obj(self):
        self.manager.upload_obj("test/src.txt", b"copy me")
        self.manager.copy_obj("test/src.txt", "test/dst.txt")
        self.assertTrue(self.manager.obj_exists("test/dst.txt"))
        self.assertEqual(self.manager.download_obj("test/dst.txt"), b"copy me")
        # source still exists
        self.assertTrue(self.manager.obj_exists("test/src.txt"))


class FilesystemManagerPathOpsTests(PathContractTests, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.manager = FilesystemManager(cls._tmp.name)
        cls.manager.create_container()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        super().tearDownClass()

    def tearDown(self):
        super().tearDown()
        if self.manager.path_exists("test"):
            self.manager.delete_path("test")

    def test_copy_path(self):
        self.manager.upload_obj("test/cp/a.txt", b"a")
        self.manager.upload_obj("test/cp/sub/b.txt", b"b")
        self.manager.copy_path("test/cp", "test/cp2")
        # originals still exist
        self.assertTrue(self.manager.obj_exists("test/cp/a.txt"))
        # copies exist
        self.assertTrue(self.manager.obj_exists("test/cp2/a.txt"))
        self.assertTrue(self.manager.obj_exists("test/cp2/sub/b.txt"))
        self.assertEqual(self.manager.download_obj("test/cp2/sub/b.txt"), b"b")

    def test_move_path(self):
        self.manager.upload_obj("test/mv/a.txt", b"a")
        self.manager.upload_obj("test/mv/sub/b.txt", b"b")
        self.manager.move_path("test/mv", "test/mv2")
        # originals gone
        self.assertFalse(self.manager.path_exists("test/mv"))
        # moved objects exist
        self.assertTrue(self.manager.obj_exists("test/mv2/a.txt"))
        self.assertEqual(self.manager.download_obj("test/mv2/sub/b.txt"), b"b")

    def test_delete_path(self):
        self.manager.upload_obj("test/delpath/a.txt", b"a")
        self.manager.upload_obj("test/delpath/b.txt", b"b")
        self.manager.upload_obj("test/delpath/sub/c.txt", b"c")
        self.manager.delete_path("test/delpath")
        self.assertFalse(self.manager.path_exists("test/delpath"))

    def test_a_path_that_would_leave_the_storage_is_refused(self):
        self.manager.upload_obj("test/u/a.txt", b"a")
        operations = (
            lambda: self.manager.delete_path("test/u/.."),
            lambda: self.manager.delete_path("test/u/../"),
            lambda: self.manager.ls("test/u/../.."),
            lambda: self.manager.upload_obj("test/../../x", b"x"),
            lambda: self.manager.download_obj("/etc/hostname"),
            lambda: self.manager.copy_obj("test/u/a.txt", "test/../../x"),
            lambda: self.manager.delete_obj("test/u/../u/a.txt"),
            lambda: self.manager.move_path("test/u", "test/../../moved"),
        )

        for i, operation in enumerate(operations):
            with (
                self.subTest(operation=i),
                self.assertRaisesRegex(ValueError, "leaves"),
            ):
                operation()
        self.assertTrue(self.manager.obj_exists("test/u/a.txt"))

    def test_dots_in_a_name_and_empty_names_keep_a_path_in_the_storage(self):
        for path in (
            "test/u/a..b/..c",
            "test/u/./d.txt",
            "test//u/e.txt",
            "test/u/...",
        ):
            with self.subTest(path=path):
                self.manager.upload_obj(path, b"x")
                self.assertTrue(self.manager.obj_exists(path))
        self.assertEqual(
            sorted(self.manager.ls("test/u")),
            ["test/u/...", "test/u/a..b/..c", "test/u/d.txt", "test/u/e.txt"],
        )

    def test_sanitize_obj_names(self):
        self.manager.upload_obj("test/san/fi,le.txt", b"data")
        self.manager.upload_obj("test/san/clean.txt", b"ok")
        result = self.manager.sanitize_obj_names("test/san")
        # comma-containing file should be renamed
        self.assertIn("test/san/fi,le.txt", result)
        self.assertEqual(result["test/san/fi,le.txt"], "test/san/file.txt")
        # clean file should not appear in result
        self.assertNotIn("test/san/clean.txt", result)
        # new file exists, old one gone
        self.assertTrue(self.manager.obj_exists("test/san/file.txt"))
        self.assertFalse(self.manager.obj_exists("test/san/fi,le.txt"))

    def test_sanitize_deletes_comma_only_names(self):
        # file whose ENTIRE name is only commas and whitespace gets deleted
        self.manager.upload_obj("test/san2/,,", b"junk")
        self.manager.upload_obj("test/san2/good.txt", b"keep")
        result = self.manager.sanitize_obj_names("test/san2")
        # pure comma name -> deleted
        self.assertIn("test/san2/,,", result)
        self.assertEqual(result["test/san2/,,"], "")
        self.assertFalse(self.manager.obj_exists("test/san2/,,"))
        # clean file untouched
        self.assertTrue(self.manager.obj_exists("test/san2/good.txt"))

    def test_sanitize_merges_a_folder_of_commas_into_its_parent(self):
        self.manager.upload_obj("test/san3/a,b/, ,/c,d.txt", b"data")

        result = self.manager.sanitize_obj_names("test/san3")

        self.assertEqual(result, {"test/san3/a,b/, ,/c,d.txt": "test/san3/ab/cd.txt"})
        self.assertEqual(self.manager.ls("test/san3"), ["test/san3/ab/cd.txt"])


class FilesystemManagerLargeOpsTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.manager = FilesystemManager(cls._tmp.name)
        cls.manager.create_container()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        super().tearDownClass()

    def tearDown(self):
        super().tearDown()
        if self.manager.path_exists("test"):
            self.manager.delete_path("test")

    def test_ls_many_objects(self):
        count = 50
        for i in range(count):
            self.manager.upload_obj(f"test/bulk/{i:04d}.dat", b"x")
        result = self.manager.ls("test/bulk")
        self.assertEqual(len(result), count)

    def test_ls_lists_its_limit_at_most(self):
        names = {f"test/bulk/{i:04d}.dat" for i in range(5)}
        for name in names:
            self.manager.upload_obj(name, b"x")

        some = self.manager.ls("test/bulk/", limit=3)

        self.assertEqual(len(some), 3)
        self.assertLessEqual(set(some), names)
        self.assertEqual(set(self.manager.ls("test/bulk/", limit=10)), names)
        # a file's own path
        self.assertEqual(
            self.manager.ls("test/bulk/0000.dat", limit=1), ["test/bulk/0000.dat"]
        )

    def test_ls_with_a_limit_finds_the_files_it_finds_without(self):
        base = Path(self._tmp.name)
        for name in ("a.txt", "sub/b.txt", "sub/deeper/c.txt"):
            self.manager.upload_obj(f"test/bulk/{name}", b"x")
        self.manager.upload_obj("elsewhere/d.txt", b"x")
        self.addCleanup(self.manager.delete_path, "elsewhere")
        os.symlink(base / "elsewhere", base / "test/bulk/to_a_dir")
        os.symlink(base / "test/bulk/a.txt", base / "test/bulk/to_a_file")
        os.symlink(base / "nowhere", base / "test/bulk/dangling")

        everything = self.manager.ls("test/bulk")

        # no links
        self.assertEqual(
            sorted(everything),
            ["test/bulk/a.txt", "test/bulk/sub/b.txt", "test/bulk/sub/deeper/c.txt"],
        )
        self.assertEqual(
            sorted(self.manager.ls("test/bulk", limit=10)), sorted(everything)
        )
        self.assertEqual(self.manager.ls("test/nothing", limit=10), [])

    def test_walk_lists_the_files_under_a_folder_with_their_sizes(self):
        base = Path(self._tmp.name)
        for name, data in (
            ("a.txt", b"1"),
            ("sub/b.txt", b"22"),
            ("sub/deeper/c", b"333"),
        ):
            self.manager.upload_obj(f"test/bulk/{name}", data)
        self.manager.upload_obj("test/bulk_2/d.txt", b"4444")  # a sibling, not under it
        self.manager.upload_obj("elsewhere/e.txt", b"x")
        self.addCleanup(self.manager.delete_path, "elsewhere")
        os.symlink(base / "elsewhere", base / "test/bulk/to_a_dir")
        os.symlink(base / "test/bulk/a.txt", base / "test/bulk/to_a_file")
        os.symlink(base / "nowhere", base / "test/bulk/dangling")

        for folder in ("test/bulk", "test/bulk/"):
            # symbolic links left out
            self.assertEqual(
                sorted(self.manager.walk(folder)),
                [
                    ("test/bulk/a.txt", 1),
                    ("test/bulk/sub/b.txt", 2),
                    ("test/bulk/sub/deeper/c", 3),
                ],
            )
        self.assertEqual(list(self.manager.walk("test/bulk/a.txt")), [])
        self.assertEqual(list(self.manager.walk("test/nothing")), [])
        self.assertEqual(
            sorted(o.path for o in self.manager.walk("test")),
            [
                "test/bulk/a.txt",
                "test/bulk/sub/b.txt",
                "test/bulk/sub/deeper/c",
                "test/bulk_2/d.txt",
            ],
        )

    def test_walk_calls_no_stat_but_its_directory_entries(self):
        for i in range(3):
            self.manager.upload_obj(f"test/bulk/sub{i}/{i}.dat", b"x")

        with (
            mock.patch("os.stat", wraps=os.stat) as stat,
            mock.patch("os.lstat", wraps=os.lstat) as lstat,
        ):
            objects = list(self.manager.walk("test/bulk"))

        self.assertEqual(len(objects), 3)
        # the directory entries' own stat (DirEntry.stat), not os.stat; os.lstat only
        # for the names in the folder's path, checked once for a link (crosses_link)
        self.assertEqual((stat.call_count, lstat.call_count), (0, 2))

    def test_a_folder_is_checked_for_links_once_not_once_per_object(self):
        deep = "test/" + "/".join(f"level{i}" for i in range(20))
        for i in range(30):
            self.manager.upload_obj(f"{deep}/f{i % 3}/{i}.dat", b"x")
        manager = FilesystemManager(self._tmp.name)  # a registration's: no folder known

        with mock.patch("os.lstat", wraps=os.lstat) as lstat:
            for i in range(30):
                manager.copy_obj(
                    f"{deep}/f{i % 3}/{i}.dat", f"{deep}/copy/f{i % 3}/{i}.dat"
                )

        copies = [c for c in lstat.call_args_list if str(c.args[0]).endswith(".dat")]
        self.assertEqual(len(copies), 30)  # the type of each copy, once
        # Each name of the sources' folders once, and a copy's folder once it is there.
        # 30 objects 21 folders deep would make 600 or more checked once per object.
        self.assertLessEqual(lstat.call_count - len(copies), len(deep.split("/")) + 10)
        self.assertEqual(len(list(self.manager.walk(f"{deep}/copy"))), 30)

    def test_walk_skips_a_file_deleted_since_its_folder_was_read(self):
        for name in ("a.txt", "b.txt"):
            self.manager.upload_obj(f"test/bulk/{name}", b"x")
        objects = self.manager.walk("test/bulk")

        first = next(objects)
        self.manager.delete_obj(
            "test/bulk/b.txt" if first.path.endswith("a.txt") else "test/bulk/a.txt"
        )

        self.assertEqual(list(objects), [])

    def test_listings_skip_a_folder_they_may_not_read(self):
        for name in ("a.txt", "locked/b.txt"):
            self.manager.upload_obj(f"test/bulk/{name}", b"x")
        scandir = os.scandir

        def refused(path):
            if path.endswith("locked"):
                raise PermissionError(13, "Permission denied", path)
            return scandir(path)

        with mock.patch("os.scandir", refused):
            self.assertEqual(self.manager.ls("test/bulk"), ["test/bulk/a.txt"])
            self.assertEqual(
                [o.path for o in self.manager.walk("test/bulk")], ["test/bulk/a.txt"]
            )

    def test_is_missing_says_a_file_is_not_there(self):
        with self.assertRaises(FileNotFoundError) as missing:
            self.manager.download_obj("test/none")

        self.assertTrue(self.manager.is_missing(missing.exception))
        self.assertFalse(self.manager.is_missing(PermissionError("x")))

    def test_copies_make_each_folder_once_and_one_link_an_object(self):
        for i in range(12):
            self.manager.upload_obj(f"test/bulk/s{i % 3}/{i}.dat", b"x")
        self.manager.upload_obj("test/out/kept.txt", b"k")  # a folder there already
        pairs = [
            (f"test/bulk/s{i % 3}/{i}.dat", f"test/out/d{i % 3}/e/{i}.dat")
            for i in range(12)
        ]
        manager = FilesystemManager(self._tmp.name)  # a registration's: no folder known

        with (
            mock.patch("os.mkdir", wraps=os.mkdir) as mkdir,
            mock.patch("os.link", wraps=os.link) as link,
            mock.patch("os.stat", wraps=os.stat) as stat,
            mock.patch("os.lstat", wraps=os.lstat) as lstat,
        ):
            manager.copy_objs(pairs)

        self.assertEqual(link.call_count, 12)
        # One mkdir per destination folder not known yet: test/out (there already:
        # EEXIST) and the 3 + 3 new ones. The folder test is known from the check of
        # the sources' folders.
        self.assertEqual(mkdir.call_count, 1 + 6)
        self.assertEqual(stat.call_count, 0)
        # the type of each copy, once
        copies = [c for c in lstat.call_args_list if str(c.args[0]).endswith(".dat")]
        self.assertEqual(len(copies), 12)
        self.assertEqual(
            sorted(o.path for o in self.manager.walk("test/out")),
            sorted([dst for _, dst in pairs] + ["test/out/kept.txt"]),
        )

    def test_a_copy_into_a_folder_deleted_since_it_was_made_makes_it_again(self):
        self.manager.upload_obj("test/bulk/src.txt", b"data")
        self.manager.copy_obj("test/bulk/src.txt", "test/out/sub/a.txt")
        self.manager.delete_path("test/out")

        self.manager.copy_obj("test/bulk/src.txt", "test/out/sub/a.txt")

        self.assertEqual(self.manager.download_obj("test/out/sub/a.txt"), b"data")
        with self.assertRaises(FileNotFoundError):
            self.manager.copy_obj("test/bulk/none.txt", "test/out/sub/b.txt")

    def test_a_copy_under_a_folder_deleted_since_it_was_made_makes_it_again(self):
        self.manager.upload_obj("test/bulk/src.txt", b"data")
        self.manager.copy_obj("test/bulk/src.txt", "test/out/sub/a.txt")
        self.manager.delete_path("test/out")

        # a new folder under the known one deleted
        self.manager.copy_obj("test/bulk/src.txt", "test/out/other/b.txt")

        self.assertEqual(self.manager.download_obj("test/out/other/b.txt"), b"data")

    def test_copy_obj_takes_a_link_to_the_same_file_as_the_copy(self):
        self.manager.upload_obj("test/bulk/src.txt", b"data")
        self.manager.upload_obj("test/bulk/other.txt", b"other")

        self.manager.copy_obj("test/bulk/src.txt", "test/out/dst.txt")
        self.manager.copy_obj("test/bulk/src.txt", "test/out/dst.txt")  # made again

        self.assertEqual(self.manager.download_obj("test/out/dst.txt"), b"data")
        with self.assertRaises(FileExistsError):
            self.manager.copy_obj("test/bulk/other.txt", "test/out/dst.txt")

    def test_bulk_delete(self):
        count = 25
        for i in range(count):
            self.manager.upload_obj(f"test/bulk/{i:04d}.dat", b"x")
        self.manager.delete_path("test/bulk")
        self.assertFalse(self.manager.path_exists("test/bulk"))


class FilesystemManagerSymbolicLinkTests(TestCase):
    """A symbolic link is no object and no operation follows it.

    A link that a plugin wrote in its output (``out``) can point to another user's
    folder (``other``).
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls._tmp.name)
        cls.manager = FilesystemManager(cls._tmp.name)
        cls.manager.create_container()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        for path in ("test/out/a.txt", "other/dir/secret.txt", "other/dir/sub/s.txt"):
            self.manager.upload_obj(path, b"x")
        for top in ("test", "other"):
            self.addCleanup(self.manager.delete_path, top)
        os.symlink("a.txt", self.base / "test/out/to_a_file")
        os.symlink("../../other/dir", self.base / "test/out/to_a_dir")

    def other(self):
        return sorted(o.path for o in self.manager.walk("other"))

    def test_a_walk_yields_what_is_irregular_only_when_asked(self):
        os.symlink(self.base / "nowhere", self.base / "test/out/dangling")
        os.mkfifo(self.base / "test/out/fifo")

        objects = list(self.manager.walk("test/out", irregular=True))

        self.assertEqual(
            [o for o in objects if not isinstance(o, IrregularFile)],
            [("test/out/a.txt", 1)],
        )
        self.assertEqual(
            sorted(o.path for o in objects if isinstance(o, IrregularFile)),
            [
                "test/out/dangling",
                "test/out/fifo",
                "test/out/to_a_dir",
                "test/out/to_a_file",
            ],
        )
        self.assertEqual(list(self.manager.walk("test/out")), [("test/out/a.txt", 1)])

    def test_a_link_to_a_file_is_no_object(self):
        self.assertFalse(self.manager.obj_exists("test/out/to_a_file"))
        self.assertEqual(self.manager.ls("test/out/to_a_file"), [])
        self.assertEqual(self.manager.ls("test/out"), ["test/out/a.txt"])

    def test_no_path_operation_goes_through_a_link(self):
        for path in (
            "test/out/to_a_dir",
            "test/out/to_a_dir/",
            "test/out/to_a_file",
            "test/out/to_a_dir/secret.txt",
            "test/out/to_a_dir/sub/",
        ):
            with self.subTest(path=path):
                self.assertTrue(self.manager.crosses_link(path))
                self.assertEqual(self.manager.ls(path), [])
                self.assertEqual(list(self.manager.walk(path)), [])
                self.assertFalse(self.manager.path_exists(path))
        for path in ("test/out", "test/out/a.txt", "test/out/new/b.txt", ""):
            with self.subTest(path=path):
                self.assertFalse(self.manager.crosses_link(path))

        self.manager.delete_path("test/out/to_a_dir/sub/")
        for src in ("test/out/to_a_dir/", "test/out/to_a_dir/sub/"):
            self.manager.move_path(src, "test/out/moved/")
            self.manager.copy_path(src, "test/out/copied/")
        for dst in ("test/out/to_a_dir", "test/out/to_a_dir/a.txt"):
            with self.subTest(dst=dst):
                with self.assertRaisesRegex(ValueError, "symbolic link"):
                    self.manager.move_path("test/out/a.txt", dst)
                with self.assertRaisesRegex(ValueError, "symbolic link"):
                    self.manager.copy_path("test/out/a.txt", dst)

        self.assertEqual(self.other(), ["other/dir/secret.txt", "other/dir/sub/s.txt"])
        self.assertEqual(self.manager.ls("test/out"), ["test/out/a.txt"])

    def test_renaming_leaves_a_link_alone_whatever_its_name(self):
        os.symlink("../../other/dir", self.base / "test/out/,,")  # only commas
        self.manager.upload_obj("test/out/x,y.txt", b"x")
        self.manager.upload_obj("other/dir/v,w.txt", b"x")

        self.assertEqual(self.manager.sanitize_obj_names("test/out/to_a_dir"), {})
        self.manager.sanitize_obj_names("test/out")

        self.assertEqual(
            sorted(p.name for p in (self.base / "test/out").iterdir()),
            [",,", "a.txt", "to_a_dir", "to_a_file", "xy.txt"],
        )
        self.assertEqual(
            self.other(),
            ["other/dir/secret.txt", "other/dir/sub/s.txt", "other/dir/v,w.txt"],
        )

    def test_no_operation_on_one_object_goes_through_a_link(self):
        through = (
            lambda: self.manager.obj_exists("test/out/to_a_dir/secret.txt"),
            lambda: self.manager.download_obj("test/out/to_a_dir/secret.txt"),
            lambda: self.manager.upload_obj("test/out/to_a_dir/new.txt", b"x"),
            lambda: self.manager.copy_obj(
                "test/out/a.txt", "test/out/to_a_dir/sub/a.txt"
            ),
            lambda: self.manager.delete_obj("test/out/to_a_dir/secret.txt"),
        )
        for i, operation in enumerate(through):
            with self.subTest(i=i), self.assertRaisesRegex(ValueError, "symbolic link"):
                operation()
        as_the_file = (
            lambda: self.manager.download_obj("test/out/to_a_file"),
            lambda: self.manager.upload_obj("test/out/to_a_file", b"y"),
        )
        for i, operation in enumerate(as_the_file):
            with self.subTest(i=i), self.assertRaises(OSError):  # O_NOFOLLOW
                operation()

        self.manager.delete_obj("test/out/to_a_file")  # the link, not what it points to

        self.assertFalse((self.base / "test/out/to_a_file").is_symlink())
        self.assertEqual(self.manager.download_obj("test/out/a.txt"), b"x")
        self.assertEqual(self.other(), ["other/dir/secret.txt", "other/dir/sub/s.txt"])

    def test_what_names_nothing_is_no_link_and_no_object(self):
        os.symlink(self.base / "nowhere", self.base / "test/out/dangling")
        os.mkfifo(self.base / "test/out/fifo")
        long_name = "n" * 300  # longer than a name may be

        for path in ("test/out/dangling", "test/out/dangling/x"):
            with self.subTest(path=path):
                self.assertTrue(self.manager.crosses_link(path))
        for path in (
            "test/out/a.txt/x",
            f"test/out/{long_name}",
            f"test/{long_name}/x",
        ):
            with self.subTest(path=path):
                self.assertFalse(self.manager.crosses_link(path))
                self.assertFalse(self.manager.obj_exists(path))
                self.assertFalse(self.manager.path_exists(path))
        self.assertFalse(self.manager.obj_exists("test/out/fifo"))
        self.assertFalse(self.manager.path_exists("test/out/fifo"))

    def test_no_copy_lands_through_a_link_or_on_one(self):
        for dst in ("test/out/to_a_dir/a.txt", "test/out/to_a_dir/new/a.txt"):
            with (
                self.subTest(dst=dst),
                self.assertRaisesRegex(ValueError, "symbolic link"),
            ):
                self.manager.copy_objs([("test/out/a.txt", dst)])
        with self.assertRaises(FileExistsError):  # the link is not the copy
            self.manager.copy_objs([("test/out/a.txt", "test/out/to_a_file")])

        self.assertTrue((self.base / "test/out/to_a_file").is_symlink())
        self.assertEqual(self.other(), ["other/dir/secret.txt", "other/dir/sub/s.txt"])

    def test_a_copy_of_a_link_is_refused_never_what_it_points_to(self):
        # a link listed as a file, or made a link since it was listed
        with self.assertRaisesRegex(ValueError, "not a regular file"):
            self.manager.copy_obj("test/out/to_a_file", "test/copy/to_a_file")

        self.assertFalse(os.path.lexists(self.base / "test/copy/to_a_file"))
        self.assertEqual(self.manager.download_obj("test/out/a.txt"), b"x")

    def test_a_tree_at_a_link_or_through_one_is_empty_and_leaves_them_out(self):
        for path in (
            "test/out/to_a_dir",
            "test/out/to_a_dir/",
            "test/out/to_a_file",
            "test/out/to_a_dir/secret.txt",
            "test/out/to_a_dir/sub",
        ):
            with self.subTest(path=path):
                self.assertEqual(list(self.manager.tree(path)), [])
        self.assertEqual(list(self.manager.tree("test/out")), [("test/out/a.txt", 1)])
        self.assertEqual(list(self.manager.tree("test")), [("test/out/a.txt", 1)])

    def test_deleting_a_folder_deletes_its_links_not_what_they_point_to(self):
        self.manager.delete_path("test/out/")

        self.assertFalse((self.base / "test/out").exists())
        self.assertEqual(self.other(), ["other/dir/secret.txt", "other/dir/sub/s.txt"])

    def test_a_folder_copy_leaves_out_what_is_no_object(self):
        os.mkfifo(self.base / "test/out/fifo")

        self.manager.copy_path("test/out/", "test/copy/")

        self.assertEqual(
            [p.name for p in (self.base / "test/copy").iterdir()], ["a.txt"]
        )
