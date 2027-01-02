"""Tests of what sharing, unsharing, publishing and moving give other users."""

import json
import logging

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.models import (
    ChrisFolder,
    ChrisLinkFile,
)
from core.storage import connect_storage
from feeds.models import Comment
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
