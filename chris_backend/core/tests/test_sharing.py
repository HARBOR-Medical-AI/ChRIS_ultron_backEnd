"""Tests of what sharing, unsharing, publishing and moving give other users."""

import json
import logging

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.files.base import ContentFile
from django.test import TestCase
from django.urls import reverse

from core.models import (
    ChrisFile,
    ChrisFolder,
    ChrisLinkFile,
    FolderUserPermission,
)
from core.storage import connect_storage
from feeds.models import Comment, FeedGroupPermission, FeedUserPermission
from plugininstances.models import PluginInstance
from plugins.models import ComputeResource, Plugin, PluginMeta
from userfiles.models import UserFile
from users.models import UserProxy

CONTENT_TYPE = "application/vnd.collection+json"


class SharingTests(TestCase):
    """The users: an owner, a guest things are shared with and a stranger."""

    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.chris = User.objects.get(username="chris")
        self.owner = UserProxy.objects.create_user("owner")
        self.guest = UserProxy.objects.create_user("guest")
        self.stranger = UserProxy.objects.create_user("other")
        self.addCleanup(self.delete_objects, "owner", "guest", "other", "chris")
        self.group = Group.objects.create(name="lab")
        self.group.user_set.add(self.guest)

    def delete_objects(self, *usernames):
        storage = connect_storage(settings)
        for username in usernames:
            storage.delete_path(f"home/{username}/")
        for root in ("SHARED", "PUBLIC"):
            for name in storage.ls(f"{root}/home_owner"):
                storage.delete_obj(name)

    def folder(self, path, owner=None):
        return ChrisFolder.objects.create(
            path=f"home/owner/uploads/{path}", owner=owner or self.owner
        )

    def file(self, folder, name="a.txt", owner=None):
        path = f"{folder.path}/{name}"
        connect_storage(settings).upload_obj(path, b"data")
        f = UserFile(owner=owner or folder.owner, parent_folder=folder)
        f.fname.name = path
        f.save()
        return f

    def link_file(self, folder, target, name="link"):
        lf = ChrisLinkFile(path=target, owner=folder.owner, parent_folder=folder)
        lf.save(name=name)
        return lf

    def feed(self):
        compute, _ = ComputeResource.objects.get_or_create(
            name="host", defaults={"compute_url": settings.COMPUTE_RESOURCE_URL}
        )
        meta, _ = PluginMeta.objects.get_or_create(name="source", type="fs")
        plugin, _ = Plugin.objects.get_or_create(meta=meta, version="0.1")
        plugin.compute_resources.set([compute])
        instance = PluginInstance.objects.create(
            plugin=plugin,
            owner=self.owner,
            compute_resource=compute,
            status="finishedSuccessfully",
        )
        return instance.feed

    def send(self, method, user, view, pk=None, **data):
        """Send a request as a user, or as nobody, and return the response."""
        self.client.logout()
        if user is not None:
            self.client.force_login(user)
        url = reverse(view, kwargs={"pk": pk} if pk else None)
        if not data:
            return getattr(self.client, method)(url, headers={"accept": CONTENT_TYPE})
        fields = [{"name": name, "value": value} for name, value in data.items()]
        return getattr(self.client, method)(
            url,
            data=json.dumps({"template": {"data": fields}}),
            content_type=CONTENT_TYPE,
        )


class SearchAccessTests(SharingTests):
    """The searches of an object's permissions or comments ask for access to it."""

    def setUp(self):
        super().setUp()
        feed = self.feed()
        folder = self.folder("shared")
        file = self.file(folder)
        link_file = self.link_file(folder, file.fname.name)
        Comment.objects.create(title="private", feed=feed, owner=self.owner)
        feed.grant_user_permission(self.guest)
        feed.grant_group_permission(self.group)
        folder.grant_user_permission(self.guest, "r")
        folder.grant_group_permission(self.group, "r")
        self.feed_obj, self.folder_obj = feed, folder
        self.permissions = [
            (f"{kind}{who}permission", obj)
            for kind, obj in (
                ("feed", feed),
                ("folder", folder),
                ("file", file),
                ("linkfile", link_file),
            )
            for who in ("user", "group")
        ]

    def test_a_user_without_access_is_refused_as_in_the_plain_list(self):
        for name, obj in [*self.permissions, ("comment", self.feed_obj)]:
            for view in (f"{name}-list", f"{name}-list-query-search"):
                with self.subTest(view=view):
                    response = self.send("get", self.stranger, view, obj.pk)
                    self.assertEqual(response.status_code, 403)
                    response = self.send("get", None, view, obj.pk)
                    self.assertEqual(response.status_code, 401)

    def test_the_owner_chris_and_a_user_it_is_shared_with_may_search(self):
        for name, obj in [*self.permissions, ("comment", self.feed_obj)]:
            for user in (self.owner, self.chris, self.guest):
                with self.subTest(view=name, user=user.username):
                    response = self.send(
                        "get", user, f"{name}-list-query-search", obj.pk
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(len(response.data["results"]), 1)

    def test_anyone_may_search_the_comments_of_a_public_feed(self):
        self.feed_obj.grant_public_access()
        for user in (self.stranger, None):
            response = self.send(
                "get", user, "comment-list-query-search", self.feed_obj.pk
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.data["results"]), 1)

    def test_a_public_object_keeps_its_permissions_private(self):
        self.feed_obj.grant_public_access()
        self.folder_obj.grant_public_access()
        for name, obj in self.permissions:
            with self.subTest(view=name):
                response = self.send(
                    "get", self.stranger, f"{name}-list-query-search", obj.pk
                )
                self.assertEqual(response.status_code, 403)


class WriteAccessTests(SharingTests):
    """Only write permission lets a user add to a folder: public access does not."""

    def setUp(self):
        super().setUp()
        self.target = self.folder("target")

    def add_to_target(self, user):
        """Try each way to add to the target folder, and return the status codes."""
        home, _ = ChrisFolder.objects.get_or_create(
            path=f"home/{user.username}/uploads", defaults={"owner": user}
        )
        source = ChrisFolder.objects.create(path=f"{home.path}/source", owner=user)
        file = self.file(home, "b.txt", owner=user)
        link_file = self.link_file(home, file.fname.name)
        target = self.target.path
        codes = {
            "create folder": self.send(
                "post", user, "chrisfolder-list", path=f"{target}/new/deep"
            ),
            "move folder": self.send(
                "put", user, "chrisfolder-detail", source.pk, path=f"{target}/moved"
            ),
            "move file": self.send(
                "put", user, "chrisfile-detail", file.pk, new_file_path=f"{target}/b"
            ),
            "move link file": self.send(
                "put",
                user,
                "chrislinkfile-detail",
                link_file.pk,
                new_link_file_path=f"{target}/c.chrislink",
            ),
        }
        self.client.force_login(user)
        codes["upload"] = self.client.post(
            reverse("userfile-list"),
            data={
                "upload_path": f"{target}/up.txt",
                "fname": ContentFile(b"data", name="up.txt"),
            },
        )
        return {what: response.status_code for what, response in codes.items()}

    def test_a_public_folder_is_read_only_to_others(self):
        self.target.grant_public_access()
        self.assertEqual(set(self.add_to_target(self.stranger).values()), {400})
        self.assertFalse(
            ChrisFolder.objects.filter(path__startswith=self.target.path + "/").exists()
        )
        self.assertFalse(
            ChrisFile.objects.filter(fname__startswith=self.target.path + "/").exists()
        )

    def test_a_public_feed_is_read_only_to_others(self):
        feed = self.feed()
        feed.grant_public_access()
        self.target = feed.folder
        self.assertEqual(set(self.add_to_target(self.stranger).values()), {400})

    def test_read_permission_is_not_enough(self):
        self.target.grant_user_permission(self.guest, "r")
        self.assertEqual(set(self.add_to_target(self.guest).values()), {400})

    def test_write_permission_is_enough(self):
        self.target.grant_user_permission(self.guest, "w")
        codes = self.add_to_target(self.guest)
        self.assertEqual(codes.pop("create folder"), 201)
        self.assertEqual(codes.pop("upload"), 201)
        self.assertEqual(set(codes.values()), {200})

    def test_the_owner_may_add_to_their_public_folder(self):
        self.target.grant_public_access()
        codes = self.add_to_target(self.owner)
        self.assertEqual(codes.pop("create folder"), 201)
        self.assertEqual(codes.pop("upload"), 201)
        self.assertEqual(set(codes.values()), {200})

    def test_chris_may_add_to_any_folder(self):
        codes = self.add_to_target(self.chris)
        self.assertEqual(codes.pop("create folder"), 201)
        self.assertEqual(codes.pop("upload"), 201)
        self.assertEqual(set(codes.values()), {200})


class UnshareFeedTests(SharingTests):
    """Unsharing a feed ends the access to its folder, whatever became of the grant."""

    def setUp(self):
        super().setUp()
        self.shared = self.feed()
        self.linked = self.folder("linked")
        self.output = ChrisFolder.objects.get(
            plugin_inst__feed=self.shared, parent__isnull=False
        )
        self.link_file(self.output, self.linked.path)
        self.file(self.output)

    def unshare(self, model, view, **who):
        grant = model.objects.get(feed=self.shared, **who)
        return self.send("delete", self.owner, view, grant.pk).status_code

    def assert_no_access(self):
        tree = [self.shared.folder, self.output, self.linked]
        tree += ChrisFile.objects.filter(parent_folder=self.output)
        tree += ChrisLinkFile.objects.filter(parent_folder=self.output)
        self.assertEqual(len(tree), 5)
        for obj in tree:
            self.assertFalse(obj.has_user_permission(self.guest), obj)
        self.assertFalse(self.shared.has_user_permission(self.guest))
        self.assertIsNone(self.shared.folder.get_shared_link())

    def test_after_the_folder_grant_was_lowered(self):
        for who, name in (
            ({"user": self.guest}, "user"),
            ({"group": self.group}, "group"),
        ):
            with self.subTest(who=name):
                label = "username" if name == "user" else "grp_name"
                value = "guest" if name == "user" else "lab"
                response = self.send(
                    "post",
                    self.owner,
                    f"feed{name}permission-list",
                    self.shared.pk,
                    **{label: value},
                )
                self.assertEqual(response.status_code, 201)
                grant = getattr(self.shared.folder, f"grant_{name}_permission")
                grant(who[name], "r")
                model = FeedUserPermission if name == "user" else FeedGroupPermission
                view = f"feed{name}permission-detail"
                self.assertEqual(self.unshare(model, view, **who), 204)
                self.assert_no_access()

    def test_after_the_folder_grant_was_removed(self):
        self.shared.grant_user_permission(self.guest)
        self.shared.folder.remove_user_permission(self.guest, "w")
        code = self.unshare(
            FeedUserPermission, "feeduserpermission-detail", user=self.guest
        )
        self.assertEqual(code, 204)
        self.assert_no_access()

    def test_others_keep_their_access(self):
        self.shared.grant_user_permission(self.guest)
        self.shared.grant_user_permission(self.stranger)
        self.unshare(FeedUserPermission, "feeduserpermission-detail", user=self.guest)
        self.assertTrue(self.output.has_user_permission(self.stranger, "w"))
        self.assertTrue(self.linked.has_user_permission(self.stranger, "w"))


class LinksAfterAMoveTests(SharingTests):
    """The links in SHARED and PUBLIC follow what they point to when it moves."""

    def setUp(self):
        super().setUp()
        self.top = self.folder("top")
        self.inner = self.folder("top/inner")
        self.leaf = self.file(self.inner)

    def share(self, view, obj):
        response = self.send(
            "post", self.owner, view, obj.pk, username="guest", permission="r"
        )
        self.assertEqual(response.status_code, 201)

    def links(self, root):
        """Return the target and stored contents of each link in PUBLIC or SHARED."""
        storage = connect_storage(settings)
        return {
            lf.fname.name: (lf.path, storage.download_obj(lf.fname.name).decode())
            for lf in ChrisLinkFile.objects.filter(parent_folder__path=root)
        }

    def expected(self, root, *paths):
        return {
            f"{root}/{path.replace('/', '_')}.chrislink": (path, path) for path in paths
        }

    def test_the_shared_links_of_a_moved_folder_and_what_is_in_it(self):
        self.share("folderuserpermission-list", self.top)
        new = "home/owner/uploads/renamed"
        response = self.send(
            "put", self.owner, "chrisfolder-detail", self.top.pk, path=new
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.links("SHARED"), self.expected("SHARED", new))
        link = ChrisLinkFile.objects.get(parent_folder__path="SHARED")
        self.assertTrue(link.has_user_permission(self.guest, "r"))

        grant = FolderUserPermission.objects.get(folder=self.top, user=self.guest)
        response = self.send(
            "delete", self.owner, "folderuserpermission-detail", grant.pk
        )
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.links("SHARED"), {})

    def test_the_links_of_what_is_in_a_moved_folder(self):
        self.share("folderuserpermission-list", self.inner)
        self.inner.grant_public_access()
        self.inner.create_public_link()
        new = "home/owner/uploads/renamed"
        self.send("put", self.owner, "chrisfolder-detail", self.top.pk, path=new)
        for root in ("SHARED", "PUBLIC"):
            self.assertEqual(self.links(root), self.expected(root, f"{new}/inner"))

    def test_the_links_of_a_moved_file(self):
        self.share("fileuserpermission-list", self.leaf)
        self.leaf.grant_public_access()
        self.leaf.create_public_link()
        new = "home/owner/uploads/renamed.txt"
        response = self.send(
            "put", self.owner, "chrisfile-detail", self.leaf.pk, new_file_path=new
        )
        self.assertEqual(response.status_code, 200)
        for root in ("SHARED", "PUBLIC"):
            self.assertEqual(self.links(root), self.expected(root, new))

    def test_the_links_of_a_sibling_whose_name_starts_the_same_stay(self):
        sibling = self.folder("top2")
        self.share("folderuserpermission-list", sibling)
        new = "home/owner/uploads/renamed"
        self.send("put", self.owner, "chrisfolder-detail", self.top.pk, path=new)
        self.assertEqual(self.links("SHARED"), self.expected("SHARED", sibling.path))

    def test_a_link_goes_when_another_has_the_name_it_would_get(self):
        self.share("folderuserpermission-list", self.top)
        # both paths name a link home_owner_uploads_x_y.chrislink
        taken = self.folder("x/y")
        self.share("folderuserpermission-list", taken)
        new = "home/owner/uploads/x_y"
        response = self.send(
            "put", self.owner, "chrisfolder-detail", self.top.pk, path=new
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.links("SHARED"), self.expected("SHARED", taken.path))
