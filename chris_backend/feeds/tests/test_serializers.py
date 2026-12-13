import logging
from unittest import mock

from django.test import TestCase
from django.contrib.auth.models import User
from django.conf import settings
from rest_framework import serializers

from plugins.models import PluginMeta, Plugin, ComputeResource
from plugininstances.models import PluginInstance
from feeds.models import Feed, Tag, Tagging
from feeds.serializers import TaggingSerializer, FeedSerializer
from core.serializers import save_validated_fields


COMPUTE_RESOURCE_URL = settings.COMPUTE_RESOURCE_URL
CHRIS_SUPERUSER_PASSWORD = settings.CHRIS_SUPERUSER_PASSWORD


class SerializerTests(TestCase):
    def setUp(self):
        # avoid cluttered console output (for instance logging all the http requests)
        logging.disable(logging.WARNING)

        # create superuser chris (owner of root folders)
        self.chris_username = "chris"
        self.chris_password = CHRIS_SUPERUSER_PASSWORD

        self.username = "foo"
        self.password = "bar"
        self.feedname = "Feed1"
        self.other_username = "boo"
        self.other_password = "far"

        (self.compute_resource, tf) = ComputeResource.objects.get_or_create(
            name="host", compute_url=COMPUTE_RESOURCE_URL
        )

        # create users
        User.objects.create_user(
            username=self.other_username, password=self.other_password
        )
        user = User.objects.create_user(username=self.username, password=self.password)

        # create a "fs" plugin
        (pl_meta, tf) = PluginMeta.objects.get_or_create(name="pacspull", type="fs")
        (plugin, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin.compute_resources.set([self.compute_resource])
        plugin.save()

        # create a feed by creating a "fs" plugin instance
        pl_inst = PluginInstance.objects.create(
            plugin=plugin,
            owner=user,
            compute_resource=plugin.compute_resources.all()[0],
        )
        pl_inst.feed.name = self.feedname
        pl_inst.feed.save()

    def tearDown(self):
        # re-enable logging
        logging.disable(logging.NOTSET)


class TaggingSerializerTests(SerializerTests):
    def setUp(self):
        super(TaggingSerializerTests, self).setUp()

        # create a tag
        self.user = User.objects.get(username=self.username)
        (tag, tf) = Tag.objects.get_or_create(
            name="Tag1", color="blue", owner=self.user
        )

        # tag self.feedname with Tag1
        feed = Feed.objects.get(name=self.feedname)
        Tagging.objects.get_or_create(tag=tag, feed=feed)

    def test_create(self):
        """Test that create raises a ValidationError for a tagging already in the DB."""
        feed = Feed.objects.get(name=self.feedname)
        tag = Tag.objects.get(name="Tag1")
        data = {"tag": tag, "feed": feed}
        tagging_serializer = TaggingSerializer(data=data)
        with self.assertRaises(serializers.ValidationError):
            tagging_serializer.create(data)

    def test_validate_tag(self):
        """Test that validate_tag returns the tag, or raises a ValidationError."""
        feed = Feed.objects.get(name=self.feedname)
        tag = Tag.objects.get(name="Tag1")
        data = {"tag": tag, "feed": feed}
        tagging_serializer = TaggingSerializer(data=data)
        tagging_serializer.context["request"] = mock.Mock()
        tagging_serializer.context["request"].user = self.user

        tag_inst = tagging_serializer.validate_tag(tag.id)
        self.assertEqual(tag, tag_inst)

        with self.assertRaises(serializers.ValidationError):
            tagging_serializer.validate_tag("")  # error if no id is passed

        with self.assertRaises(serializers.ValidationError):
            tagging_serializer.validate_tag(tag.id + 1)  # error if tag not found in DB

    def test_validate_feed(self):
        """Test that validate_feed returns the feed, or raises a ValidationError."""
        feed = Feed.objects.get(name=self.feedname)
        tag = Tag.objects.get(name="Tag1")
        data = {"tag": tag, "feed": feed}
        tagging_serializer = TaggingSerializer(data=data)
        tagging_serializer.context["request"] = mock.Mock()
        tagging_serializer.context["request"].user = self.user

        feed_inst = tagging_serializer.validate_feed(feed.id)
        self.assertEqual(feed, feed_inst)

        with self.assertRaises(serializers.ValidationError):
            tagging_serializer.validate_feed("")  # error if no id is passed

        with self.assertRaises(serializers.ValidationError):
            tagging_serializer.validate_feed(
                feed.id + 1
            )  # error if feed not found in DB

        with self.assertRaises(serializers.ValidationError):
            other_user = User.objects.get(username=self.other_username)
            tagging_serializer.context["request"].user = other_user
            tagging_serializer.validate_feed(feed.id)  # error if users doesn't own feed


class FeedSerializerTests(SerializerTests):
    def setUp(self):
        super(FeedSerializerTests, self).setUp()
        feed = Feed.add_jobs_status_count(Feed.objects.all()).get(name=self.feedname)
        self.feed_serializer = FeedSerializer(feed)

    def test_update_saves_only_the_fields_the_request_changes(self):
        """Test that update leaves alone the fields the request did not change."""
        feed = self.feed_serializer.instance
        # A deletion requested since the request read the feed.
        Feed.objects.filter(pk=feed.pk).update(deletion_status="pending")

        self.feed_serializer.update(feed, {"name": "renamed"})

        feed = Feed.objects.get(pk=feed.pk)
        self.assertEqual((feed.name, feed.deletion_status), ("renamed", "pending"))

    def test_save_validated_fields_sets_a_to_many_relation_too(self):
        feed = self.feed_serializer.instance
        other = User.objects.create_user(username="other", password="other-pass")

        save_validated_fields(feed, {"name": "renamed", "shared_users": [other]})

        feed = Feed.objects.get(pk=feed.pk)
        self.assertEqual(feed.name, "renamed")
        self.assertEqual(list(feed.shared_users.all()), [other])

    def test_get_started_jobs(self):
        """Test that get_created_jobs counts plugin instances in 'created' status."""
        count = self.feed_serializer.get_created_jobs(self.feed_serializer.instance)
        self.assertEqual(count, 1)

    def test_get_finished_jobs(self):
        """Test that get_finished_jobs counts the finishedSuccessfully instances."""
        count = self.feed_serializer.get_finished_jobs(self.feed_serializer.instance)
        self.assertEqual(count, 0)

    def test_get_errored_jobs(self):
        """Test that get_errored_jobs counts the finishedWithError instances."""
        started_jobs = self.feed_serializer.get_errored_jobs(
            self.feed_serializer.instance
        )
        self.assertEqual(started_jobs, 0)

    def test_get_cancelled_jobs(self):
        """Test that get_cancelled_jobs counts the cancelled plugin instances."""
        started_jobs = self.feed_serializer.get_cancelled_jobs(
            self.feed_serializer.instance
        )
        self.assertEqual(started_jobs, 0)
