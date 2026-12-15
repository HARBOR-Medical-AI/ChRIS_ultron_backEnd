import logging

from django.contrib.auth.models import User
from django.test import TestCase
from django.conf import settings

from plugins.models import PluginMeta, Plugin, PluginParameter, DefaultIntParameter
from plugins.models import ComputeResource
from pipelines.models import Pipeline, PluginPiping
from pipelines.services import manager


COMPUTE_RESOURCE_URL = settings.COMPUTE_RESOURCE_URL


class PipelineManagerTests(TestCase):
    def setUp(self):
        # avoid cluttered console output (for instance logging all the http requests)
        logging.disable(logging.WARNING)

        self.plugin_ds_name = "simpledsapp"
        self.plugin_ds_version = "0.1"
        self.plugin_ds_parameters = {
            "dummyInt": {"type": "integer", "optional": True, "default": 111111}
        }
        self.username = "foo"
        self.password = "foo-pass"  # nosemgrep - a test password

        (self.compute_resource, tf) = ComputeResource.objects.get_or_create(
            name="host", compute_url=COMPUTE_RESOURCE_URL
        )

        # create plugin
        (pl_meta, tf) = PluginMeta.objects.get_or_create(
            name=self.plugin_ds_name, type="ds"
        )
        (plugin_ds, tf) = Plugin.objects.get_or_create(
            meta=pl_meta, version=self.plugin_ds_version
        )
        plugin_ds.compute_resources.set([self.compute_resource])
        plugin_ds.save()

        # add a parameter with a default
        (plg_param_ds, tf) = PluginParameter.objects.get_or_create(
            plugin=plugin_ds,
            name="dummyInt",
            type=self.plugin_ds_parameters["dummyInt"]["type"],
            optional=self.plugin_ds_parameters["dummyInt"]["optional"],
        )
        default = self.plugin_ds_parameters["dummyInt"]["default"]
        DefaultIntParameter.objects.get_or_create(
            plugin_param=plg_param_ds, value=default
        )  # set plugin parameter default

        # create user
        user = User.objects.create_user(username=self.username, password=self.password)

        # create a pipeline
        self.pipeline_name = "Pipeline1"
        (pipeline, tf) = Pipeline.objects.get_or_create(
            name=self.pipeline_name, owner=user, category="test"
        )

        # create two plugin pipings
        (pip, tf) = PluginPiping.objects.get_or_create(
            title="pip1", plugin=plugin_ds, pipeline=pipeline
        )
        PluginPiping.objects.get_or_create(
            title="pip2", plugin=plugin_ds, previous=pip, pipeline=pipeline
        )

        self.pipeline_manager = manager.PipelineManager()

    def tearDown(self):
        # re-enable logging
        logging.disable(logging.NOTSET)

    def test_mananger_can_add_pipeline(self):
        """Test that the manager adds a new pipeline to the system."""
        plugin_tree = (
            '[{"title": "pip3", "plugin_name": "simpledsapp", '
            '"plugin_version": "0.1", "previous": null},  {"title": '
            '"pip4", "plugin_name": "simpledsapp", "plugin_version": "0.1",  '
            '"previous": "pip3"}]'
        )
        self.pipeline_manager.run(
            ["add", "Pipeline2", self.username, plugin_tree, "--unlock"]
        )
        self.assertEqual(Pipeline.objects.count(), 2)

    def test_mananger_can_modify_pipeline(self):
        """Test that the manager modifies an existing pipeline."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        initial_modification_date = pipeline.modification_date
        self.pipeline_manager.run(["modify", str(pipeline.id), "--name", "Pipeline2"])
        pipeline = Pipeline.objects.get(pk=pipeline.id)
        self.assertTrue(pipeline.modification_date > initial_modification_date)
        self.assertEqual(pipeline.name, "Pipeline2")

    def test_mananger_can_remove_pipeline(self):
        """Test that the manager removes a pipeline with its pipings."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        self.pipeline_manager.run(["remove", str(pipeline.id)])
        self.assertEqual(Pipeline.objects.count(), 0)
        self.assertEqual(PluginPiping.objects.count(), 0)

    def test_mananger_can_get_pipeline(self):
        """Test that the manager returns a pipeline by its id."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        self.assertEqual(pipeline, self.pipeline_manager.get_pipeline(pipeline.id))

    def test_manager_get_pipeline_raises_for_missing_id(self):
        """Test that get_pipeline raises NameError when no pipeline has the given id."""
        with self.assertRaises(NameError):
            self.pipeline_manager.get_pipeline(999999)

    def test_manager_add_pipeline_with_optional_metadata(self):
        """Test that the 'add' command saves the optional metadata flags.

        It persists --authors, --category and --description on the new pipeline.
        """
        plugin_tree = (
            '[{"title": "pip3", "plugin_name": "simpledsapp", '
            '"plugin_version": "0.1", "previous": null}]'
        )
        self.pipeline_manager.run(
            [
                "add",
                "PipelineMetadata",
                self.username,
                plugin_tree,
                "--authors",
                "Author One",
                "--category",
                "TestCategory",
                "--description",
                "pipeline description",
            ]
        )
        pipeline = Pipeline.objects.get(name="PipelineMetadata")
        self.assertEqual(pipeline.authors, "Author One")
        self.assertEqual(pipeline.category, "TestCategory")
        self.assertEqual(pipeline.description, "pipeline description")
        # without --unlock the pipeline stays locked (the model default)
        self.assertTrue(pipeline.locked)

    def test_manager_modify_pipeline_optional_fields_and_unlock(self):
        """Test that 'modify' saves the optional fields and honors the --unlock flag.

        It updates the optional --authors, --category and --description fields. The
        --unlock flag flips the locked flag to False.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        self.assertTrue(pipeline.locked)
        self.pipeline_manager.run(
            [
                "modify",
                str(pipeline.id),
                "--authors",
                "New Author",
                "--category",
                "NewCategory",
                "--description",
                "new desc",
                "--unlock",
            ]
        )
        pipeline.refresh_from_db()
        self.assertEqual(pipeline.authors, "New Author")
        self.assertEqual(pipeline.category, "NewCategory")
        self.assertEqual(pipeline.description, "new desc")
        self.assertFalse(pipeline.locked)
