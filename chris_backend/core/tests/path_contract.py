"""The contract of the operations on paths that every storage manager keeps.

It is mixed into each manager's tests. They give it ``self.manager``, and delete what it
leaves under ``test/``.
"""

from core.storage import IrregularFile


class PathContractTests:
    """A path names an object or a folder, and what is not there counts as deleted.

    It never names the objects of a sibling whose name only starts with it. No path goes
    through a symbolic link (only a filesystem has any: see its own tests).
    """

    def upload(self, *paths):
        for path in paths:
            self.manager.upload_obj(path, path.encode())

    def test_a_path_keeps_to_the_object_or_the_folder_it_names(self):
        manager = self.manager
        self.upload(
            "test/sib/feed_1/a.txt",
            "test/sib/feed_1/sub/b.txt",
            "test/sib/feed_10/c.txt",
            "test/sib/feed_1-x.txt",
        )

        self.assertEqual(
            sorted(manager.ls("test/sib/feed_1")),
            ["test/sib/feed_1/a.txt", "test/sib/feed_1/sub/b.txt"],
        )
        self.assertEqual(manager.ls("test/sib/feed_1-x.txt"), ["test/sib/feed_1-x.txt"])
        self.assertTrue(manager.path_exists("test/sib/feed_1"))
        self.assertTrue(manager.path_exists("test/sib/feed_1-x.txt"))
        # the start of names only
        self.assertFalse(manager.path_exists("test/sib/feed"))

        manager.copy_path("test/sib/feed_1", "test/sib/copy")
        self.assertEqual(
            sorted(manager.ls("test/sib/copy")),
            ["test/sib/copy/a.txt", "test/sib/copy/sub/b.txt"],
        )

        manager.move_path("test/sib/copy", "test/sib/moved")
        self.assertFalse(manager.path_exists("test/sib/copy"))
        self.assertEqual(
            manager.download_obj("test/sib/moved/sub/b.txt"),
            b"test/sib/feed_1/sub/b.txt",
        )

        manager.delete_path("test/sib/feed_1")
        self.assertFalse(manager.path_exists("test/sib/feed_1"))
        self.assertTrue(manager.obj_exists("test/sib/feed_10/c.txt"))
        self.assertTrue(manager.obj_exists("test/sib/feed_1-x.txt"))

        manager.delete_path("test/sib/feed_1-x.txt")  # an object
        self.assertFalse(manager.obj_exists("test/sib/feed_1-x.txt"))
        self.assertTrue(manager.obj_exists("test/sib/feed_10/c.txt"))

    def test_the_empty_path_names_nothing_and_a_slash_names_a_folder_only(self):
        manager = self.manager
        self.upload("test/f.txt", "test/d/x")

        self.assertEqual(manager.ls(""), [])
        self.assertFalse(manager.path_exists(""))
        self.assertEqual(manager.ls("test/f.txt/"), [])
        self.assertFalse(manager.path_exists("test/f.txt/"))
        self.assertEqual(manager.ls("test/d/"), ["test/d/x"])
        self.assertTrue(manager.path_exists("test/d/"))

        manager.delete_path("test/f.txt/")  # a folder, which is not there
        self.assertTrue(manager.obj_exists("test/f.txt"))

    def test_copying_or_moving_what_is_not_there_does_nothing(self):
        manager = self.manager
        self.upload("test/f.txt")

        for operation in (manager.copy_path, manager.move_path):
            with self.subTest(operation=operation.__name__):
                operation("test/none/", "test/other/")  # a folder no object was put in
                operation("test/none.txt", "test/other.txt")
                operation("test/f.txt/", "test/g/")  # a folder, which is not there

        self.assertFalse(manager.path_exists("test/other"))
        self.assertFalse(manager.path_exists("test/other.txt"))
        self.assertFalse(manager.path_exists("test/g"))
        self.assertTrue(manager.obj_exists("test/f.txt"))

    def test_deleting_what_is_not_there_is_no_error(self):
        self.upload("test/kept.txt")

        self.manager.delete_obj("test/none/a.txt")
        self.manager.delete_path("test/none")
        self.manager.delete_path("")  # names nothing, not the whole storage
        self.manager.delete_path("/")

        self.assertTrue(self.manager.obj_exists("test/kept.txt"))

    def test_without_links_a_walk_asked_for_irregular_files_walks_the_objects(self):
        self.upload("test/irr/a.txt", "test/irr/sub/b.txt")

        walked = sorted(self.manager.walk("test/irr", irregular=True))

        self.assertEqual(walked, [("test/irr/a.txt", 14), ("test/irr/sub/b.txt", 18)])
        self.assertFalse(any(isinstance(obj, IrregularFile) for obj in walked))
        for path in ("test/irr", "test/irr/", "test/irr/a.txt", "test/none/x", ""):
            with self.subTest(path=path):
                self.assertFalse(self.manager.crosses_link(path))

    def test_a_tree_lists_what_ls_lists_with_the_sizes(self):
        self.upload("test/tree/a.txt", "test/tree/sub/b.txt", "test/tree-x.txt")

        self.assertEqual(
            sorted(self.manager.tree("test/tree")),
            [("test/tree/a.txt", 15), ("test/tree/sub/b.txt", 19)],
        )
        self.assertEqual(
            sorted(self.manager.tree("test/tree/")),
            [("test/tree/a.txt", 15), ("test/tree/sub/b.txt", 19)],
        )
        self.assertEqual(
            list(self.manager.tree("test/tree/a.txt")), [("test/tree/a.txt", 15)]
        )
        for path in ("test/tree/a.txt/", "test/none", ""):
            with self.subTest(path=path):
                self.assertEqual(list(self.manager.tree(path)), [])

    def test_copies_of_objects_are_made_as_each_would_be(self):
        self.upload("test/cps/a.txt", "test/cps/sub/b.txt")

        self.manager.copy_objs(
            [
                ("test/cps/a.txt", "test/cpd/x/a.txt"),
                ("test/cps/sub/b.txt", "test/cpd/x/y/b.txt"),
            ]
        )

        self.assertEqual(
            self.manager.download_obj("test/cpd/x/a.txt"), b"test/cps/a.txt"
        )
        self.assertEqual(
            self.manager.download_obj("test/cpd/x/y/b.txt"), b"test/cps/sub/b.txt"
        )
        with self.assertRaises(Exception) as missing:
            self.manager.copy_objs([("test/cps/none.txt", "test/cpd/none.txt")])
        self.assertTrue(self.manager.is_missing(missing.exception))
