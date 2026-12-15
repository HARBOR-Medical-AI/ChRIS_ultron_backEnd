import logging
import os
from pathlib import Path
from unittest import mock

from django.test import TestCase
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.conf import settings
from rest_framework import serializers

from core.models import ChrisFile, ChrisFolder
from core.storage.helpers import mock_storage
from userfiles.models import UserFile
from userfiles.serializers import UserFileSerializer


CHRIS_SUPERUSER_PASSWORD = settings.CHRIS_SUPERUSER_PASSWORD


class UserFileSerializerTests(TestCase):
    def setUp(self):
        # avoid cluttered console output (for instance logging all the http requests)
        logging.disable(logging.WARNING)

        # create superuser chris (owner of root folders)
        self.chris_username = "chris"
        self.chris_password = CHRIS_SUPERUSER_PASSWORD

        self.username = "test"
        self.password = "testpass"  # nosemgrep - a test password

        # create the user and their home folder
        user = User.objects.create_user(username=self.username, password=self.password)
        ChrisFolder.objects.get_or_create(path=f"home/{self.username}", owner=user)

    def tearDown(self):
        # re-enable logging
        logging.disable(logging.NOTSET)

    def test_create(self):
        """Test that create makes a new UserFile at its upload path.

        The file gets the correct path, parent folder and permissions.
        """
        chris_user = User.objects.get(username=self.chris_username)
        user = User.objects.get(username=self.username)
        ancestor_folder_path = f"home/{self.username}/uploads/ancestor"
        (ancestor_folder, _) = ChrisFolder.objects.get_or_create(
            path=ancestor_folder_path, owner=user
        )
        ancestor_folder.grant_public_access()
        ancestor_folder.grant_user_permission(chris_user, "w")

        f = ContentFile("Test file".encode())
        f.name = "file1.txt"
        validated_data = {
            "upload_path": ancestor_folder_path + "/upload_folder/file1.txt",
            "owner": user,
            "fname": f,
        }

        userfiles_serializer = UserFileSerializer()
        user_file = userfiles_serializer.create(validated_data)

        self.assertEqual(
            user_file.fname.name, ancestor_folder_path + "/upload_folder/file1.txt"
        )
        self.assertEqual(
            user_file.parent_folder.path, ancestor_folder_path + "/upload_folder"
        )
        self.assertTrue(user_file.public)
        self.assertTrue(user_file.has_user_permission(chris_user, "w"))
        user_file.delete()

    def test_update(self):
        """Test that update moves a UserFile to the correct path."""
        owner = User.objects.get(username=self.username)
        upload_path = f"home/{self.username}/uploads/file1.txt"
        folder_path = os.path.dirname(upload_path)
        (parent_folder, _) = ChrisFolder.objects.get_or_create(
            path=folder_path, owner=owner
        )
        user_file = UserFile(parent_folder=parent_folder, owner=owner)
        user_file.fname.name = upload_path
        user_file.save()

        userfiles_serializer = UserFileSerializer()
        validated_data = {"upload_path": f"home/{self.username}/tests/file1.txt"}

        user_file.move = mock.Mock()
        user_file = userfiles_serializer.update(user_file, validated_data)
        user_file.move.assert_called_with(f"home/{self.username}/tests/file1.txt")

    def test_validate_upload_path_failure_contains_commas(self):
        """Test that validate_upload_path refuses a path with commas."""
        userfiles_serializer = UserFileSerializer()
        request = mock.Mock()
        request.user = User.objects.get(username=self.username)

        with mock.patch.dict(
            userfiles_serializer.context, {"request": request}, clear=True
        ):
            with self.assertRaises(serializers.ValidationError):
                upload_path = f"home/{self.username}/uploads/fol,der/fil,e1.txt"
                userfiles_serializer.validate_upload_path(upload_path)

    def test_validate_upload_path_failure_uploading_link_file(self):
        """Test that validate_upload_path refuses a path ending with .chrislink."""
        userfiles_serializer = UserFileSerializer()
        request = mock.Mock()
        request.user = User.objects.get(username=self.username)
        with mock.patch.dict(
            userfiles_serializer.context, {"request": request}, clear=True
        ):
            with self.assertRaises(serializers.ValidationError):
                upload_path = f"home/{self.username}/uploads/mylink.chrislink"
                userfiles_serializer.validate_upload_path(upload_path)

    def test_validate_upload_path_failure_does_not_start_with_home(self):
        """Test that validate_upload_path requires a path starting with 'home/'."""
        userfiles_serializer = UserFileSerializer()
        request = mock.Mock()
        request.user = User.objects.get(username=self.username)
        with mock.patch.dict(
            userfiles_serializer.context, {"request": request}, clear=True
        ):
            with self.assertRaises(serializers.ValidationError):
                userfiles_serializer.validate_upload_path("home")
            with self.assertRaises(serializers.ValidationError):
                userfiles_serializer.validate_upload_path("random/file1.txt")

    def test_validate_upload_path_failure_does_not_have_write_permission(self):
        """Test that validate_upload_path refuses a folder the user may not write to."""
        other = User.objects.create_user(username="other", password="pass")
        ChrisFolder.objects.get_or_create(path="home/other", owner=other)
        userfiles_serializer = UserFileSerializer()
        request = mock.Mock()
        request.user = User.objects.get(username=self.username)
        with mock.patch.dict(
            userfiles_serializer.context, {"request": request}, clear=True
        ):
            with self.assertRaisesRegex(
                serializers.ValidationError, "does not have write permission"
            ):
                userfiles_serializer.validate_upload_path("home/other/file1.txt")

    def test_validate_upload_path_failure_path_not_plain(self):
        """Test that validate_upload_path refuses empty, '.' and '..' path names."""
        userfiles_serializer = UserFileSerializer()
        request = mock.Mock()
        request.user = User.objects.get(username=self.username)

        with mock.patch.dict(
            userfiles_serializer.context, {"request": request}, clear=True
        ):
            for path in (
                f"home/{self.username}/uploads/../../chris/uploads/x.txt",
                f"home/{self.username}/uploads/./x.txt",
            ):
                with (
                    self.subTest(path=path),
                    self.assertRaisesRegex(serializers.ValidationError, "cannot be"),
                ):
                    userfiles_serializer.validate_upload_path(path)

    def test_validate_upload_path_failure_path_in_use(self):
        """Test that validate_upload_path refuses a path that a file already has.

        The file itself may keep its path.
        """
        user = User.objects.get(username=self.username)
        (folder, _) = ChrisFolder.objects.get_or_create(
            path=f"home/{self.username}/uploads", owner=user
        )
        taken = ChrisFile(owner=user, parent_folder=folder)
        taken.fname.name = f"home/{self.username}/uploads/taken.txt"
        taken.save()
        request = mock.Mock()
        request.user = user

        for serializer, refused in (
            (UserFileSerializer(), True),
            (UserFileSerializer(instance=taken), False),
        ):
            with (
                self.subTest(update=not refused),
                mock.patch.dict(serializer.context, {"request": request}, clear=True),
            ):
                if refused:
                    with self.assertRaisesRegex(
                        serializers.ValidationError, "already has path"
                    ):
                        serializer.validate_upload_path(taken.fname.name)
                else:
                    self.assertEqual(
                        serializer.validate_upload_path(taken.fname.name),
                        taken.fname.name,
                    )

    def test_validate_upload_path_failure_through_a_symbolic_link(self):
        """Test that validate_upload_path refuses a path through a symbolic link.

        The path is at or under a symbolic link in storage, one a running plugin wrote
        in its output. The upload would land in the folder the link points to.
        """
        user = User.objects.get(username=self.username)
        ChrisFolder.objects.get_or_create(path=f"home/{self.username}/out", owner=user)
        request = mock.Mock()
        request.user = user
        serializer = UserFileSerializer()

        with (
            mock_storage(settings) as storage,
            mock.patch.dict(serializer.context, {"request": request}, clear=True),
        ):
            storage.upload_obj(f"home/{self.username}/out/a.txt", b"a")
            storage.upload_obj("home/other/dir/secret.txt", b"s")
            os.symlink(
                "../../other/dir",
                Path(settings.MEDIA_ROOT) / f"home/{self.username}/out/to_a_dir",
            )

            for path in ("to_a_dir", "to_a_dir/x.txt"):
                with (
                    self.subTest(path=path),
                    self.assertRaisesRegex(
                        serializers.ValidationError, "already has path"
                    ),
                ):
                    serializer.validate_upload_path(f"home/{self.username}/out/{path}")

    def test_validate_upload_path_success(self):
        """Test that validate_upload_path accepts a valid path."""
        userfiles_serializer = UserFileSerializer()
        request = mock.Mock()
        request.user = User.objects.get(username=self.username)

        with mock.patch.dict(
            userfiles_serializer.context, {"request": request}, clear=True
        ):
            upload_path = f"home/{self.username}/uploads/file1.txt"
            self.assertEqual(
                userfiles_serializer.validate_upload_path(upload_path), upload_path
            )

    def test_validate_failure_missing_required_fields_on_create(self):
        """Test that validate requires the required fields in the data on create."""
        userfiles_serializer = UserFileSerializer()

        data = {"upload_path": f"home/{self.username}/uploads/file1.txt"}
        with self.assertRaises(serializers.ValidationError):
            userfiles_serializer.validate(data)

        f = ContentFile("Test file".encode())
        f.name = "file1.txt"
        data = {"fname": f}
        with self.assertRaises(serializers.ValidationError):
            userfiles_serializer.validate(data)

    def test_validate_removes_public_field_on_create(self):
        """Test that validate removes the 'public' field from the data on create."""
        userfiles_serializer = UserFileSerializer()

        f = ContentFile("Test file".encode())
        f.name = "file1.txt"
        data = {
            "upload_path": f"home/{self.username}/uploads/file1.txt",
            "fname": f,
            "public": True,
        }
        validated_data = userfiles_serializer.validate(data)
        self.assertNotIn("public", validated_data)
