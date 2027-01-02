import logging
import uuid
import os
import pathlib
import re
from contextlib import contextmanager
from typing import override

from celery.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, models, router, transaction
from django.db.models.deletion import Collector
from django.db.models.fields.files import FieldFile
from django.db.models.functions import Length
from django.db.models.signals import post_delete
from django.utils import timezone
from psycopg.errors import UniqueViolation
from django.dispatch import receiver
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User, Group

import django_filters
from django_filters.rest_framework import FilterSet

from plugininstances.enums import may_write_output

from .storage import connect_storage, is_plain_path


logger = logging.getLogger(__name__)


PERMISSION_CHOICES = [("r", "Read"), ("w", "Write")]


def validate_permission(permission):
    """Check that a permission value is valid, and return it."""
    perm_list = [p[0] for p in PERMISSION_CHOICES]
    if permission not in perm_list:
        raise ValueError(
            f"Invalid permission '{permission}'. Allowed values are: {perm_list}."
        )
    return permission


def user_can_access_obj(obj, user):
    """Return whether a user may read a folder, a file or a link file.

    The object is a ``ChrisFolder``, ``ChrisFile`` or ``ChrisLinkFile``.

    This is the canonical read-access rule. The user may read the object when they own
    it or are the superuser 'chris'. They also may when the object is public, or when
    they have any permission to it. That permission may come through a group of theirs.
    """
    return (
        obj.owner == user
        or user.username == "chris"
        or obj.public
        or obj.has_user_permission(user)
    )


def user_can_write_obj(obj, user):
    """Return whether a user may change a folder, file or link file, or add to it."""
    # the canonical write-access rule: public access, unlike permission, is read-only
    return (
        obj.owner == user
        or user.username == "chris"
        or obj.has_user_permission(user, "w")
    )


class PathAccessError(Exception):
    """The error ``validate_path_access`` raises when a user may not access a path.

    The message is a human-readable reason, fit to show to API clients.
    """

    pass


def validate_path_access(user: User | AnonymousUser, path: str) -> str:
    """Check whether the given user is allowed to access the given storage path.

    Enforces the structural path rules, the PUBLIC/SHARED link-target restriction
    and the owner/public/permission access rule. This is the single source of
    truth for path-access authorization.

    Returns the normalized path on success.
    Raises ``PathAccessError`` with a human-readable reason on failure.
    """
    path = path.strip().strip("/")
    if not is_plain_path(path):
        raise PathAccessError(f"This field may not reference an invalid path '{path}'.")
    path_parts = pathlib.Path(path).parts

    if len(path_parts) < 2:
        # trying to access a top-level folder or an unknown folder
        raise PathAccessError(
            f"This field may not reference a top-level folder path '{path}'."
        )

    if path_parts[0] not in ("home", "SERVICES", "PIPELINES"):
        raise PathAccessError(f"This field may not reference an invalid path '{path}'.")

    if len(path_parts) == 2 and path_parts[0] == "home":
        raise PathAccessError(
            f"This field may not reference a home folder path '{path}'."
        )

    if len(path_parts) == 3 and path_parts[0] == "home" and path_parts[2] == "feeds":
        raise PathAccessError(
            f"This field may not reference a home's feeds folder path '{path}'."
        )

    obj: ChrisFolder | ChrisFile | ChrisLinkFile
    try:
        obj = ChrisFolder.objects.get(path=path)
    except ChrisFolder.DoesNotExist:  # path is not a folder
        try:
            obj = ChrisFile.objects.get(fname=path)
        except ChrisFile.DoesNotExist:  # path is not a file
            try:
                obj = ChrisLinkFile.objects.get(fname=path)

                if obj.path in ("PUBLIC", "SHARED"):
                    raise PathAccessError(
                        f"This field may not reference an invalid path '{path}'."
                    )

            except ChrisLinkFile.DoesNotExist:  # path is not a link file
                raise PathAccessError(
                    f"This field may not reference an invalid path '{path}'."
                )

    if not user_can_access_obj(obj, user):
        raise PathAccessError(f"User does not have permission to access path '{path}'.")
    return path


class AsyncDeletableModel(models.Model):
    class DeletionStatus(models.TextChoices):
        INACTIVE = "inactive"
        PENDING = "pending"
        FAILED = "failed"

    deletion_status = models.CharField(
        max_length=10, choices=DeletionStatus.choices, default=DeletionStatus.INACTIVE
    )
    deletion_requested_at = models.DateTimeField(null=True, blank=True)
    deletion_error = models.TextField(blank=True)

    class Meta:
        abstract = True

    def is_pending_deletion(self) -> bool:
        return self.deletion_status == self.DeletionStatus.PENDING

    def mark_deletion_pending(self) -> bool:
        """Mark the deletion pending, and return whether this call scheduled it.

        It returns False when the deletion was pending already.
        """
        if self.is_pending_deletion():
            return False

        self.deletion_status = self.DeletionStatus.PENDING
        self.deletion_requested_at = timezone.now()
        self.save(update_fields=["deletion_status", "deletion_requested_at"])
        return True

    def mark_deletion_failed(self, error: Exception | str) -> None:
        self.deletion_status = self.DeletionStatus.FAILED
        self.deletion_error = str(error)
        self.save(update_fields=["deletion_status", "deletion_error"])


def stored_name(field_file: FieldFile) -> str:
    """Return the storage name of a file field, which every saved file has."""
    if field_file.name is None:
        raise ValueError("a file without a storage name: it was never saved")
    return field_file.name


class ChrisInstance(models.Model):
    """Model class that defines a singleton representing a ChRIS instance."""

    creation_date = models.DateTimeField(auto_now_add=True)
    name = models.CharField(max_length=100, default="ChRIS instance")
    uuid = models.UUIDField(default=uuid.uuid4)
    job_id_prefix = models.CharField(max_length=100, blank=True, default="chris-jid-")
    description = models.CharField(max_length=600, blank=True)

    class Meta:
        verbose_name = "ChRIS instance"
        verbose_name_plural = "ChRIS instance"

    @override
    def __str__(self):
        return self.name

    @override
    def save(self, *args, **kwargs):
        count = ChrisInstance.objects.all().count()
        if count > 0:
            self.id = 1
        super().save(*args, **kwargs)

    @override
    def delete(self, *args, **kwargs):
        pass

    @classmethod
    def load(cls) -> "ChrisInstance":
        obj: ChrisInstance
        try:
            obj = cls.objects.get(id=1)
        except cls.DoesNotExist:
            obj = cls()
            obj.save()
        return obj


class ChrisFolder(AsyncDeletableModel):
    creation_date = models.DateTimeField(auto_now_add=True)
    path = models.CharField(max_length=1024, unique=True)  # folder's path
    public = models.BooleanField(blank=True, default=False, db_index=True)
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, related_name="children"
    )
    owner = models.ForeignKey("auth.User", on_delete=models.CASCADE)
    shared_groups = models.ManyToManyField(
        Group, related_name="shared_folders", through="FolderGroupPermission"
    )
    shared_users = models.ManyToManyField(
        User, related_name="shared_folders", through="FolderUserPermission"
    )

    class Meta:
        ordering = ("-path",)

    @override
    def __str__(self):
        return self.path

    @override
    def save(self, *args, **kwargs):
        """Save the folder, and create its missing parent folders, recursively.

        Every path but the root's, the empty one, must be plain (``is_plain_path``). The
        superuser chris owns the root, home, PUBLIC and SHARED. He also owns each folder
        whose path starts with PIPELINES or SERVICES.
        """
        if self.path:
            if not is_plain_path(self.path):
                raise ValueError(
                    f"The path '{self.path}' is not plain: it starts or ends "
                    f"with a slash, or a name in it is empty, '.' or '..'."
                )

            parent_path = os.path.dirname(self.path)
            try:
                parent = ChrisFolder.objects.get(path=parent_path)
            except ChrisFolder.DoesNotExist:
                parent = ChrisFolder(path=parent_path, owner=self.owner)
                parent.save()  # recursive call
            self.parent = parent

        if self.path in ("", "home", "PUBLIC", "SHARED") or self.path.startswith(
            ("PIPELINES", "SERVICES")
        ):
            self.owner = User.objects.get(username="chris")
        super(ChrisFolder, self).save(*args, **kwargs)

    def move(self, new_path):
        """Move the folder's tree to ``new_path``.

        The objects move in storage first. Then the rows of the folders, files and link
        files in it move in one transaction. When that fails, the objects move back
        (best effort) and the folder keeps its path. A path in use (``path_in_use``) is
        refused. So is a folder that holds the output of a plugin instance whose job may
        still be running (``holds_running_output``). The running plugin would go on
        writing into the folder where it lands. A move to the same path does nothing.
        """
        new_path = new_path.strip("/")
        path = str(self.path)

        if new_path == path:
            return
        if path_in_use(new_path):
            raise ValueError(f"Path '{new_path}' is in use.")
        if holds_running_output(path):
            raise ValueError(
                f"Folder '{path}' holds the output of a plugin instance whose job may "
                f"still be running."
            )

        storage_manager = connect_storage(settings)
        storage_manager.move_path(path + "/", new_path + "/")  # the folder's tree, only
        try:
            with transaction.atomic(durable=True):
                self._move_rows(path, new_path)
        except Exception:
            self.path = path
            with _storage_errors_logged(f"moving folder {new_path} back to {path}"):
                storage_manager.move_path(new_path + "/", path + "/")
            raise
        _links_follow(path, new_path)

    def _move_rows(self, path, new_path):
        """Move the rows of the folder's tree from ``path`` to ``new_path``.

        This folder and the folders, files and link files in it get their paths under
        ``new_path``. The folder also gets its new parent.
        """
        prefix = path + "/"  # avoid sibling folders with paths that start with path

        folders = [self] + list(ChrisFolder.objects.filter(path__startswith=prefix))
        for folder in folders:
            folder.path = folder.path.replace(path, new_path, 1)
        ChrisFolder.objects.bulk_update(folders, ["path"])

        files = list(ChrisFile.objects.filter(fname__startswith=prefix))
        for f in files:
            f.fname.name = stored_name(f.fname).replace(path, new_path, 1)
        ChrisFile.objects.bulk_update(files, ["fname"])

        link_files = list(ChrisLinkFile.objects.filter(fname__startswith=prefix))
        for lf in link_files:
            lf.fname.name = stored_name(lf.fname).replace(path, new_path, 1)
        ChrisLinkFile.objects.bulk_update(link_files, ["fname"])

        if os.path.dirname(new_path) != os.path.dirname(path):
            self.save(update_fields=["parent"])  # save finds the parent, or creates it

    def delete_contents(self):
        """Delete what is under this folder, but not the folder.

        Its folders, files and link files go, with their rows and their objects. The
        rows skip their own storage calls (``_under_deleted_folder``), since the
        deletion starts at this folder, as when the folder is deleted. Then one call
        deletes the folder's tree from storage.
        """
        collector = Collector(using=router.db_for_write(ChrisFolder), origin=self)
        collector.collect(self.children.all())
        collector.collect(self.chris_files.all())
        collector.collect(self.chris_link_files.all())
        collector.delete()
        connect_storage(settings).delete_path(self.path + "/")  # the folder's, only

    def get_descendants(self):
        """Return this folder and all the folders below it."""
        path = str(self.path)
        return [self] + list(ChrisFolder.objects.filter(path__startswith=path + "/"))

    def has_group_permission(self, group, permission=""):
        """Return whether a group has been granted a permission to the folder."""
        if not permission:
            qs = FolderGroupPermission.objects.filter(group=group, folder=self)
        else:
            p = validate_permission(permission)
            qs = FolderGroupPermission.objects.filter(
                group=group, folder=self, permission=p
            )
        return qs.exists()

    def has_user_permission(self, user, permission=""):
        """Return whether a user has been granted a permission to the folder.

        The permission may come through one of the user's groups.
        """
        grp_qs = user.groups.all()

        if not permission:
            if FolderUserPermission.objects.filter(folder=self, user=user).exists():
                return True
            qs = FolderGroupPermission.objects.filter(folder=self, group__in=grp_qs)
        else:
            p = validate_permission(permission)
            if FolderUserPermission.objects.filter(
                folder=self, user=user, permission=p
            ).exists():
                return True
            qs = FolderGroupPermission.objects.filter(
                folder=self, permission=p, group__in=grp_qs
            )
        return qs.exists()

    def get_groups_permissions_queryset(self):
        """Return the queryset of the permissions granted to groups on the folder."""
        return FolderGroupPermission.objects.filter(folder=self)

    def get_users_permissions_queryset(self):
        """Return the queryset of the permissions granted to users on the folder."""
        return FolderUserPermission.objects.filter(folder=self)

    def grant_group_permission(self, group, permission):
        """Grant a group a permission to the folder and everything under it."""
        FolderGroupPermission.objects.update_or_create(
            folder=self, group=group, defaults={"permission": permission}
        )

    def remove_group_permission(self, group, permission):
        """Remove a group's permission to the folder and everything under it."""
        FolderGroupPermission.objects.get(
            folder=self, group=group, permission=permission
        ).delete()

    def grant_user_permission(self, user, permission):
        """Grant a user a permission to the folder and everything under it."""
        FolderUserPermission.objects.update_or_create(
            folder=self, user=user, defaults={"permission": permission}
        )

    def remove_user_permission(self, user, permission):
        """Remove a user's permission to the folder and everything under it."""
        FolderUserPermission.objects.get(
            folder=self, user=user, permission=permission
        ).delete()

    def revoke_group_access(self, group):
        """Remove a group's permissions to the folder and everything under it."""
        self._revoke_access(
            (FolderGroupPermission, FileGroupPermission, LinkFileGroupPermission),
            group=group,
        )

    def revoke_user_access(self, user):
        """Remove a user's own permissions to the folder and everything under it."""
        self._revoke_access(
            (FolderUserPermission, FileUserPermission, LinkFileUserPermission),
            user=user,
        )

    def _revoke_access(self, models_, **grantee):
        """Delete a grantee's permissions in the folder's tree, read or write."""
        # unlike remove_*_permission, which wants the permission the folder has now
        folder_model, file_model, link_file_model = models_
        prefix = f"{self.path}/"  # avoid sibling folders whose paths start the same
        folder_model.objects.filter(
            models.Q(folder=self) | models.Q(folder__path__startswith=prefix), **grantee
        ).delete()
        file_model.objects.filter(file__fname__startswith=prefix, **grantee).delete()
        link_file_model.objects.filter(
            link_file__fname__startswith=prefix, **grantee
        ).delete()

    def grant_public_access(self):
        """Grant public access to the folder and everything under it."""
        self._update_public_access(True)

    def remove_public_access(self):
        """Remove public access to the folder and everything under it."""
        self._update_public_access(False)

    def get_shared_link(self):
        """Return the SHARED folder's link file pointing to this folder, if any."""
        path = str(self.path)
        str_source_trace_dir = path.replace("/", "_")
        fname = "SHARED/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            return None
        return lf

    def create_shared_link(self):
        """Create a link file in the SHARED folder pointing to this folder."""
        path = str(self.path)
        str_source_trace_dir = path.replace("/", "_")
        fname = "SHARED/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            shared_folder = ChrisFolder.objects.get(path="SHARED")
            lf = ChrisLinkFile(path=path, owner=self.owner, parent_folder=shared_folder)
            lf.save(name=str_source_trace_dir)
        return lf

    def remove_shared_link(self):
        """Remove the SHARED folder's link file pointing to this folder, if any."""
        path = str(self.path)
        fname = "SHARED/" + path.replace("/", "_") + ".chrislink"
        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            pass
        else:
            lf.delete()

    def create_public_link(self):
        """Create a public link file in the PUBLIC folder pointing to this folder."""
        path = str(self.path)
        str_source_trace_dir = path.replace("/", "_")
        fname = "PUBLIC/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            public_folder = ChrisFolder.objects.get(path="PUBLIC")
            lf = ChrisLinkFile(
                path=path, owner=self.owner, public=True, parent_folder=public_folder
            )
            lf.save(name=str_source_trace_dir)

    def remove_public_link(self):
        """Remove the PUBLIC folder's link file pointing to this folder, if any."""
        path = str(self.path)
        fname = "PUBLIC/" + path.replace("/", "_") + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            pass
        else:
            lf.delete()

    def _update_public_access(self, public_tf):
        """Set public access to the folder and everything under it."""
        path = str(self.path)
        prefix = path + "/"  # avoid sibling folders with paths that start with path

        folders = [self] + list(ChrisFolder.objects.filter(path__startswith=prefix))
        for folder in folders:
            folder.public = public_tf
        ChrisFolder.objects.bulk_update(folders, ["public"])

        files = list(ChrisFile.objects.filter(fname__startswith=prefix))
        for f in files:
            f.public = public_tf
        ChrisFile.objects.bulk_update(files, ["public"])

        link_files = list(ChrisLinkFile.objects.filter(fname__startswith=prefix))
        for lf in link_files:
            lf.public = public_tf
        ChrisLinkFile.objects.bulk_update(link_files, ["public"])

    @classmethod
    def get_first_existing_folder_ancestor(cls, path):
        """Return the closest ancestor folder of a path that exists in the DB.

        Ancestors go by path prefix, and the path itself is one of them.
        """
        if not path:
            try:
                return cls.objects.get(path="")
            except cls.DoesNotExist:
                return None

        parts = path.strip().strip("/").split("/")
        ancestor_paths = ["/".join(parts[:i]) for i in range(len(parts), 0, -1)]
        ancestor_paths.append("")

        return (
            cls.objects.filter(path__in=ancestor_paths)
            .annotate(path_length=Length("path"))
            .order_by("-path_length")
            .first()
        )


# A deletion that starts at a folder deletes the folder's tree from storage at once.
# The folder's receiver does it, or ChrisFolder.delete_contents. The rows deleted under
# the folder skip the storage call each one's receiver would make.
def _under_deleted_folder(path, origin):
    """Return whether a path is under the folder where a deletion started."""
    # Django passes origin to a deletion's signals: what delete was called on. A feed
    # of a million files is one delete_path call, not a million. That call makes a
    # request per 1,000 objects on S3, and still one per object on Swift.
    return isinstance(origin, ChrisFolder) and path.startswith(origin.path + "/")


@contextmanager
def _storage_errors_logged(doing):
    """Log a storage error that the block raises, rather than raise it.

    It is for what runs after the rows it is about are gone. ``doing`` says what the
    block does. A soft time limit still ends the task. A receiver of a deletion runs
    inside the deletion's transaction. Other receivers of that deletion may have
    deleted their objects already. Raising would roll back their rows, which would
    then name objects that are gone.
    """
    try:
        yield
    except SoftTimeLimitExceeded:
        raise
    except Exception as e:
        logger.error("Storage error while %s, detail: %s", doing, e)


@receiver(post_delete, sender=ChrisFolder)
def auto_delete_folder_from_storage(sender, instance, origin=None, **kwargs):
    """Delete a folder's tree in storage unless its deletion began at a folder above."""
    if _under_deleted_folder(instance.path, origin):
        return
    with _storage_errors_logged(f"deleting folder {instance.path}"):
        # the folder only: never an object that has the folder's path
        connect_storage(settings).delete_path(instance.path + "/")


def delete_related(instance, *names, origin=None):
    """Delete the object an instance's relations lead to, for its deletion's receiver.

    The relations ``names`` lead from ``instance``: its ``folder``, its
    ``output_folder``'s ``parent``... The deletion of ``instance`` started at
    ``origin``. What is not there is nothing to delete: a relation never set, or an
    object that the same deletion deleted already. Nor does it delete ``origin``, which
    its own deletion deletes. For example, deleting a feed's folder deletes the feed,
    whose receiver would delete the folder again. Any error but ObjectDoesNotExist is
    raised. Within the deletion's transaction, a database error left unraised would only
    fail the next statement, as an aborted transaction.
    """
    related = instance
    for name in names:
        try:
            related = getattr(related, name)
        except ObjectDoesNotExist:
            return
        if related is None:
            return
    if related != origin:
        related.delete()


def path_in_use(path):
    """Return whether a path is in use, so that nothing may be stored there.

    A path is in use when a file, a link file or a folder has it. It is also in use
    when a file or a link file has a path above it, where a folder would have to be. A
    file moved or uploaded there, or a folder made there, would take an object's
    place. Or it would make a folder of a file's path.

    So is a path in the output folder of a plugin instance whose plugin may still write
    it (``in_running_output``). What is stored there could land wherever a symbolic
    link points: the plugin may put one in place of a folder above it.

    Nor may a symbolic link be at the path or above it, on filesystem storage
    (``crosses_link``). What is stored there would land where the link points, such as
    another user's folder.
    """
    paths = _path_and_above(path)

    return (
        ChrisFile.objects.filter(fname__in=paths).exists()
        or ChrisLinkFile.objects.filter(fname__in=paths).exists()
        or ChrisFolder.objects.filter(path=path).exists()
        or in_running_output(path)
        or connect_storage(settings).crosses_link(path)
    )


#: a feed's folder, home/<user>/feeds/feed_<id>, and what is in it
#: (``PluginInstance._save_output_folder``)
FEED_FOLDER = re.compile(r"home/[^/]+/feeds/feed_[0-9]+(/|$)")


def in_feed_folder(path):
    """Return whether a path is a feed's folder or a path in it."""
    # Plugin instances get their output folders only there, the ones created later
    # included (PluginInstance._save_output_folder).
    return FEED_FOLDER.match(path) is not None


def in_output(path):
    """Return whether a path is a plugin instance's output folder or a path in it."""
    return ChrisFolder.objects.filter(
        plugin_inst__isnull=False, path__in=_path_and_above(path)
    ).exists()


def in_running_output(path):
    """Return whether a path is or is in an output folder its plugin may still write."""
    # While it runs, the plugin can put a symbolic link in place of any folder of its
    # output. So nothing may be stored there or read from there.
    return ChrisFolder.objects.filter(
        may_write_output("plugin_inst__"), path__in=_path_and_above(path)
    ).exists()


def holds_running_output(path):
    """Return whether a folder is or holds an output that its plugin may still write."""
    # Moving the folder or reading its tree would take in what the running plugin
    # writes (in_running_output).
    return ChrisFolder.objects.filter(
        models.Q(path=path) | models.Q(path__startswith=path + "/"),
        may_write_output("plugin_inst__"),
    ).exists()


def _path_and_above(path):
    """Return a path and the path of every folder above it."""
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]


def _stored(field_file):
    """Return whether the contents of a file field are in storage."""
    # A FieldFile given new contents is not committed until the model's save uploads
    # them. getattr reads _committed, which django-stubs does not declare.
    return getattr(field_file, "_committed", True)


def _folder_for(path, owner, folder):
    """Return the folder of a path, and create it for ``owner`` when there is none.

    It is ``folder`` when that is the path's folder. Else it is the folder at the
    path's parent, created with its missing ancestors.
    """
    folder_path = os.path.dirname(path)
    if folder.path == folder_path:
        return folder
    return ChrisFolder.objects.get_or_create(
        path=folder_path, defaults={"owner": owner}
    )[0]


def _name_taken(error):
    """Return whether the database refused a row for a unique value another row has."""
    # For a file, that value is its name: what is stored under it is the other row's.
    return isinstance(error, IntegrityError) and isinstance(
        error.__cause__, UniqueViolation
    )


def _discard(path, after):
    """Delete an object that no row names after a failed save or a move."""
    # A storage error is only logged: what ran before is done, or its own error is the
    # one to raise.
    with _storage_errors_logged(f"deleting {path} after {after}"):
        connect_storage(settings).delete_obj(path)


def _links_follow(path, new_path):
    """Make the links in PUBLIC and SHARED follow what moved from ``path``.

    They are the links to it and to anything that was under it. A failure is logged:
    the move is done.
    """
    links = ChrisLinkFile.objects.filter(
        models.Q(path=path) | models.Q(path__startswith=path + "/"),
        parent_folder__path__in=("PUBLIC", "SHARED"),
    )
    for link in links:
        with _storage_errors_logged(f"making link {link.fname.name} follow a move"):
            link.point_at(new_path + link.path[len(path) :])


class ChrisFolderFilter(FilterSet):
    path = django_filters.CharFilter(field_name="path")

    class Meta:
        model = ChrisFolder
        fields = ["id", "path"]


class FolderGroupPermission(models.Model):
    permission = models.CharField(choices=PERMISSION_CHOICES, default="r", max_length=1)
    folder = models.ForeignKey(ChrisFolder, on_delete=models.CASCADE)
    group = models.ForeignKey(Group, on_delete=models.CASCADE)

    class Meta:
        unique_together = (
            "folder",
            "group",
        )

    @override
    def __str__(self):
        return self.permission

    @override
    def save(self, *args, **kwargs):
        """Save the permission, and grant it to the group on everything in the folder.

        The grant covers the folders, files and link files at any depth. It replaces the
        permission the group had on any of them.
        """
        super(FolderGroupPermission, self).save(*args, **kwargs)

        group = self.group
        permission = self.permission
        path = str(self.folder.path)
        prefix = path + "/"  # avoid sibling folders with paths that start with path

        folders = ChrisFolder.objects.filter(path__startswith=prefix)
        FolderGroupPermission.objects.bulk_create(
            [
                FolderGroupPermission(folder=folder, group=group, permission=permission)
                for folder in folders
            ],
            update_conflicts=True,
            update_fields=["permission"],
            unique_fields=["folder_id", "group_id"],
        )

        files = ChrisFile.objects.filter(fname__startswith=prefix)
        FileGroupPermission.objects.bulk_create(
            [
                FileGroupPermission(file=f, group=group, permission=permission)
                for f in files
            ],
            update_conflicts=True,
            update_fields=["permission"],
            unique_fields=["file_id", "group_id"],
        )

        link_files = ChrisLinkFile.objects.filter(fname__startswith=prefix)
        LinkFileGroupPermission.objects.bulk_create(
            [
                LinkFileGroupPermission(
                    link_file=lf, group=group, permission=permission
                )
                for lf in link_files
            ],
            update_conflicts=True,
            update_fields=["permission"],
            unique_fields=["link_file_id", "group_id"],
        )

    @override
    def delete(self, *args, **kwargs):
        """Delete the permission, and the group's on everything in the folder.

        Under the folder, only the group's permissions equal to this one are deleted.
        """
        super(FolderGroupPermission, self).delete(*args, **kwargs)

        group = self.group
        permission = self.permission
        path = str(self.folder.path)
        prefix = path + "/"  # avoid sibling folders with paths that start with path

        FolderGroupPermission.objects.filter(
            folder__path__startswith=prefix, group=group, permission=permission
        ).delete()

        FileGroupPermission.objects.filter(
            file__fname__startswith=prefix, group=group, permission=permission
        ).delete()

        LinkFileGroupPermission.objects.filter(
            link_file__fname__startswith=prefix, group=group, permission=permission
        ).delete()


class FolderGroupPermissionFilter(FilterSet):
    group_name = django_filters.CharFilter(
        field_name="group__name", lookup_expr="exact"
    )

    class Meta:
        model = FolderGroupPermission
        fields = ["id", "group_name"]


class FolderUserPermission(models.Model):
    permission = models.CharField(choices=PERMISSION_CHOICES, default="r", max_length=1)
    folder = models.ForeignKey(ChrisFolder, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)

    class Meta:
        unique_together = (
            "folder",
            "user",
        )

    @override
    def __str__(self):
        return self.permission

    @override
    def save(self, *args, **kwargs):
        """Save the permission, and grant it to the user on everything in the folder.

        The grant covers the folders, files and link files at any depth. It replaces the
        permission the user had on any of them.
        """
        super(FolderUserPermission, self).save(*args, **kwargs)

        user = self.user
        permission = self.permission
        path = str(self.folder.path)
        prefix = path + "/"  # avoid sibling folders with paths that start with path

        folders = ChrisFolder.objects.filter(path__startswith=prefix)
        FolderUserPermission.objects.bulk_create(
            [
                FolderUserPermission(folder=folder, user=user, permission=permission)
                for folder in folders
            ],
            update_conflicts=True,
            update_fields=["permission"],
            unique_fields=["folder_id", "user_id"],
        )

        files = ChrisFile.objects.filter(fname__startswith=prefix)
        FileUserPermission.objects.bulk_create(
            [
                FileUserPermission(file=f, user=user, permission=permission)
                for f in files
            ],
            update_conflicts=True,
            update_fields=["permission"],
            unique_fields=["file_id", "user_id"],
        )

        link_files = ChrisLinkFile.objects.filter(fname__startswith=prefix)
        LinkFileUserPermission.objects.bulk_create(
            [
                LinkFileUserPermission(link_file=lf, user=user, permission=permission)
                for lf in link_files
            ],
            update_conflicts=True,
            update_fields=["permission"],
            unique_fields=["link_file_id", "user_id"],
        )

    @override
    def delete(self, *args, **kwargs):
        """Delete the permission, and the user's on everything in the folder.

        Under the folder, only the user's permissions equal to this one are deleted.
        """
        super(FolderUserPermission, self).delete(*args, **kwargs)

        user = self.user
        permission = self.permission
        path = str(self.folder.path)
        prefix = path + "/"  # avoid sibling folders with paths that start with path

        FolderUserPermission.objects.filter(
            folder__path__startswith=prefix, user=user, permission=permission
        ).delete()

        FileUserPermission.objects.filter(
            file__fname__startswith=prefix, user=user, permission=permission
        ).delete()

        LinkFileUserPermission.objects.filter(
            link_file__fname__startswith=prefix, user=user, permission=permission
        ).delete()


class FolderUserPermissionFilter(FilterSet):
    username = django_filters.CharFilter(
        field_name="user__username", lookup_expr="exact"
    )

    class Meta:
        model = FolderUserPermission
        fields = ["id", "username"]


class ChrisFile(models.Model):
    creation_date = models.DateTimeField(auto_now_add=True)
    fname = models.FileField(max_length=1024, unique=True)
    public = models.BooleanField(blank=True, default=False, db_index=True)
    parent_folder = models.ForeignKey(
        ChrisFolder, on_delete=models.CASCADE, related_name="chris_files"
    )
    owner = models.ForeignKey("auth.User", on_delete=models.CASCADE)
    shared_groups = models.ManyToManyField(
        Group, related_name="shared_files", through="FileGroupPermission"
    )
    shared_users = models.ManyToManyField(
        User, related_name="shared_files", through="FileUserPermission"
    )

    class Meta:
        ordering = ("-fname",)

    @override
    def __str__(self):
        return self.fname.name

    @override
    def save(self, *args, **kwargs):
        """Save the file, whose path must be plain (``is_plain_path``).

        When the save stores the file's contents (an upload) and then its row fails, it
        deletes them. The storage gave them a name no object had. No storage of CUBE's
        lets an upload replace an object it finds.

        It deletes nothing else. A row saved again, or one for an object already in
        storage, leaves storage alone. So does a row refused because another row took
        its name meanwhile (a unique violation, ``_name_taken``). What is under that
        name is the other row's.
        """
        path = str(self.fname)
        if not is_plain_path(path):
            raise ValueError(
                f"The path '{path}' is not plain: it starts or ends with a "
                f"slash, or a name in it is empty, '.' or '..'."
            )

        uploads = not _stored(self.fname)
        try:
            super(ChrisFile, self).save(*args, **kwargs)
        except Exception as e:
            if uploads and _stored(self.fname) and not _name_taken(e):
                # stored, then the row failed
                _discard(self.fname.name, "a failed save")
            raise

    def move(self, new_path):
        """Move the file to ``new_path``.

        One transaction moves its row, then copies its object there. It must be the
        outermost one (``durable``). The row takes the path first: the unique index
        settles a race with another file for it before storage is touched. Then the old
        object is deleted, best effort. A failure leaves the file whole at one path or
        the other. A path in use (``path_in_use``) is refused. A move to the file's own
        path does nothing.
        """
        new_path = new_path.strip("/")
        old_path, old_folder = str(self.fname), self.parent_folder

        if new_path == old_path:
            return
        if path_in_use(new_path):
            raise ValueError(f"Path '{new_path}' is in use.")

        storage_manager = connect_storage(settings)
        copied = False
        try:
            with transaction.atomic(durable=True):
                self.parent_folder = _folder_for(new_path, self.owner, old_folder)
                self.fname.name = new_path
                self.save(update_fields=["fname", "parent_folder"])
                # no row's object: one a failed upload or a deletion left
                storage_manager.delete_obj(new_path)
                storage_manager.copy_obj(old_path, new_path)
                copied = True
        except Exception:
            self.fname.name, self.parent_folder = old_path, old_folder
            if copied:  # the commit failed
                _discard(new_path, "a failed move")
            raise
        _discard(old_path, "a move")
        _links_follow(old_path, new_path)

    def has_group_permission(self, group, permission=""):
        """Return whether a group has been granted a permission to the file."""
        if not permission:
            qs = FileGroupPermission.objects.filter(group=group, file=self)
        else:
            p = validate_permission(permission)
            qs = FileGroupPermission.objects.filter(
                group=group, file=self, permission=p
            )
        return qs.exists()

    def has_user_permission(self, user, permission=""):
        """Return whether a user has been granted a permission to the file.

        The permission may come through one of the user's groups.
        """
        grp_qs = user.groups.all()

        if not permission:
            if FileUserPermission.objects.filter(file=self, user=user).exists():
                return True
            qs = FileGroupPermission.objects.filter(file=self, group__in=grp_qs)
        else:
            p = validate_permission(permission)
            if FileUserPermission.objects.filter(
                file=self, user=user, permission=p
            ).exists():
                return True
            qs = FileGroupPermission.objects.filter(
                file=self, permission=p, group__in=grp_qs
            )
        return qs.exists()

    def get_groups_permissions_queryset(self):
        """Return the queryset of the permissions granted to groups on the file."""
        return FileGroupPermission.objects.filter(file=self)

    def get_users_permissions_queryset(self):
        """Return the queryset of the permissions granted to users on the file."""
        return FileUserPermission.objects.filter(file=self)

    def grant_group_permission(self, group, permission):
        """Grant a group a permission to the file."""
        FileGroupPermission.objects.update_or_create(
            file=self, group=group, defaults={"permission": permission}
        )

    def remove_group_permission(self, group, permission):
        """Remove a group's permission to the file."""
        try:
            perm = FileGroupPermission.objects.get(
                file=self, group=group, permission=permission
            )
        except FileGroupPermission.DoesNotExist:
            pass
        else:
            perm.delete()

    def grant_user_permission(self, user, permission):
        """Grant a user a permission to the file."""
        FileUserPermission.objects.update_or_create(
            file=self, user=user, defaults={"permission": permission}
        )

    def remove_user_permission(self, user, permission):
        """Remove a user's permission to the file."""
        try:
            perm = FileUserPermission.objects.get(
                file=self, user=user, permission=permission
            )
        except FileUserPermission.DoesNotExist:
            pass
        else:
            perm.delete()

    def grant_public_access(self):
        """Grant public access to the file."""
        self.public = True
        self.save()

    def remove_public_access(self):
        """Remove public access to the file."""
        self.public = False
        self.save()

    def get_shared_link(self):
        """Return the SHARED folder's link file pointing to this file, if any."""
        str_source_trace_dir = stored_name(self.fname).replace("/", "_")
        fname = "SHARED/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            return None
        return lf

    def create_shared_link(self):
        """Create a link file in the SHARED folder pointing to this file."""
        path = stored_name(self.fname)
        str_source_trace_dir = path.replace("/", "_")
        fname = "SHARED/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            shared_folder = ChrisFolder.objects.get(path="SHARED")
            lf = ChrisLinkFile(path=path, owner=self.owner, parent_folder=shared_folder)
            lf.save(name=str_source_trace_dir)
        return lf

    def remove_shared_link(self):
        """Remove the SHARED folder's link file pointing to this file, if any."""
        fname = "SHARED/" + stored_name(self.fname).replace("/", "_") + ".chrislink"
        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            pass
        else:
            lf.delete()

    def create_public_link(self):
        """Create a public link file in the PUBLIC folder pointing to this file."""
        path = stored_name(self.fname)
        str_source_trace_dir = path.replace("/", "_")
        fname = "PUBLIC/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            public_folder = ChrisFolder.objects.get(path="PUBLIC")
            lf = ChrisLinkFile(
                path=path, owner=self.owner, public=True, parent_folder=public_folder
            )
            lf.save(name=str_source_trace_dir)

    def remove_public_link(self):
        """Remove the PUBLIC folder's link file pointing to this file, if any."""
        fname = "PUBLIC/" + stored_name(self.fname).replace("/", "_") + ".chrislink"
        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            pass
        else:
            lf.delete()

    @classmethod
    def get_base_queryset(cls):
        """Return a queryset of all the files registered in storage."""
        return cls.objects.all()


class FileGroupPermission(models.Model):
    permission = models.CharField(choices=PERMISSION_CHOICES, default="r", max_length=1)
    file = models.ForeignKey(ChrisFile, on_delete=models.CASCADE)
    group = models.ForeignKey(Group, on_delete=models.CASCADE)

    class Meta:
        unique_together = (
            "file",
            "group",
        )

    @override
    def __str__(self):
        return self.permission


class FileGroupPermissionFilter(FilterSet):
    group_name = django_filters.CharFilter(
        field_name="group__name", lookup_expr="exact"
    )

    class Meta:
        model = FileGroupPermission
        fields = ["id", "group_name"]


class FileUserPermission(models.Model):
    permission = models.CharField(choices=PERMISSION_CHOICES, default="r", max_length=1)
    file = models.ForeignKey(ChrisFile, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)

    class Meta:
        unique_together = (
            "file",
            "user",
        )

    @override
    def __str__(self):
        return self.permission


class FileUserPermissionFilter(FilterSet):
    username = django_filters.CharFilter(
        field_name="user__username", lookup_expr="exact"
    )

    class Meta:
        model = FileUserPermission
        fields = ["id", "username"]


class ChrisLinkFile(models.Model):
    creation_date = models.DateTimeField(auto_now_add=True)
    path = models.CharField(max_length=1024, db_index=True)  # pointed path
    fname = models.FileField(max_length=1024, unique=True)
    public = models.BooleanField(blank=True, default=False, db_index=True)
    parent_folder = models.ForeignKey(
        ChrisFolder, on_delete=models.CASCADE, related_name="chris_link_files"
    )
    owner = models.ForeignKey("auth.User", on_delete=models.CASCADE)
    shared_groups = models.ManyToManyField(
        Group, related_name="shared_link_files", through="LinkFileGroupPermission"
    )
    shared_users = models.ManyToManyField(
        User, related_name="shared_link_files", through="LinkFileUserPermission"
    )

    @override
    def __str__(self):
        return self.fname.name

    @override
    def save(self, *args, **kwargs):
        """Save the link file, after writing its object at ``<name>.chrislink``."""
        name = kwargs.pop("name")  # must provide a name for the link
        link_file_path = os.path.join(self.parent_folder.path, f"{name}.chrislink")
        if not is_plain_path(link_file_path):
            raise ValueError(f"The path '{link_file_path}' is not plain.")
        self._write_object(link_file_path)
        self.fname.name = link_file_path
        super(ChrisLinkFile, self).save(*args, **kwargs)

    def _write_object(self, link_file_path):
        """Write this link file's object at a path, in CUBE's storage."""
        self.write_object(connect_storage(settings), link_file_path, f"{self.path}")

    @staticmethod
    def write_object(storage_manager, link_file_path, path):
        """Write the object of a link file, which holds the path it links."""
        # A new object, not one written over: on a filesystem the object there may be
        # a hard link (a copy) that another path shares.
        storage_manager.delete_obj(link_file_path)
        storage_manager.upload_obj(link_file_path, path, content_type="text/plain")

    def move(self, new_path):
        """Move the link file to ``new_path``, as ``ChrisFile.move`` moves a file.

        One transaction moves its row, then writes its object there. The unique index
        settles a race with another link file. Then the old object is deleted.
        """
        new_path = new_path.strip("/")
        if not new_path.endswith(".chrislink"):
            raise ValueError("The new path must end with '.chrislink' sufix.")
        old_path, old_folder = str(self.fname), self.parent_folder

        if new_path == old_path:
            return
        if path_in_use(new_path):
            raise ValueError(f"Path '{new_path}' is in use.")

        written = False
        try:
            with transaction.atomic(durable=True):
                self.parent_folder = _folder_for(new_path, self.owner, old_folder)
                self.fname.name = new_path
                super(ChrisLinkFile, self).save(
                    update_fields=["fname", "parent_folder"]
                )
                self._write_object(new_path)
                written = True
        except Exception:
            self.fname.name, self.parent_folder = old_path, old_folder
            if written:  # the commit failed
                _discard(new_path, "a failed move")
            raise
        _discard(old_path, "a move")
        _links_follow(old_path, new_path)

    def point_at(self, path):
        """Point this link of PUBLIC or SHARED at a path, which also names the link.

        Its permissions stay. When another link has the name already, this one goes.
        """
        old_name = str(self.fname)
        name = f"{self.parent_folder.path}/{path.replace('/', '_')}.chrislink"
        if ChrisLinkFile.objects.filter(fname=name).exclude(pk=self.pk).exists():
            self.delete()
            return

        with transaction.atomic():
            self.path, self.fname.name = path, name
            super(ChrisLinkFile, self).save(update_fields=["path", "fname"])
            self._write_object(name)
        if name != old_name:
            _discard(old_name, "a move")

    def has_group_permission(self, group, permission=""):
        """Return whether a group has been granted a permission to the link file."""
        if not permission:
            qs = LinkFileGroupPermission.objects.filter(group=group, link_file=self)
        else:
            p = validate_permission(permission)
            qs = LinkFileGroupPermission.objects.filter(
                group=group, link_file=self, permission=p
            )
        return qs.exists()

    def has_user_permission(self, user, permission=""):
        """Return whether a user has been granted a permission to the link file.

        The permission may come through one of the user's groups.
        """
        grp_qs = user.groups.all()

        if not permission:
            if LinkFileUserPermission.objects.filter(
                link_file=self, user=user
            ).exists():
                return True
            qs = LinkFileGroupPermission.objects.filter(
                link_file=self, group__in=grp_qs
            )
        else:
            p = validate_permission(permission)
            if LinkFileUserPermission.objects.filter(
                link_file=self, user=user, permission=p
            ).exists():
                return True
            qs = LinkFileGroupPermission.objects.filter(
                link_file=self, permission=p, group__in=grp_qs
            )
        return qs.exists()

    def get_groups_permissions_queryset(self):
        """Return the queryset of the permissions granted to groups on the link file."""
        return LinkFileGroupPermission.objects.filter(link_file=self)

    def get_users_permissions_queryset(self):
        """Return the queryset of the permissions granted to users on the link file."""
        return LinkFileUserPermission.objects.filter(link_file=self)

    def grant_group_permission(self, group, permission):
        """Grant a group a permission to the link file."""
        LinkFileGroupPermission.objects.update_or_create(
            link_file=self, group=group, defaults={"permission": permission}
        )

    def remove_group_permission(self, group, permission):
        """Remove a group's permission to the link file."""
        try:
            perm = LinkFileGroupPermission.objects.get(
                link_file=self, group=group, permission=permission
            )
        except LinkFileGroupPermission.DoesNotExist:
            pass
        else:
            perm.delete()

    def grant_user_permission(self, user, permission):
        """Grant a user a permission to the link file."""
        LinkFileUserPermission.objects.update_or_create(
            link_file=self, user=user, defaults={"permission": permission}
        )

    def remove_user_permission(self, user, permission):
        """Remove a user's permission to the link file."""
        try:
            perm = LinkFileUserPermission.objects.get(
                link_file=self, user=user, permission=permission
            )
        except LinkFileUserPermission.DoesNotExist:
            pass
        else:
            perm.delete()

    def grant_public_access(self):
        """Grant public access to the link file."""
        self.public = True
        path = stored_name(self.fname)
        link_name = os.path.basename(path).rsplit(".chrislink", 1)[0]
        self.save(name=link_name)

    def remove_public_access(self):
        """Remove public access to the link file."""
        self.public = False
        path = stored_name(self.fname)
        link_name = os.path.basename(path).rsplit(".chrislink", 1)[0]
        self.save(name=link_name)

    def get_shared_link(self):
        """Return the SHARED folder's link file pointing to this link file, if any."""
        str_source_trace_dir = stored_name(self.fname).replace("/", "_")
        fname = "SHARED/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            return None
        return lf

    def create_shared_link(self):
        """Create a link file in the SHARED folder pointing to this link file."""
        path = stored_name(self.fname)
        str_source_trace_dir = path.replace("/", "_")
        fname = "SHARED/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            shared_folder = ChrisFolder.objects.get(path="SHARED")
            lf = ChrisLinkFile(path=path, owner=self.owner, parent_folder=shared_folder)
            lf.save(name=str_source_trace_dir)
        return lf

    def remove_shared_link(self):
        """Remove the SHARED folder's link file pointing to this link file, if any."""
        fname = "SHARED/" + stored_name(self.fname).replace("/", "_") + ".chrislink"
        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            pass
        else:
            lf.delete()

    def create_public_link(self):
        """Create a public link file in the PUBLIC folder pointing to this link file."""
        path = stored_name(self.fname)
        str_source_trace_dir = path.replace("/", "_")
        fname = "PUBLIC/" + str_source_trace_dir + ".chrislink"

        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            public_folder = ChrisFolder.objects.get(path="PUBLIC")
            lf = ChrisLinkFile(
                path=path, owner=self.owner, public=True, parent_folder=public_folder
            )
            lf.save(name=str_source_trace_dir)

    def remove_public_link(self):
        """Remove the PUBLIC folder's link file pointing to this link file, if any."""
        fname = "PUBLIC/" + stored_name(self.fname).replace("/", "_") + ".chrislink"
        try:
            lf = ChrisLinkFile.objects.get(fname=fname)
        except ChrisLinkFile.DoesNotExist:
            pass
        else:
            lf.delete()


def auto_delete_file_from_storage(sender, instance, origin=None, **kwargs):
    """Delete a deleted file's object, unless its deletion began at a folder above."""
    # Core.ready connects it to ChrisFile, ChrisLinkFile and each proxy of theirs: a
    # signal reaches only the receivers of its exact sender. ChrisFolder has no proxy,
    # so its receiver is connected where it is defined.
    path = instance.fname.name
    if _under_deleted_folder(path, origin):
        return
    with _storage_errors_logged(f"deleting {path}"):
        connect_storage(settings).delete_obj(path)


class LinkFileGroupPermission(models.Model):
    permission = models.CharField(choices=PERMISSION_CHOICES, default="r", max_length=1)
    link_file = models.ForeignKey(ChrisLinkFile, on_delete=models.CASCADE)
    group = models.ForeignKey(Group, on_delete=models.CASCADE)

    class Meta:
        unique_together = (
            "link_file",
            "group",
        )

    @override
    def __str__(self):
        return self.permission


class LinkFileGroupPermissionFilter(FilterSet):
    group_name = django_filters.CharFilter(
        field_name="group__name", lookup_expr="exact"
    )

    class Meta:
        model = LinkFileGroupPermission
        fields = ["id", "group_name"]


class LinkFileUserPermission(models.Model):
    permission = models.CharField(choices=PERMISSION_CHOICES, default="r", max_length=1)
    link_file = models.ForeignKey(ChrisLinkFile, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)

    class Meta:
        unique_together = (
            "link_file",
            "user",
        )

    @override
    def __str__(self):
        return self.permission


class LinkFileUserPermissionFilter(FilterSet):
    username = django_filters.CharFilter(
        field_name="user__username", lookup_expr="exact"
    )

    class Meta:
        model = LinkFileUserPermission
        fields = ["id", "username"]


class FileDownloadToken(models.Model):
    creation_date = models.DateTimeField(auto_now_add=True)
    owner = models.ForeignKey("auth.User", on_delete=models.CASCADE)
    token = models.CharField(max_length=300, db_index=True)

    class Meta:
        ordering = ("owner", "creation_date")

    @override
    def __str__(self):
        return str(self.token)


class FileDownloadTokenFilter(FilterSet):
    class Meta:
        model = FileDownloadToken
        fields = ["id"]
