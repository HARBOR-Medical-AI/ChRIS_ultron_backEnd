"""Tests for the registration of plugin instance output files (HARBOR-planning #155).

They test it at scale and when it runs again, on a storage of their own
(``mock_storage``). The registration makes one walk of the output and inserts a batch
of rows at a time. It resumes after a worker died and stops when overtaken.
"""

import io
import logging
import math
import os
import tracemalloc
import types
import zipfile
from collections import Counter
from pathlib import Path
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import connection
from django.db.models.fields.files import FieldFile
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from rest_framework.serializers import ValidationError

from core import registration
from core.models import ChrisFile, ChrisFolder, ChrisLinkFile, path_in_use
from core.registration import BatchSizer
from core.storage import IrregularFile, StorageManager, StorageObject
from core.storage.helpers import mock_storage
from core.storage.plain_fs import FilesystemManager
from filebrowser.serializers import FileBrowserFolderSerializer
from plugins.models import Plugin, PluginMeta, PluginParameter
from plugininstances.models import (
    BoolParameter,
    PluginInstance,
    PluginInstanceLock,
    StrParameter,
)
from plugininstances.services import abstractjobs, assembly, pluginjobs
from plugininstances.tests.test_abstractjobs import Clock
from plugininstances.tests.test_pluginjobs import assemble, input_walker
from plugininstances.tests.test_transitions import NEWER_RUN, PluginInstanceFixture
from userfiles.models import UserFile
from userfiles.serializers import UserFileSerializer


class Killed(BaseException):
    """What a worker that dies does to the registration it runs: nothing catches it."""


def fixed_batches(size):
    """Keep every batch at a fixed size: each sizer starts there and learns nothing."""

    def init(sizer, *args, **kwargs):
        sizer.size = size

    return mock.patch.multiple(
        BatchSizer, __init__=init, took=lambda sizer, rows, seconds: None
    )


def file_inserts(fail_at=None, error=None, after=None):
    """Have the ``fail_at``-th insert of files raise ``error`` instead.

    Call ``after()`` after each one that ran (``core.registration.insert_rows``).
    """
    real, count = registration.insert_rows, []

    def insert_rows(model, rows, sizer):
        if model is not UserFile:
            return real(model, rows, sizer)
        count.append(len(rows))
        if len(count) == fail_at:
            raise error
        real(model, rows, sizer)
        if after is not None:
            after()

    return mock.patch.object(registration, "insert_rows", insert_rows)


class OutputRegistrationFixture(PluginInstanceFixture):
    """A plugin instance registering its output files on a storage of its own.

    The files are written there with ``write``. ``job`` and ``register`` run its
    registration. Its remote is mocked: the job ended successfully and its JSON lists
    the files written.
    """

    def setUp(self):
        super().setUp()
        storage = mock_storage(settings)
        self.storage = storage.__enter__()
        self.addCleanup(storage.__exit__, None, None, None)
        self.inst = self.instance("registeringFiles")
        self.output = self.inst.get_output_path()
        self.names = []

    def write(self, names, data=b"12345"):
        base = Path(settings.MEDIA_ROOT) / self.output
        for name in names:
            path = base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.names += names

    def job(self, remote_status="finishedSuccessfully"):
        job = pluginjobs.PluginInstanceAppJob(
            PluginInstance.objects.get(pk=self.inst.pk)
        )
        job._get_status = mock.Mock(return_value={"compute": {"status": remote_status}})
        job._get_job_json_data = mock.Mock(
            return_value={
                "job_output_path": self.output,
                "rel_file_paths": list(self.names),
            }
        )
        job.enqueue_run = mock.Mock()  # the remote cleanup
        return job

    def register(self):
        job = self.job()
        job.register_output()
        return job

    def rows(self):
        return ChrisFile.objects.filter(fname__startswith=self.output + "/")

    def status(self):
        inst = PluginInstance.objects.get(pk=self.inst.pk)
        return inst.status, inst.size, inst.error_code


class ScaleTests(OutputRegistrationFixture, TestCase):
    FILES = 100_000
    FOLDERS = 400
    BATCH = 1000

    def test_a_large_output_is_registered_a_batch_at_a_time_with_one_stat_per_file(
        self,
    ):
        per_folder = self.FILES // self.FOLDERS
        self.write(
            [
                f"d{i % 20}/e{i}/f{j}.dat"
                for i in range(self.FOLDERS)
                for j in range(per_folder)
            ],
            b"x",
        )
        job = self.job()
        stats, folder_stats = [], []
        names = self.output.split("/")
        folders = {
            str(Path(settings.MEDIA_ROOT, *names[:i])) for i in range(1, len(names) + 1)
        }  # the output and the folders above

        def counted(real):
            def call(path, *args, **kwargs):
                try:
                    name = str(os.fspath(path))
                except TypeError:  # a file descriptor
                    name = ""
                if self.output + "/" in name:
                    stats.append(name)
                elif name in folders:  # checked for links (crosses_link), not per file
                    folder_stats.append(name)
                return real(path, *args, **kwargs)

            return call

        tracemalloc.start()
        try:
            with (
                fixed_batches(self.BATCH),
                mock.patch("os.stat", counted(os.stat)),
                mock.patch("os.lstat", counted(os.lstat)),
                mock.patch("os.path.getsize", counted(os.path.getsize)),
                mock.patch.object(
                    FieldFile, "size", new_callable=mock.PropertyMock
                ) as size,
                mock.patch.object(
                    job.storage_manager, "walk", wraps=job.storage_manager.walk
                ) as walk,
                CaptureQueriesContext(connection) as queries,
            ):
                job.register_output()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(self.status(), ("finishedSuccessfully", self.FILES, ""))
        self.assertEqual(self.rows().count(), self.FILES)
        # one walk, and no stat of an output file but the walk's own (DirEntry.stat)
        walk.assert_called_once_with(self.output, irregular=True)
        self.assertEqual((stats, size.call_count), ([], 0))
        self.assertLessEqual(len(folder_stats), 2 * len(names))

        # the savepoints of each insert's atomic block are the test transaction's
        sql = [q["sql"] for q in queries if "SAVEPOINT" not in q["sql"]]
        batches = math.ceil(self.FILES / self.BATCH)
        file_inserts = [q for q in sql if q.startswith('INSERT INTO "core_chrisfile"')]
        folder_inserts = [
            q for q in sql if q.startswith('INSERT INTO "core_chrisfolder"')
        ]
        claim_checks = [
            q
            for q in sql
            if q.startswith("SELECT 1 AS")
            and '"plugininstances_plugininstancelock"' in q
        ]
        self.assertEqual(len(file_inserts), batches)
        # a batch's folders: two levels at most, a statement each
        self.assertLessEqual(len(folder_inserts), 2 * batches)
        # the claim checked before each batch
        self.assertGreaterEqual(len(claim_checks), batches)
        self.assertLess(len(sql), 4 * batches + 50)
        # what it holds grows with the paths it expects, not with a row per file
        self.assertLess(peak, 400 * self.FILES)


class ResumeTests(OutputRegistrationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.write([f"sub{i % 7}/f{i}.txt" for i in range(2500)])

    def test_a_registration_a_dead_worker_left_is_resumed_once_per_file(self):
        with (
            fixed_batches(500),
            file_inserts(fail_at=3, error=Killed()),
            self.assertRaises(Killed),
        ):
            self.register()

        self.assertEqual(self.rows().count(), 1000)  # two batches committed
        self.assertEqual(self.status(), ("registeringFiles", 0, ""))

        with fixed_batches(500), CaptureQueriesContext(connection) as queries:
            job = self.register()  # the task redelivered

        self.assertTrue(job._resume)
        self.assertEqual(self.status(), ("finishedSuccessfully", 2500 * 5, ""))
        self.assertEqual(self.rows().count(), 2500)
        inserts = [
            q["sql"]
            for q in queries
            if q["sql"].startswith('INSERT INTO "core_chrisfile"')
        ]
        # the batches the first run committed are not inserted again, and no insert
        # fails on a row there already
        self.assertEqual(len(inserts), 3)
        self.assertFalse([sql for sql in inserts if "ON CONFLICT" in sql])

    def test_the_next_attempt_after_a_soft_time_limit_resumes(self):
        with (
            fixed_batches(1000),
            file_inserts(fail_at=2, error=SoftTimeLimitExceeded()),
            self.assertRaises(SoftTimeLimitExceeded),
        ):
            self.register()

        with fixed_batches(1000):
            self.register()

        self.assertEqual(self.status(), ("finishedSuccessfully", 2500 * 5, ""))
        self.assertEqual(self.rows().count(), 2500)


class RunAgainTests(OutputRegistrationFixture, TestCase):
    def test_a_run_again_finds_the_objects_the_first_run_renamed(self):
        self.write(["a,b/c,d.txt", "e.txt"])
        first = self.job()
        first._end_registration = mock.Mock(side_effect=Killed())

        with self.assertRaises(Killed):
            first.register_output()  # renamed the objects, then its worker died

        self.assertTrue(self.storage.obj_exists(f"{self.output}/ab/cd.txt"))
        self.register()  # the job JSON names the objects as the plugin wrote them

        self.assertEqual(self.status(), ("finishedSuccessfully", 10, ""))
        self.assertEqual(
            sorted(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/ab/cd.txt", f"{self.output}/e.txt"],
        )

    def test_a_run_again_after_the_renames_of_object_storage_finds_them(self):
        self.write(["a,b/c,d.txt", "e.txt"])
        first = self.job()
        # object storage's rename: each object copied to its new name and deleted
        first.storage_manager.sanitize_obj_names = types.MethodType(
            StorageManager.sanitize_obj_names, first.storage_manager
        )
        first._end_registration = mock.Mock(side_effect=Killed())

        with self.assertRaises(Killed):
            first.register_output()

        self.assertFalse(self.storage.obj_exists(f"{self.output}/a,b/c,d.txt"))
        self.register()

        self.assertEqual(self.status(), ("finishedSuccessfully", 10, ""))
        self.assertEqual(self.rows().count(), 2)

    def test_the_renamed_objects_are_walked_again_at_once_after_a_slow_walk(self):
        self.write(["a,b.txt", "c.txt"])
        job = self.job()
        job.storage_env = "swift"
        clock, walk = Clock(), job.storage_manager.walk
        walks = []

        def slow(folder, **kwargs):
            walks.append(folder)
            clock.now += 70  # longer than the minute of tries after the first walk
            return walk(folder, **kwargs)

        job.storage_manager.walk = slow
        with mock.patch.object(abstractjobs, "time", clock):
            job.register_output()

        self.assertEqual(self.status(), ("finishedSuccessfully", 10, ""))
        self.assertEqual((len(walks), clock.sleeps), (2, []))

    def test_a_run_overtaken_deletes_no_link_file_its_walk_meets(self):
        self.write(["out.txt"])
        link = f"{self.output}/home_foo_uploads.chrislink"
        self.storage.upload_obj(link, b"home/foo/uploads")  # a newer run's, no row yet
        job = self.job()
        job._registration_token = job._claim_registration()
        self.job()._claim_registration()  # the newer run's
        registrar = registration.FileRegistrar(
            UserFile, self.user, registration.FolderIndex(self.output, self.user)
        )

        with self.assertRaises(registration.Stopped):
            job._walk_output(self.output, registrar, set())

        self.assertTrue(self.storage.obj_exists(link))

    def test_a_run_overtaken_before_renaming_renames_nothing(self):
        self.write(["a,b.txt", "c.txt"])
        job = self.job()
        walk = job.storage_manager.walk

        def walked_then_overtaken(folder, **kwargs):
            yield from walk(folder, **kwargs)
            PluginInstanceLock.objects.filter(plugin_inst_id=self.inst.pk).update(
                owner_token=NEWER_RUN
            )

        job.storage_manager.walk = walked_then_overtaken
        job.register_output()

        self.assertTrue(self.storage.obj_exists(f"{self.output}/a,b.txt"))
        self.assertEqual(self.status(), ("registeringFiles", 0, ""))

    def test_files_missing_after_a_job_that_failed_keep_the_rows_found(self):
        self.write(["a.txt", "b.txt"])
        self.names.append("gone.txt")

        with (
            mock.patch.object(abstractjobs, "time", Clock()),
            self.assertLogs("plugininstances.services", "ERROR") as logs,
        ):
            self.job("finishedWithError").register_output()

        self.assertIn("[CODE14,", logs.output[0])
        self.assertEqual(self.status(), ("finishedWithError", 10, "CODE14"))
        self.assertEqual(self.rows().count(), 2)

    def test_the_files_of_a_zip_are_registered_once_when_run_again(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("a.txt", "123")
            zf.writestr("sub/b.txt", "45")

        for _ in range(2):  # the second run resumes the first
            PluginInstance.objects.filter(pk=self.inst.pk).update(
                status="registeringFiles"
            )
            job = self.job()
            job.pfcon_client.pfcon_innetwork = False
            job._get_job_zip_data = mock.Mock(return_value=archive.getvalue())
            job.register_output()

        self.assertEqual(self.status(), ("finishedSuccessfully", 5, ""))
        self.assertEqual(
            sorted(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/a.txt", f"{self.output}/sub/b.txt"],
        )

    def test_an_overtaken_run_stops_before_its_next_batch_and_writes_nothing_more(self):
        self.write([f"f{i}.txt" for i in range(30)])

        def a_newer_run_claims_it():
            PluginInstanceLock.objects.filter(plugin_inst_id=self.inst.pk).update(
                owner_token=NEWER_RUN
            )

        with fixed_batches(10), file_inserts(after=a_newer_run_claims_it):
            self.register()

        self.assertEqual(self.rows().count(), 10)
        self.assertEqual(self.status(), ("registeringFiles", 0, ""))

    def test_names_with_commas_are_left_alone_when_every_file_is_found(self):
        self.write(["a.txt"])
        Path(settings.MEDIA_ROOT, self.output, "stray,b.txt").write_bytes(
            b"x"
        )  # not the job's
        job = self.job()

        with mock.patch.object(job.storage_manager, "sanitize_obj_names") as rename:
            job.register_output()

        rename.assert_not_called()
        self.assertEqual(self.status(), ("finishedSuccessfully", 5, ""))

    def test_names_a_later_listing_shows_are_renamed_on_that_try(self):
        self.write(["a,b.txt", "c,d.txt"])
        job = self.job()
        storage = job.storage_manager
        # object storage's rename, and a listing that shows c,d.txt only from the second
        storage.sanitize_obj_names = types.MethodType(
            StorageManager.sanitize_obj_names, storage
        )
        walk, walks = storage.walk, []

        def lagging(folder, **kwargs):
            walks.append(folder)
            return (
                obj
                for obj in walk(folder, **kwargs)
                if len(walks) > 2 or not obj.path.endswith("c,d.txt")
            )

        storage.walk = lagging
        with mock.patch.object(abstractjobs, "time", Clock()):
            job.register_output()

        self.assertEqual(self.status(), ("finishedSuccessfully", 10, ""))
        self.assertEqual(
            sorted(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/ab.txt", f"{self.output}/cd.txt"],
        )

    def test_an_overtaken_run_looks_no_further_for_missing_files(self):
        self.write(["a.txt"])
        self.names.append("gone.txt")
        job = self.job()
        walk, walks = job.storage_manager.walk, []

        def walked_then_overtaken(folder, **kwargs):
            walks.append(folder)
            yield from walk(folder, **kwargs)
            PluginInstanceLock.objects.filter(plugin_inst_id=self.inst.pk).update(
                owner_token=NEWER_RUN
            )

        job.storage_manager.walk = walked_then_overtaken
        clock = Clock()
        with mock.patch.object(abstractjobs, "time", clock):
            job.register_output()

        self.assertEqual((len(walks), clock.sleeps), (1, [1]))
        self.assertEqual(self.status(), ("registeringFiles", 0, ""))

    def copy(self, source, size, destination):
        """Return an assembly step that copies an object into the output folder."""
        return lambda assembly: assembly.copy(
            StorageObject(source, size), f"{assembly.output}/{destination}"
        )

    def test_a_copy_lands_at_the_path_of_its_row_and_a_run_again_keeps_it(self):
        source = "home/foo/uploads/a,b.txt"
        self.storage.upload_obj(source, b"123")

        for _ in range(2):  # a run again finds the copy and the row there
            assemble(self.job(), self.copy(source, 3, "home_foo_uploads/a,b.txt"))

        self.assertFalse(
            self.storage.obj_exists(f"{self.output}/home_foo_uploads/a,b.txt")
        )
        self.assertEqual(
            self.storage.download_obj(f"{self.output}/home_foo_uploads/ab.txt"), b"123"
        )
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/home_foo_uploads/ab.txt"],
        )

    def test_a_copy_that_fails_fails_with_code09(self):
        source = "home/foo/uploads/a.txt"
        self.storage.upload_obj(source, b"123")
        job = self.job()

        with (
            mock.patch.object(
                job.storage_manager, "copy_objs", side_effect=OSError("refused")
            ),
            self.assertLogs("plugininstances.services", "ERROR") as logs,
            self.assertRaisesRegex(OSError, "refused"),
        ):
            assemble(job, self.copy(source, 3, "home_foo_uploads/a.txt"))

        self.assertIn("[CODE09,", logs.output[0])
        self.assertEqual(job.c_plugin_inst.error_code, "CODE09")
        self.assertFalse(self.rows().exists())

    def test_a_link_file_that_cannot_be_written_fails_with_code09(self):
        ChrisFolder.objects.get_or_create(
            path="home/foo/uploads", defaults={"owner": self.user}
        )
        job = self.job()

        with (
            mock.patch.object(
                job.storage_manager, "upload_obj", side_effect=OSError("refused")
            ),
            self.assertLogs("plugininstances.services", "ERROR") as logs,
            self.assertRaisesRegex(OSError, "refused"),
        ):
            assemble(
                job, lambda assembly: assembly.link("home/foo/uploads", assembly.output)
            )

        self.assertIn("[CODE09,", logs.output[0])
        self.assertEqual(job.c_plugin_inst.error_code, "CODE09")
        self.assertFalse(
            ChrisLinkFile.objects.filter(parent_folder=self.inst.output_folder).exists()
        )

    def test_a_path_that_is_not_plain_is_not_expected(self):
        job = self.job()

        for path in ("a/./b.txt", "a/../b.txt", "../b.txt", "a.chrislink", ", ,"):
            job._expect(path)
        job._expect("a//b.txt")  # its empty name dropped

        # the rows are inserted in bulk, without the check of ChrisFile.save
        self.assertEqual(job._expected, {"a/b.txt"})

    def test_a_plugin_link_file_another_run_deleted_is_no_failure(self):
        job = self.job()
        missing = f"{self.output}/evil.chrislink"

        job._refuse(missing, "link file")  # gone already: no CODE07

        self.assertEqual(job.c_plugin_inst.error_code, "")

    def test_the_files_of_a_zip_with_commas_are_renamed_and_registered(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("x,y/a,b.txt", "123")
        job = self.job()
        job.pfcon_client.pfcon_innetwork = False
        job._get_job_zip_data = mock.Mock(return_value=archive.getvalue())

        job.register_output()

        self.assertEqual(self.status(), ("finishedSuccessfully", 3, ""))
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/xy/ab.txt"],
        )

    def test_what_is_not_a_regular_file_or_a_folder_is_deleted_and_not_missing(self):
        self.write(["a.txt"])
        media = Path(settings.MEDIA_ROOT)
        base = media / self.output
        self.storage.upload_obj("home/foo/uploads/elsewhere/b.txt", b"b")
        os.symlink(base / "a.txt", base / "link.txt")
        os.symlink(base / "a.txt", base / "l,ink.txt")
        os.symlink(media / "home/foo/uploads/elsewhere", base / "to_a_dir")
        os.symlink(base / "nowhere", base / "dangling")
        os.mkfifo(base / "fifo")
        # a remote's file list may name them, and what is under a link to a folder
        self.names += ["link.txt", "l,ink.txt", "to_a_dir/b.txt", "dangling", "fifo"]

        logging.disable(logging.INFO)  # setUp disables WARNING and below
        with self.assertLogs("plugininstances.services", "WARNING") as logs:
            self.register()

        self.assertEqual(self.status(), ("finishedSuccessfully", 5, ""))
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)), [f"{self.output}/a.txt"]
        )
        self.assertEqual([p.name for p in base.iterdir()], ["a.txt"])
        self.assertEqual(len(logs.output), 5)
        self.assertTrue(
            all("symbolic link or special file" in line for line in logs.output)
        )
        self.assertTrue(self.storage.obj_exists("home/foo/uploads/elsewhere/b.txt"))

    def test_a_symbolic_link_that_cannot_be_deleted_fails_with_code07(self):
        self.write(["a.txt"])
        base = Path(settings.MEDIA_ROOT) / self.output
        os.symlink(base / "a.txt", base / "link.txt")
        job = self.job()

        logging.disable(logging.INFO)  # setUp disables WARNING and below
        with (
            mock.patch.object(
                job.storage_manager, "delete_obj", side_effect=PermissionError("denied")
            ),
            self.assertLogs("plugininstances.services", "WARNING") as logs,
        ):
            job.register_output()

        self.assertTrue(any("[CODE07," in line for line in logs.output))
        self.assertEqual(self.status(), ("cancelled", 0, "CODE07"))
        self.assertTrue((base / "link.txt").is_symlink())

    def test_the_copies_of_a_folder_leave_its_symbolic_links_out(self):
        folder = "home/foo/uploads/in"
        media = Path(settings.MEDIA_ROOT)
        self.storage.upload_obj(f"{folder}/a.txt", b"a")
        self.storage.upload_obj("home/foo/uploads/elsewhere/s.txt", b"s")
        os.symlink(media / "home/foo/uploads/elsewhere/s.txt", media / folder / "link")
        os.symlink(media / "home/foo/uploads/elsewhere", media / folder / "to_a_dir")
        # rows of both folders, as when the second was a folder and not yet a link
        for path in (folder, f"{folder}/to_a_dir"):
            ChrisFolder.objects.get_or_create(path=path, defaults={"owner": self.user})
        job = self.job()

        listed = list(input_walker(job).objects(folder))  # a ts plugin's input

        def step(assembly):
            for path in (folder, f"{folder}/to_a_dir"):
                assembly.copy_tree(path)

        assemble(job, step)

        self.assertEqual([obj.path for obj in listed], [f"{folder}/a.txt"])
        copied = list(self.storage.walk(self.output, irregular=True))
        self.assertEqual(copied, [(f"{self.output}/home_foo_uploads_in/a.txt", 1)])
        self.assertNotIsInstance(copied[0], IrregularFile)
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/home_foo_uploads_in/a.txt"],
        )

    def test_a_copy_never_lands_where_a_link_the_plugin_wrote_points(self):
        folder = "home/foo/uploads/in"
        media = Path(settings.MEDIA_ROOT)
        self.storage.upload_obj(f"{folder}/a.txt", b"a")
        self.storage.upload_obj("home/bar/uploads/keep.txt", b"k")  # another user's
        out = media / self.output
        out.mkdir(parents=True, exist_ok=True)
        os.symlink(media / "home/bar/uploads", out / "home_foo_uploads_in")
        ChrisFolder.objects.get_or_create(path=folder, defaults={"owner": self.user})
        job = self.job()

        with (
            self.assertLogs("plugininstances.services", "ERROR") as logs,
            self.assertRaisesRegex(ValueError, "symbolic link"),
        ):
            assemble(job, lambda assembly: assembly.copy_tree(folder))

        self.assertIn("[CODE09,", logs.output[0])
        self.assertEqual(
            [p.name for p in (media / "home/bar/uploads").iterdir()], ["keep.txt"]
        )

    def test_a_link_hides_no_listed_file_that_renaming_finds(self):
        self.write(["a,"])  # expected as 'a', where the plugin also wrote a link
        base = Path(settings.MEDIA_ROOT) / self.output
        os.symlink(base / "a,", base / "a")

        logging.disable(logging.INFO)  # setUp disables WARNING and below
        with self.assertLogs("plugininstances.services", "WARNING"):
            self.register()

        self.assertEqual(self.status(), ("finishedSuccessfully", 5, ""))
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)), [f"{self.output}/a"]
        )
        self.assertFalse((base / "a").is_symlink())

    def test_nothing_is_stored_in_an_output_its_plugin_may_still_write(self):
        path = f"{self.output}/x.txt"
        serializer = UserFileSerializer()
        request = mock.Mock()
        request.user = self.user

        self.assertTrue(path_in_use(path))
        self.assertTrue(path_in_use(f"{self.output}/sub/y.txt"))
        with (
            mock.patch.dict(serializer.context, {"request": request}, clear=True),
            self.assertRaisesRegex(ValidationError, "may still be running"),
        ):
            serializer.validate_upload_path(path)

        # in use: active, or cancelled while its remote job may still run. Not in use:
        # cancelled with no remote job or an ended cleanup, or finished (any cleanup).
        for status, cleanup, in_use in (
            ("created", "notStarted", True),
            ("cancelled", "deletingData", True),
            ("cancelled", "deletingContainers", True),
            ("cancelled", "failed", False),
            ("cancelled", "notStarted", False),
            ("cancelled", "complete", False),
            ("finishedSuccessfully", "deletingData", False),
            ("finishedWithError", "failed", False),
        ):
            PluginInstance.objects.filter(pk=self.inst.pk).update(
                status=status, remote_cleanup_status=cleanup
            )
            with self.subTest(status=status, cleanup=cleanup):
                self.assertIs(path_in_use(path), in_use)

    def test_a_link_file_another_run_inserted_is_taken_if_it_links_the_same_path(self):
        linked = "home/foo/uploads"
        ChrisFolder.objects.get_or_create(path=linked, defaults={"owner": self.user})
        folder = self.inst.output_folder
        name = linked.replace("/", "_")
        with mock.patch("core.models.connect_storage", return_value=self.storage):
            ChrisLinkFile(path=linked, owner=self.user, parent_folder=folder).save(
                name=name
            )  # the other run's

        assemble(self.job(), lambda assembly: assembly.link(linked, assembly.output))
        self.assertEqual(ChrisLinkFile.objects.filter(parent_folder=folder).count(), 1)

        ChrisLinkFile.objects.filter(parent_folder=folder).update(
            path="home/foo/elsewhere"
        )
        with (
            self.assertLogs("plugininstances.services", "ERROR") as logs,
            self.assertRaisesRegex(ValueError, "links home/foo/elsewhere, not"),
        ):
            assemble(
                self.job(), lambda assembly: assembly.link(linked, assembly.output)
            )
        self.assertIn("[CODE09,", logs.output[0])

    def test_a_soft_time_limit_while_a_link_file_is_written_reaches_its_task(self):
        link = ChrisLinkFile(
            path="home/foo/uploads",
            owner=self.user,
            parent_folder=self.inst.output_folder,
        )
        link.save(name="l")

        with (
            mock.patch("core.models.connect_storage", return_value=self.storage),
            mock.patch.object(
                self.storage, "delete_obj", side_effect=SoftTimeLimitExceeded()
            ),
            self.assertRaises(SoftTimeLimitExceeded),
        ):
            link.save(name="l")

    def test_a_link_file_another_task_deleted_meanwhile_is_written_again(self):
        link = ChrisLinkFile(
            path="home/foo/uploads",
            owner=self.user,
            parent_folder=self.inst.output_folder,
        )
        link.save(name="l")
        storage, delete = self.storage, self.storage.delete_obj

        def deleted_first_by_another_task(path):
            delete(path)
            delete(path)  # nothing left: this task's delete comes second

        with (
            mock.patch("core.models.connect_storage", return_value=storage),
            mock.patch.object(storage, "delete_obj", deleted_first_by_another_task),
        ):
            link.save(name="l")

        self.assertEqual(storage.download_obj(link.fname.name), b"home/foo/uploads")

        with (
            mock.patch("core.models.connect_storage", return_value=storage),
            mock.patch.object(storage, "delete_obj", side_effect=RuntimeError("503")),
            self.assertRaisesRegex(RuntimeError, "503"),
        ):
            link.save(name="l")  # still there: the delete failed

    def test_a_link_file_counts_the_bytes_of_its_object(self):
        ChrisFolder.objects.get_or_create(
            path="home/foo/uploads", defaults={"owner": self.user}
        )
        job = self.job()

        assemble(
            job, lambda assembly: assembly.link("home/foo/uploads/", assembly.output)
        )

        link = ChrisLinkFile.objects.get(parent_folder=self.inst.output_folder)
        self.assertEqual(
            job.c_plugin_inst.size, len(self.storage.download_obj(link.fname.name))
        )


class InputZipTests(OutputRegistrationFixture, TestCase):
    def test_the_zip_of_inputs_holds_each_object_once_and_what_links_lead_to(self):
        for path in ("home/foo/uploads/in/a.txt", "home/foo/uploads/other/b.txt"):
            self.storage.upload_obj(path, b"x")
        self.storage.upload_obj(
            "home/foo/uploads/in/o.chrislink", b"home/foo/uploads/other"
        )
        ChrisFolder.objects.get_or_create(
            path="home/foo/uploads/other", defaults={"owner": self.user}
        )
        job = self.job()

        archive = zipfile.ZipFile(
            job.create_zip_file(["home/foo/uploads/in", "home/foo/uploads/in/"])
        )

        self.assertEqual(
            sorted(archive.namelist()),
            ["a.txt", "home/foo/uploads/other/b.txt", "o.chrislink"],
        )
        self.assertEqual(archive.read("o.chrislink"), b"home/foo/uploads/other")

    def test_a_linked_path_that_starts_like_the_inputs_is_zipped_at_its_whole_path(
        self,
    ):
        self.storage.upload_obj("home/foo/uploads/in/a.txt", b"x")
        self.storage.upload_obj("home/foo/uploads/in_old/z.txt", b"z")
        self.storage.upload_obj(
            "home/foo/uploads/in/o.chrislink", b"home/foo/uploads/in_old"
        )
        ChrisFolder.objects.get_or_create(
            path="home/foo/uploads/in_old", defaults={"owner": self.user}
        )

        archive = zipfile.ZipFile(self.job().create_zip_file(["home/foo/uploads/in"]))

        self.assertEqual(
            sorted(archive.namelist()),
            ["a.txt", "home/foo/uploads/in_old/z.txt", "o.chrislink"],
        )

    def test_two_objects_at_one_name_are_both_zipped_and_the_last_one_extracted(self):
        for path, data in (
            ("home/foo/uploads/x/a.txt", b"x"),
            ("home/foo/uploads/y/a.txt", b"y"),
        ):
            self.storage.upload_obj(path, data)

        with self.assertWarns(UserWarning):  # zipfile's "Duplicate name"
            archive = zipfile.ZipFile(
                self.job().create_zip_file(
                    ["home/foo/uploads/x/a.txt", "home/foo/uploads/y/a.txt"]
                )
            )

        # as an in-network pfcon's copies, which overwrite one another
        self.assertEqual(archive.namelist(), ["a.txt", "a.txt"])
        self.assertEqual(archive.read(archive.infolist()[-1]), b"y")

    def test_a_path_that_names_a_file_is_zipped_at_its_name(self):
        self.storage.upload_obj("home/foo/uploads/in/a.txt", b"x")

        archive = zipfile.ZipFile(
            self.job().create_zip_file(["home/foo/uploads/in/a.txt"])
        )

        self.assertEqual(archive.namelist(), ["a.txt"])


class InputPathTests(OutputRegistrationFixture, TestCase):
    """The input paths of the assembly of an output (``LinkTargets``).

    The assembly copies their objects, or its link files link them.
    """

    @staticmethod
    def copies(path):
        return lambda assembly: assembly.copy_tree(path)

    @staticmethod
    def links(path):
        return lambda assembly: assembly.link(path, assembly.output)

    def refused(self, step, reason):
        """Run ``step`` as the assembly of the output, and check that it is refused.

        It fails with CODE17 for ``reason`` and adds nothing to the output.
        """
        job, before = self.job(), list(self.storage.walk(self.output))

        with (
            self.assertLogs("plugininstances.services", "ERROR") as logs,
            self.assertRaisesRegex(ValueError, "Invalid input path"),
        ):
            assemble(job, step)

        self.assertIn("[CODE17,", logs.output[0])
        self.assertIn(reason, logs.output[0])
        self.assertEqual(job.c_plugin_inst.error_code, "CODE17")
        self.assertEqual(list(self.storage.walk(self.output)), before)

    def folder(self, path):
        """Make a folder's row for the access check to find, and return its path."""
        ChrisFolder.objects.get_or_create(path=path, defaults={"owner": self.user})
        return path

    def test_a_path_whose_tree_meets_the_output_is_refused_however_written(self):
        self.write(["out.txt"])
        feed = "/".join(self.output.split("/")[:4])

        # the feed's folder, also with slashes and white space. Then the instance's
        # folder, the output folder and a folder in it (as the copies of a merge make).
        for path in (
            feed,
            f" /{feed}/",
            os.path.dirname(self.output),
            self.output,
            self.folder(f"{self.output}/sub"),
        ):
            for step in (self.copies(path), self.links(path)):
                with self.subTest(path=path):
                    self.refused(step, "pointing to the output dir")

    def test_the_output_of_a_running_job_is_not_read(self):
        running = self.instance("started")
        theirs = running.get_output_path()
        self.storage.upload_obj(f"{theirs}/x.txt", b"x")
        inside = self.folder(f"{theirs}/sub")
        feed = "/".join(theirs.split("/")[:4])
        logging.disable(logging.INFO)  # setUp disables WARNING and below

        # active, or cancelled while its job may still run (its cleanup waits for it).
        # Its output folder and a folder in it are refused. Its feed's folder above it
        # is read without it.
        for status, cleanup in (
            ("created", "notStarted"),
            ("started", "notStarted"),
            ("cancelled", "deletingData"),
            ("cancelled", "deletingContainers"),
        ):
            PluginInstance.objects.filter(pk=running.pk).update(
                status=status, remote_cleanup_status=cleanup
            )
            for path in (theirs, inside):
                with self.subTest(status=status, path=path):
                    self.refused(self.copies(path), "whose job may still be running")
            with (
                self.subTest(status=status, path=feed),
                self.assertLogs("plugininstances.services", "WARNING") as logs,
            ):
                assemble(self.job(), self.copies(feed))
                self.assertIn(
                    f"Reading {feed} for the output dir {self.output} without the "
                    f"output dirs",
                    logs.output[0],
                )
                self.assertIn(theirs, logs.output[0])
                self.assertFalse(self.rows().exists())

        # a link file to it reads nothing: it is written
        assemble(self.job(), self.links(theirs))
        self.assertEqual(
            ChrisLinkFile.objects.get(fname__startswith=self.output + "/").path, theirs
        )

        PluginInstance.objects.filter(pk=running.pk).update(
            remote_cleanup_status="complete"
        )
        assemble(self.job(), self.copies(theirs))

        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/{theirs.replace('/', '_')}/x.txt"],
        )

    def test_a_feed_is_read_within_the_outputs_its_check_found(self):
        theirs = self.instance("finishedSuccessfully")
        self.storage.upload_obj(f"{theirs.get_output_path()}/x.txt", b"x")
        feed = "/".join(theirs.get_output_path().split("/")[:4])
        # stored in the feed's folder, outside any output: not read
        self.storage.upload_obj(f"{feed}/notes/readme.txt", b"r")
        trees = assembly.LinkTargets.trees

        def checked_then_a_child_runs(targets, target):
            found = trees(targets, target)
            child = self.instance("started", previous=theirs)  # writes as it is walked
            self.storage.upload_obj(f"{child.get_output_path()}/y.txt", b"y")
            return found

        with mock.patch.object(
            assembly.LinkTargets,
            "trees",
            autospec=True,
            side_effect=checked_then_a_child_runs,
        ):
            assemble(self.job(), self.copies(feed))

        relative = theirs.get_output_path()[len(feed) + 1 :]
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/{feed.replace('/', '_')}/{relative}/x.txt"],
        )

    def test_an_instance_folder_is_read_within_its_own_and_its_descendants_outputs(
        self,
    ):
        theirs = self.instance("finishedSuccessfully")
        child = self.instance("finishedSuccessfully", previous=theirs)
        for inst, name in ((theirs, "x.txt"), (child, "y.txt")):
            self.storage.upload_obj(f"{inst.get_output_path()}/{name}", b"1")
        folder = os.path.dirname(theirs.get_output_path())

        assemble(self.job(), self.copies(folder))

        prefix = f"{self.output}/{folder.replace('/', '_')}"
        start = len(folder) + 1
        self.assertEqual(
            sorted(self.rows().values_list("fname", flat=True)),
            sorted(
                f"{prefix}/{inst.get_output_path()[start:]}/{name}"
                for inst, name in ((theirs, "x.txt"), (child, "y.txt"))
            ),
        )

    def test_an_instance_folder_is_read_without_the_outputs_of_its_running_children(
        self,
    ):
        theirs = self.instance("finishedSuccessfully")
        child = self.instance("started", previous=theirs)
        for inst, name in ((theirs, "x.txt"), (child, "y.txt")):
            self.storage.upload_obj(f"{inst.get_output_path()}/{name}", b"1")
        folder = os.path.dirname(theirs.get_output_path())
        logging.disable(logging.INFO)  # setUp disables WARNING and below

        with self.assertLogs("plugininstances.services", "WARNING") as logs:
            assemble(self.job(), self.copies(folder))

        self.assertIn(child.get_output_path(), logs.output[0])
        relative = theirs.get_output_path()[len(folder) + 1 :]
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/{folder.replace('/', '_')}/{relative}/x.txt"],
        )

    def test_an_output_that_holds_the_output_of_a_running_job_is_refused(self):
        theirs = self.instance("finishedSuccessfully")
        running = self.instance("started")
        # moved there before a move of a running output was refused
        moved = ChrisFolder.objects.create(
            path=f"{theirs.get_output_path()}/moved/data", owner=self.user
        )
        PluginInstance.objects.filter(pk=running.pk).update(output_folder=moved)
        feed = "/".join(theirs.get_output_path().split("/")[:4])

        self.refused(self.copies(feed), "holds the output dir of a plugin instance")

    def test_the_path_of_a_file_is_copied_into_a_folder_named_after_its_own(self):
        uploads = self.folder("home/foo/uploads/in")
        UserFile.objects.create(
            fname=f"{uploads}/a.txt",
            owner=self.user,
            parent_folder=ChrisFolder.objects.get(path=uploads),
        )
        self.storage.upload_obj(f"{uploads}/a.txt", b"abc")

        assemble(self.job(), self.copies(f"{uploads}/a.txt"))

        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/home_foo_uploads_in/a.txt"],
        )

    def test_a_folder_a_feeds_folder_was_moved_into_is_read_whole(self):
        theirs = self.instance("finishedSuccessfully")
        output = theirs.get_output_path()
        self.storage.upload_obj(f"{output}/x.txt", b"x")
        feed = "/".join(output.split("/")[:4])
        proj = self.folder("home/foo/uploads/proj")
        self.storage.upload_obj(f"{proj}/notes.txt", b"n")
        ChrisFolder.objects.get(path=feed).move(f"{proj}/feed")

        assemble(self.job(), self.copies(proj))

        prefix = f"{self.output}/{proj.replace('/', '_')}"
        self.assertEqual(
            sorted(self.rows().values_list("fname", flat=True)),
            sorted(
                [
                    f"{prefix}/feed/{output[len(feed) + 1 :]}/x.txt",
                    f"{prefix}/notes.txt",
                ]
            ),
        )

    def test_a_folder_made_in_a_feeds_folder_where_an_output_may_come_is_not_read(self):
        theirs = self.instance("finishedSuccessfully")
        folder = self.folder(f"{os.path.dirname(theirs.get_output_path())}/later_999")
        self.storage.upload_obj(f"{folder}/z.txt", b"z")
        logging.disable(logging.INFO)  # setUp disables WARNING and below

        with self.assertLogs("plugininstances.services", "WARNING") as logs:
            assemble(self.job(), self.copies(folder))

        self.assertIn(f"Reading nothing of {folder}", logs.output[0])
        self.assertFalse(self.rows().exists())

    def test_an_output_that_holds_the_output_of_a_running_job_is_refused_when_linked(
        self,
    ):
        theirs = self.instance("finishedSuccessfully")
        self.storage.upload_obj(f"{theirs.get_output_path()}/x.txt", b"x")
        running = self.instance("started")
        # moved there before moving a running output was refused
        moved = ChrisFolder.objects.create(
            path=f"{theirs.get_output_path()}/moved/data", owner=self.user
        )
        PluginInstance.objects.filter(pk=running.pk).update(output_folder=moved)

        # the output itself (read whole) and its instance's folder (read within outputs)
        for path in (
            theirs.get_output_path(),
            os.path.dirname(theirs.get_output_path()),
        ):
            with self.subTest(path=path):
                self.refused(self.copies(path), "whose job may still be running")

    def test_an_output_in_the_output_of_a_running_job_is_left_out_with_it(self):
        running = self.instance("started")
        theirs = self.instance("finishedSuccessfully")
        moved = ChrisFolder.objects.create(
            path=f"{running.get_output_path()}/moved/data", owner=self.user
        )
        PluginInstance.objects.filter(pk=theirs.pk).update(output_folder=moved)
        self.storage.upload_obj(f"{moved.path}/x.txt", b"x")
        feed = "/".join(running.get_output_path().split("/")[:4])
        logging.disable(logging.INFO)  # setUp disables WARNING and below

        with self.assertLogs("plugininstances.services", "WARNING") as logs:
            assemble(self.job(), self.copies(feed))

        self.assertIn(running.get_output_path(), logs.output[0])
        self.assertFalse(self.rows().exists())

    def test_the_warning_names_five_running_outputs_and_counts_the_others(self):
        theirs = self.instance("finishedSuccessfully")
        children = [self.instance("started", previous=theirs) for _ in range(7)]
        folder = os.path.dirname(theirs.get_output_path())
        logging.disable(logging.INFO)  # setUp disables WARNING and below

        with self.assertLogs("plugininstances.services", "WARNING") as logs:
            assemble(self.job(), self.copies(folder))

        self.assertEqual(len(logs.output), 1)
        self.assertTrue(logs.output[0].endswith(" and 2 more"))
        self.assertEqual(
            sum(child.get_output_path() in logs.output[0] for child in children), 5
        )

    def test_an_output_whose_path_only_starts_like_the_folders_is_not_under_it(self):
        theirs = self.instance("finishedSuccessfully")
        self.storage.upload_obj(f"{theirs.get_output_path()}/x.txt", b"x")
        folder = os.path.dirname(theirs.get_output_path())
        running = self.instance("started")
        PluginInstance.objects.filter(pk=running.pk).update(
            output_folder=ChrisFolder.objects.create(
                path=f"{folder}_old/data", owner=self.user
            )
        )
        logging.disable(logging.INFO)  # setUp disables WARNING and below

        with self.assertNoLogs("plugininstances.services", "WARNING"):
            assemble(self.job(), self.copies(folder))

        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/{folder.replace('/', '_')}/data/x.txt"],
        )

    def test_the_output_of_a_cancelled_job_whose_cleanup_failed_is_read(self):
        theirs = self.instance("cancelled")
        PluginInstance.objects.filter(pk=theirs.pk).update(
            remote_cleanup_status="failed"
        )
        self.storage.upload_obj(f"{theirs.get_output_path()}/x.txt", b"x")
        feed = "/".join(theirs.get_output_path().split("/")[:4])

        assemble(self.job(), self.copies(feed))

        relative = theirs.get_output_path()[len(feed) + 1 :]
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/{feed.replace('/', '_')}/{relative}/x.txt"],
        )


class RunningOutputMoveTests(OutputRegistrationFixture, TestCase):
    """A folder that holds a running output cannot be moved.

    The output is that of a plugin instance whose job may still be running. The plugin
    would go on writing into it where it lands.
    """

    def test_a_folder_that_holds_a_running_output_is_not_moved(self):
        output = self.inst.output_folder
        feed = ChrisFolder.objects.get(path="/".join(self.output.split("/")[:4]))
        request = mock.Mock()
        request.user = self.user

        for folder in (output, feed):
            with self.subTest(folder=folder.path):
                with self.assertRaisesRegex(ValueError, "may still be running"):
                    folder.move("home/foo/elsewhere")
                serializer = FileBrowserFolderSerializer(
                    folder,
                    data={"path": "home/foo/elsewhere"},
                    partial=True,
                    context={"request": request},
                )
                self.assertFalse(serializer.is_valid())
                self.assertIn("may still be running", str(serializer.errors))

        # cancelled with a failed cleanup: the remote said its job had ended, or the
        # cleanup gave up waiting for that. It no longer holds any move back.
        PluginInstance.objects.filter(pk=self.inst.pk).update(
            status="cancelled", remote_cleanup_status="failed"
        )
        feed.move("home/foo/elsewhere")
        self.assertTrue(
            ChrisFolder.objects.filter(path__startswith="home/foo/elsewhere/").exists()
        )


class AssemblyInterruptionTests(OutputRegistrationFixture, TestCase):
    """An interruption while the assembly copies or writes link files.

    A soft time limit is one, or a stop of a registration that another has taken over
    (``Stopped``). Either reaches the registration as it is, with no error code.
    """

    def setUp(self):
        super().setUp()
        self.target = "home/foo/uploads"
        ChrisFolder.objects.get_or_create(
            path=self.target, defaults={"owner": self.user}
        )
        self.storage.upload_obj(f"{self.target}/x.txt", b"x")
        source = StorageObject(f"{self.target}/x.txt", 1)
        self.steps = {
            "copy": lambda assembly: assembly.copy(source, f"{assembly.output}/x.txt"),
            "link": lambda assembly: assembly.link(self.target, assembly.output),
        }

    def test_a_soft_time_limit_in_a_copy_or_a_link_file_reaches_the_task(self):
        # copies made at close, a link file written at once (in link) or at close
        for step, method, batch in (
            ("copy", "copy_objs", 1000),
            ("link", "upload_obj", 1),
            ("link", "upload_obj", 1000),
        ):
            with self.subTest(step=step, batch=batch), fixed_batches(batch):
                job = self.job()

                with (
                    mock.patch.object(
                        job.storage_manager,
                        method,
                        side_effect=SoftTimeLimitExceeded(),
                    ),
                    self.assertNoLogs("plugininstances.services", "ERROR"),
                    self.assertRaises(SoftTimeLimitExceeded),
                ):
                    assemble(job, self.steps[step])
                self.assertEqual(job.c_plugin_inst.error_code, "")

    def test_a_registration_taken_over_stops_its_copies_and_link_files(self):
        for step in ("copy", "link"):
            with self.subTest(step=step):
                job = self.job()
                job.registration_overtaken = mock.Mock(return_value=True)

                with (
                    self.assertNoLogs("plugininstances.services", "ERROR"),
                    self.assertRaises(registration.Stopped),
                ):
                    assemble(job, self.steps[step])
                self.assertEqual(job.c_plugin_inst.error_code, "")
        self.assertFalse(self.storage.path_exists(self.output))


class UnextpathTests(OutputRegistrationFixture, TestCase):
    """The registration of the output of a plugin with an 'unextpath' parameter.

    It adds to the output a copy of each object under the parameter's path, or a link
    file to the path.
    """

    def setUp(self):
        super().setUp()
        self.path = "home/foo/uploads/in"
        self.storage.upload_obj(f"{self.path}/a.txt", b"abc")
        ChrisFolder.objects.get_or_create(path=self.path, defaults={"owner": self.user})

    def register_with(self, copies):
        job = self.job()
        job.get_plugin_instance_path_parameters = mock.Mock(
            return_value=({"--dir": self.path}, {})
        )
        job.copies_unextpath_objects = mock.Mock(return_value=copies)
        job.register_output()

    def test_the_objects_under_the_path_are_copied_with_filesystem_storage(self):
        self.register_with(copies=True)

        self.assertEqual(self.status(), ("finishedSuccessfully", 3, ""))
        self.assertEqual(
            list(self.rows().values_list("fname", flat=True)),
            [f"{self.output}/home_foo_uploads_in/a.txt"],
        )

    def test_the_path_is_linked_with_another_storage(self):
        self.register_with(copies=False)

        self.assertEqual(self.status(), ("finishedSuccessfully", len(self.path), ""))
        link = ChrisLinkFile.objects.get(fname__startswith=self.output + "/")
        self.assertEqual(
            (link.fname.name, link.path),
            (f"{self.output}/home_foo_uploads_in.chrislink", self.path),
        )
        self.assertFalse(self.rows().exists())

    def test_a_run_again_writes_the_link_file_whatever_the_first_left(self):
        self.register_with(copies=False)
        link = f"{self.output}/home_foo_uploads_in.chrislink"

        def object_deleted():  # as pfcon's fslink storage does when it lists the output
            self.storage.delete_obj(link)

        def row_not_inserted():  # an earlier run killed between the object and its row
            ChrisLinkFile.objects.filter(fname=link).delete()
            self.storage.upload_obj(link, self.path)

        for lost in (object_deleted, row_not_inserted):
            with self.subTest(lost=lost.__name__):
                lost()
                PluginInstance.objects.filter(pk=self.inst.pk).update(
                    status="registeringFiles"
                )

                self.register_with(copies=False)

                self.assertEqual(
                    self.status(), ("finishedSuccessfully", len(self.path), "")
                )
                self.assertEqual(
                    ChrisLinkFile.objects.get(fname__startswith=self.output + "/").path,
                    self.path,
                )
                self.assertEqual(self.storage.download_obj(link), self.path.encode())

    def test_a_folder_above_the_output_is_refused_before_anything_is_copied(self):
        self.write(["out.txt"])
        self.path = "/".join(self.output.split("/")[:4])  # the feed's folder

        with self.assertLogs("plugininstances.services", "ERROR") as logs:
            self.register_with(copies=True)

        self.assertIn("[CODE17,", logs.output[0])
        self.assertEqual(self.status(), ("cancelled", 0, "CODE17"))
        self.assertEqual(
            [obj.path for obj in self.storage.walk(self.output)],
            [f"{self.output}/out.txt"],
        )


class MergeFixture(OutputRegistrationFixture):
    """A 'ts' plugin instance registering its output (``merge``).

    Its registration assembles that output from the outputs of its input instances
    (``parent``). It does so on the storage of the test (HARBOR-planning #156).
    """

    def setUp(self):
        super().setUp()
        (meta, _) = PluginMeta.objects.get_or_create(
            name="pl-topologicalcopy", type="ts"
        )
        (self.ts_plugin, _) = Plugin.objects.get_or_create(meta=meta, version="0.1")
        self.ts_plugin.compute_resources.set([self.compute_resource])
        self.params = {
            name: PluginParameter.objects.create(
                plugin=self.ts_plugin, name=name, flag=f"--{name}", type=kind
            )
            for name, kind in (
                ("plugininstances", "string"),
                ("filter", "string"),
                ("groupByInstance", "boolean"),
            )
        }

    def parent(self, names, data=b"12345"):
        """Make a finished instance whose output holds ``names``, each with ``data``."""
        inst = self.instance("finishedSuccessfully")
        base = Path(settings.MEDIA_ROOT) / inst.get_output_path()
        for name in names:
            path = base / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return inst

    def merge(self, parents, filters=None, group=True, ids=None):
        """Make the instance registering its output a 'ts' instance of ``parents``.

        With ``ids`` it is an instance of those instead. It gets ``filters`` and
        ``groupByInstance`` as given.
        """
        inst = PluginInstance.objects.create(
            plugin=self.ts_plugin,
            owner=self.user,
            previous=parents[0],
            compute_resource=self.compute_resource,
        )
        ids = ids if ids is not None else [str(parent.pk) for parent in parents]
        StrParameter.objects.create(
            plugin_inst=inst,
            value=",".join(ids),
            plugin_param=self.params["plugininstances"],
        )
        if filters is not None:
            StrParameter.objects.create(
                plugin_inst=inst, value=filters, plugin_param=self.params["filter"]
            )
        BoolParameter.objects.create(
            plugin_inst=inst, value=group, plugin_param=self.params["groupByInstance"]
        )
        PluginInstance.objects.filter(pk=inst.pk).update(status="registeringFiles")
        self.inst = PluginInstance.objects.get(pk=inst.pk)
        self.output = self.inst.get_output_path()
        return self.inst

    def merged(self):
        """Map each merge output row's relative path to what its object holds."""
        start = len(self.output) + 1
        return {
            fname[start:]: self.storage.download_obj(fname)
            for fname in self.rows().values_list("fname", flat=True)
        }

    def link(self, inst, name, target):
        """Write a link file of CUBE's in an instance's output, pointing to a target."""
        folder = inst.output_folder
        with mock.patch("core.models.connect_storage", return_value=self.storage):
            ChrisLinkFile(path=target, owner=self.user, parent_folder=folder).save(
                name=name
            )


class MergeTests(MergeFixture, TestCase):
    def test_each_input_is_copied_into_a_folder_named_after_it(self):
        first = self.parent(["a.txt", "sub/b.txt"])
        second = self.parent(["a.txt", "c.txt"], b"678")
        self.merge([first, second])

        self.register()

        self.assertEqual(self.status(), ("finishedSuccessfully", 2 * 5 + 2 * 3, ""))
        self.assertEqual(
            self.merged(),
            {
                f"{first.pk}/a.txt": b"12345",
                f"{first.pk}/sub/b.txt": b"12345",
                f"{second.pk}/a.txt": b"678",
                f"{second.pk}/c.txt": b"678",
            },
        )

    def test_without_a_folder_for_each_input_the_first_copy_of_a_path_wins(self):
        first = self.parent(["a.txt"])
        second = self.parent(["a.txt", "c.txt"], b"678")
        self.merge([first, second], group=False)

        self.register()

        self.assertEqual(self.status(), ("finishedSuccessfully", 5 + 3, ""))
        self.assertEqual(self.merged(), {"a.txt": b"12345", "c.txt": b"678"})

    def test_the_filters_pair_with_the_inputs_by_position(self):
        first = self.parent(["a.txt", "a.dat"])
        second = self.parent(["b.txt", "b.dat"])
        third = self.parent(["c.txt", "c.dat"])
        # the second's filter empty, none for the third, and the first named again last
        self.merge(
            [first, second, third],
            filters=r"x,,[.]dat$",
            ids=[str(first.pk), str(second.pk), str(first.pk), str(third.pk)],
        )

        self.register()

        self.assertEqual(
            sorted(self.merged()),
            [
                f"{first.pk}/a.dat",
                f"{second.pk}/b.dat",
                f"{second.pk}/b.txt",
                f"{third.pk}/c.dat",
                f"{third.pk}/c.txt",
            ],
        )

    def test_a_file_the_plugin_wrote_keeps_its_place(self):
        first = self.parent(["a.txt", "b.txt"])
        self.merge([first])
        self.write([f"{first.pk}/a.txt"], b"mine")

        self.register()

        self.assertEqual(
            self.merged(), {f"{first.pk}/a.txt": b"mine", f"{first.pk}/b.txt": b"12345"}
        )
        self.assertEqual(self.status(), ("finishedSuccessfully", 4 + 5, ""))

    def test_the_files_the_plugin_wrote_are_registered_beside_the_copies(self):
        first = self.parent(["a.txt", "ab.txt", "sub/c.txt"])
        self.merge([first], group=False)
        self.write(["summary.json"], b"own")  # where no copy goes
        self.write(["a.txt"], b"mine")  # where a copy would go
        self.write(["a,b.txt"], b"comma")  # renamed to where a copy would go

        self.register()

        self.assertEqual(self.status(), ("finishedSuccessfully", 3 + 4 + 5 + 5, ""))
        merged = {
            "summary.json": b"own",
            "a.txt": b"mine",
            "ab.txt": b"comma",
            "sub/c.txt": b"12345",
        }
        self.assertEqual(self.merged(), merged)
        stored = {
            obj.path[len(self.output) + 1 :] for obj in self.storage.walk(self.output)
        }
        self.assertEqual(stored, set(merged))

    def test_a_linked_path_that_starts_like_the_inputs_is_copied_at_its_whole_path(
        self,
    ):
        first = self.parent(["a.txt"])
        old = first.get_output_path() + "_old"
        self.storage.upload_obj(f"{old}/z.txt", b"z")
        # the output folder of another instance, which is read whole
        PluginInstance.objects.filter(
            pk=self.instance("finishedSuccessfully").pk
        ).update(output_folder=ChrisFolder.objects.create(path=old, owner=self.user))
        self.link(first, "old", old)
        self.merge([first], group=False)

        self.register()

        self.assertEqual(
            sorted(path for path in self.merged() if not path.endswith(".chrislink")),
            ["a.txt", f"{old}/z.txt"],
        )

    def test_a_linked_folder_beside_an_inputs_output_adds_nothing(self):
        # the layout of the review of PR #755: a folder beside the input's output, in
        # its instance's folder and in no output. A later output may come under it.
        first = self.parent(["a.txt"])
        old = first.get_output_path() + "_old"
        ChrisFolder.objects.create(path=old, owner=self.user)
        self.storage.upload_obj(f"{old}/z.txt", b"z")
        self.link(first, "old", old)
        self.merge([first], group=False)
        logging.disable(logging.INFO)  # setUp disables WARNING and below

        with self.assertLogs("plugininstances.services", "WARNING") as logs:
            self.register()

        self.assertIn(f"Reading nothing of {old}", logs.output[0])
        self.assertEqual(
            sorted(path for path in self.merged() if not path.endswith(".chrislink")),
            ["a.txt"],
        )
        self.assertEqual(self.status()[0], "finishedSuccessfully")

    def test_a_link_to_a_feed_whose_outputs_all_may_run_adds_nothing_from_it(self):
        first = self.parent(["a.txt"])
        running = self.instance("started")
        self.storage.upload_obj(f"{running.get_output_path()}/x.txt", b"x")
        self.link(first, "f", "/".join(running.get_output_path().split("/")[:4]))
        self.merge([first], group=False)
        logging.disable(logging.INFO)  # setUp disables WARNING and below

        with self.assertLogs("plugininstances.services", "WARNING") as logs:
            self.register()

        self.assertIn(running.get_output_path(), logs.output[0])
        self.assertEqual(
            sorted(path for path in self.merged() if not path.endswith(".chrislink")),
            ["a.txt"],
        )
        self.assertEqual(self.status()[0], "finishedSuccessfully")

    def test_a_missing_input_fails_the_merge_with_code05_before_any_copy(self):
        first = self.parent(["a.txt"])
        self.merge([first], ids=[str(first.pk), "999999"])

        with self.assertLogs("plugininstances.services", "ERROR") as logs:
            self.register()

        self.assertIn("[CODE05,", logs.output[0])
        self.assertEqual(self.status(), ("cancelled", 0, "CODE05"))
        self.assertEqual(list(self.storage.walk(self.output)), [])

    def test_a_link_file_gets_a_link_file_of_its_own_and_its_objects_copied(self):
        target = "home/foo/uploads/in"
        for name in ("x.txt", "sub/y.txt"):
            self.storage.upload_obj(f"{target}/{name}", b"abc")
        ChrisFolder.objects.get_or_create(path=target, defaults={"owner": self.user})
        first = self.parent(["a.txt"])
        self.link(first, "in", target)
        self.merge([first])

        self.register()

        self.assertEqual(
            self.status(), ("finishedSuccessfully", 5 + 2 * 3 + len(target), "")
        )
        self.assertEqual(
            sorted(self.merged()),
            [
                f"{first.pk}/a.txt",
                f"{first.pk}/{target}/sub/y.txt",
                f"{first.pk}/{target}/x.txt",
            ],
        )
        link = ChrisLinkFile.objects.get(fname__startswith=self.output + "/")
        self.assertEqual(
            (link.fname.name, link.path),
            (f"{self.output}/{first.pk}/home_foo_uploads_in.chrislink", target),
        )
        self.assertEqual(self.storage.download_obj(link.fname.name), target.encode())

    def test_each_link_file_is_read_once_and_each_target_checked_once(self):
        target = "home/foo/uploads/in"
        self.storage.upload_obj(f"{target}/x.txt", b"abc")
        ChrisFolder.objects.get_or_create(path=target, defaults={"owner": self.user})
        parents = [self.parent(["a.txt"]) for _ in range(2)]
        for inst in parents:
            self.link(inst, "in", target)
        self.merge(parents)
        job = self.job()
        storage = job.storage_manager

        with (
            mock.patch.object(
                assembly, "validate_path_access", wraps=assembly.validate_path_access
            ) as access,
            mock.patch.object(
                storage, "download_obj", wraps=storage.download_obj
            ) as read,
            mock.patch.object(
                storage, "obj_exists", wraps=storage.obj_exists
            ) as exists,
        ):
            job.register_output()

        self.assertEqual(self.status()[0], "finishedSuccessfully")
        self.assertEqual(
            ChrisLinkFile.objects.filter(fname__startswith=self.output + "/").count(), 2
        )
        self.assertEqual(read.call_count, 2)  # a link file in each input
        self.assertEqual(access.call_count, 1)  # one target
        self.assertEqual(exists.call_count, 0)  # a folder: its row says so

    def test_a_link_file_the_walks_of_two_inputs_meet_is_read_once(self):
        target, inner = "home/foo/uploads/in", "home/foo/uploads/more"
        self.storage.upload_obj(f"{target}/x.txt", b"abc")
        self.storage.upload_obj(f"{target}/more.chrislink", inner.encode())
        self.storage.upload_obj(f"{inner}/y.txt", b"abc")
        for path in (target, inner):
            ChrisFolder.objects.get_or_create(path=path, defaults={"owner": self.user})
        parents = [self.parent(["a.txt"]) for _ in range(2)]
        for inst in parents:
            self.link(inst, "in", target)
        self.merge(parents)
        job = self.job()
        storage = job.storage_manager

        with mock.patch.object(
            storage, "download_obj", wraps=storage.download_obj
        ) as read:
            job.register_output()

        self.assertEqual(self.status()[0], "finishedSuccessfully")
        reads = Counter(call.args[0] for call in read.call_args_list)
        self.assertEqual(reads[f"{target}/more.chrislink"], 1)
        self.assertEqual(
            sorted(path for path in self.merged() if path.endswith("y.txt")),
            [f"{inst.pk}/{inner}/y.txt" for inst in parents],
        )

    def test_a_loop_of_links_ends(self):
        first = self.parent(["a.txt"])
        loop = "home/foo/uploads/loop"
        self.storage.upload_obj(f"{loop}/b.txt", b"abc")
        self.storage.upload_obj(
            f"{loop}/back.chrislink", first.get_output_path().encode()
        )
        ChrisFolder.objects.get_or_create(path=loop, defaults={"owner": self.user})
        self.link(first, "loop", loop)
        self.merge([first])

        self.register()

        self.assertEqual(self.status()[0], "finishedSuccessfully")
        self.assertEqual(
            sorted(self.merged()), [f"{first.pk}/a.txt", f"{first.pk}/{loop}/b.txt"]
        )

    def test_a_link_to_a_path_its_owner_may_not_access_fails_with_code17(self):
        other = self.user.__class__.objects.create_user(username="bar")
        ChrisFolder.objects.get_or_create(
            path="home/bar/uploads", defaults={"owner": other}
        )
        first = self.parent(["a.txt"])
        self.storage.upload_obj(
            f"{first.get_output_path()}/evil.chrislink", b"home/bar/uploads"
        )
        self.merge([first])

        with self.assertLogs("plugininstances.services", "ERROR") as logs:
            self.register()

        self.assertIn("[CODE17,", logs.output[0])
        self.assertEqual(self.status(), ("cancelled", 0, "CODE17"))
        self.assertEqual(list(self.storage.walk(self.output)), [])

    def test_a_refusal_met_after_copies_were_made_leaves_them_to_the_cleanup(self):
        other = self.user.__class__.objects.create_user(username="bar")
        ChrisFolder.objects.get_or_create(
            path="home/bar/uploads", defaults={"owner": other}
        )
        first = self.parent(["a.txt"])
        second = self.parent([])
        self.storage.upload_obj(
            f"{second.get_output_path()}/evil.chrislink", b"home/bar/uploads"
        )
        self.merge([first, second])

        with (
            fixed_batches(1),
            mock.patch.object(assembly.OutputAssembly, "CHUNK", 1),
            self.assertLogs("plugininstances.services", "ERROR") as logs,
        ):
            self.register()

        # the first input's copy and its row stay in the output of the cancelled
        # instance, whose remote cleanup deletes them
        self.assertIn("[CODE17,", logs.output[0])
        self.assertEqual(self.status(), ("cancelled", 5, "CODE17"))
        self.assertEqual(self.merged(), {f"{first.pk}/a.txt": b"12345"})

    def test_an_input_holding_the_output_of_a_running_job_fails_with_code17(self):
        first = self.parent(["a.txt"])
        running = self.instance("started")
        self.merge([first])
        # moved into the input's output before such a move was refused
        ChrisFolder.objects.filter(pk=running.output_folder.pk).update(
            path=f"{first.get_output_path()}/moved"
        )

        with self.assertLogs("plugininstances.services", "ERROR") as logs:
            self.register()

        self.assertIn("[CODE17,", logs.output[0])
        self.assertIn("whose job may still be running", logs.output[0])
        self.assertEqual(self.status(), ("cancelled", 0, "CODE17"))
        self.assertEqual(list(self.storage.walk(self.output)), [])

    def test_a_listing_or_a_link_file_that_fails_ends_the_merge_with_its_code(self):
        first = self.parent(["a.txt"])
        self.storage.upload_obj(f"{first.get_output_path()}/bad.chrislink", b"\xff\xfe")

        for code, patches in (
            ("CODE06", {"tree": OSError("unreachable")}),
            ("CODE08", {}),  # its contents are not UTF-8
        ):
            with self.subTest(code=code):
                self.merge([first])
                job = self.job()
                for name, error in patches.items():
                    setattr(job.storage_manager, name, mock.Mock(side_effect=error))

                with self.assertLogs("plugininstances.services", "ERROR") as logs:
                    job.register_output()

                errors = [line for line in logs.output if "[CODE" in line]
                self.assertEqual(len(errors), 1)
                self.assertIn(f"[{code},", errors[0])
                self.assertEqual(self.status(), ("cancelled", 0, code))

    def test_a_link_to_the_feed_of_the_output_fails_with_code17_however_written(self):
        first = self.parent(["a.txt"])
        self.merge([first])
        feed = "/".join(self.output.split("/")[:4])
        # read as the feed's folder, whose walk would meet the copies being made
        self.storage.upload_obj(
            f"{first.get_output_path()}/evil.chrislink", f"/{feed}/".encode()
        )

        with self.assertLogs("plugininstances.services", "ERROR") as logs:
            self.register()

        self.assertIn("[CODE17,", logs.output[0])
        self.assertEqual(self.status(), ("cancelled", 0, "CODE17"))
        self.assertEqual(list(self.storage.walk(self.output)), [])


class MergeRunAgainTests(MergeFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.first = self.parent([f"d{i % 5}/f{i}.txt" for i in range(1200)])
        self.merge([self.first])

    def test_a_merge_a_dead_worker_left_is_resumed_once_per_file(self):
        with (
            fixed_batches(400),
            mock.patch.object(assembly.OutputAssembly, "CHUNK", 400),
            file_inserts(fail_at=2, error=Killed()),
            self.assertRaises(Killed),
        ):
            self.register()

        self.assertEqual(self.rows().count(), 400)
        copied, copy_objs = [], FilesystemManager.copy_objs

        def counted(storage, pairs):
            pairs = list(pairs)
            copied.extend(pairs)
            copy_objs(storage, pairs)

        with (
            fixed_batches(400),
            mock.patch.object(assembly.OutputAssembly, "CHUNK", 400),
            mock.patch.object(FilesystemManager, "copy_objs", counted),
            mock.patch.object(
                registration.FileRegistrar,
                "registered",
                wraps=registration.FileRegistrar.registered,
            ) as asked,
            CaptureQueriesContext(connection) as queries,
        ):
            job = self.register()  # the task redelivered

        self.assertTrue(job._resume)
        self.assertEqual(self.status(), ("finishedSuccessfully", 1200 * 5, ""))
        self.assertEqual(self.rows().count(), 1200)
        # the copies whose rows the first run inserted are not made again: those of the
        # chunk whose rows it did not insert are
        self.assertEqual(len(copied), 800)
        # which rows there are is asked once a chunk, not again by its batch of rows.
        # No batch inserts a row that is there (then inserted again past conflicts).
        self.assertEqual(asked.call_count, 3)
        inserts = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('INSERT INTO "core_chrisfile"')
        ]
        self.assertTrue(inserts)
        self.assertEqual(sum("ON CONFLICT" in sql for sql in inserts), 0)

    def test_an_overtaken_merge_copies_no_more_and_writes_no_more_rows(self):
        job = self.job()
        copy_objs = job.storage_manager.copy_objs

        def copied_then_overtaken(pairs):
            copy_objs(pairs)
            PluginInstanceLock.objects.filter(plugin_inst_id=self.inst.pk).update(
                owner_token=NEWER_RUN
            )

        with (
            fixed_batches(400),
            mock.patch.object(assembly.OutputAssembly, "CHUNK", 400),
            mock.patch.object(
                job.storage_manager, "copy_objs", side_effect=copied_then_overtaken
            ) as copies,
        ):
            job.register_output()

        self.assertEqual(copies.call_count, 1)
        self.assertEqual(len(list(self.storage.walk(self.output))), 400)
        self.assertEqual(self.status(), ("registeringFiles", 0, ""))


class MergeScaleTests(MergeFixture, TestCase):
    FILES = 50_000
    FOLDERS = 200
    BATCH = 1000

    def test_a_merge_of_two_large_inputs_lists_each_once_and_links_each_object_once(
        self,
    ):
        per_folder = self.FILES // self.FOLDERS
        names = [
            f"d{i % 20}/e{i}/f{j}.dat"
            for i in range(self.FOLDERS)
            for j in range(per_folder)
        ]
        parents = [self.parent(names, b"x") for _ in range(2)]
        self.merge(parents)
        job = self.job()
        storage = job.storage_manager
        made, links, stats, lstats = [], [0], [0], [0]

        def counted(real, calls):
            def call(path, *args, **kwargs):
                if self.output + "/" in str(os.fspath(path)):
                    calls.append(path)
                return real(path, *args, **kwargs)

            return call

        def tallied(real, count):  # counted only: a list would hold every path
            def call(path, *args, **kwargs):
                if self.output + "/" in str(os.fspath(path)):
                    count[0] += 1
                return real(path, *args, **kwargs)

            return call

        def link(*args, **kwargs):  # counted only: a mock would hold every call
            links[0] += 1
            return os_link(*args, **kwargs)

        os_link = os.link

        tracemalloc.start()
        try:
            with (
                fixed_batches(self.BATCH),
                mock.patch("os.stat", tallied(os.stat, stats)),
                mock.patch("os.lstat", tallied(os.lstat, lstats)),
                mock.patch("os.mkdir", counted(os.mkdir, made)),
                mock.patch("os.link", link),
                mock.patch.object(FilesystemManager, "obj_exists") as exists,
                mock.patch.object(storage, "tree", wraps=storage.tree) as tree,
                mock.patch.object(storage, "walk", wraps=storage.walk) as walk,
                CaptureQueriesContext(connection) as queries,
            ):
                job.register_output()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        files = 2 * self.FILES
        self.assertEqual(self.status(), ("finishedSuccessfully", files, ""))
        self.assertEqual(self.rows().count(), files)
        # one listing per input and one walk of the output (before the copies, while
        # empty). One link an object, no object looked for, no stat of a copy but the
        # lstat of its type. A mkdir for each folder of the copies, each made new.
        self.assertEqual(
            sorted(call.args[0] for call in tree.call_args_list),
            sorted(parent.get_output_path() for parent in parents),
        )
        self.assertEqual(
            [call for call in walk.call_args_list if call.args[0] == self.output],
            [mock.call(self.output, irregular=True)],
        )
        self.assertEqual(links[0], files)
        exists.assert_not_called()
        self.assertEqual((stats[0], lstats[0]), (0, files))
        self.assertEqual(
            len([path for path in made if self.output + "/" in path]),
            2 * (1 + 20 + self.FOLDERS),
        )

        sql = [q["sql"] for q in queries if "SAVEPOINT" not in q["sql"]]
        batches = math.ceil(files / self.BATCH)
        file_inserts = [q for q in sql if q.startswith('INSERT INTO "core_chrisfile"')]
        self.assertEqual(len(file_inserts), batches)
        self.assertLess(len(sql), 4 * batches + 100)
        # what it holds grows with an input's paths at most, not with every path merged.
        # Most of it is the statements captured: about 270 bytes a file in all.
        self.assertLess(peak, 350 * files)
