import logging
import io
import json
from unittest import mock

import yaml

from django.test import TestCase
from django.contrib.auth.models import User
from django.conf import settings
from django.core.files.base import ContentFile
from rest_framework import serializers

from plugininstances.models import PluginInstance, StrParameter
from plugins.models import PluginMeta, Plugin
from plugins.models import ComputeResource
from plugins.models import PluginParameter, DefaultStrParameter, DefaultIntParameter
from pipelines.models import (
    Pipeline,
    PluginPiping,
)
from pipelines.serializers import (
    PipelineSerializer,
    PipelineSourceFileSerializer,
    PluginPipingSerializer,
)


COMPUTE_RESOURCE_URL = settings.COMPUTE_RESOURCE_URL
CHRIS_SUPERUSER_PASSWORD = settings.CHRIS_SUPERUSER_PASSWORD


# In these tests, a method that refuses a value raises serializers.ValidationError.
class SerializerTests(TestCase):
    def setUp(self):
        # avoid cluttered console output (for instance logging all the http requests)
        logging.disable(logging.WARNING)

        # create superuser chris (owner of root folders)
        self.chris_username = "chris"
        self.chris_password = CHRIS_SUPERUSER_PASSWORD

        self.plugin_fs_name = "simplefsapp"
        self.plugin_fs_parameters = {
            "dir": {"type": "string", "optional": True, "default": "./"}
        }
        self.plugin_ds_name = "simpledsapp"
        self.plugin_ds_parameters = {
            "dummyInt": {"type": "integer", "optional": True, "default": 111111}
        }
        self.plugin_ts_name = "ts_copy"

        self.username = "foo"
        self.password = "foo-pass"  # nosemgrep - a test password

        (self.compute_resource, tf) = ComputeResource.objects.get_or_create(
            name="host", compute_url=COMPUTE_RESOURCE_URL
        )

        # create plugins
        (pl_meta, tf) = PluginMeta.objects.get_or_create(
            name=self.plugin_fs_name, type="fs"
        )
        (plugin_fs, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_fs.compute_resources.set([self.compute_resource])
        plugin_fs.save()

        (pl_meta, tf) = PluginMeta.objects.get_or_create(
            name=self.plugin_ds_name, type="ds"
        )
        (plugin_ds, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_ds.compute_resources.set([self.compute_resource])
        plugin_ds.save()

        # add plugins' parameters
        (plg_param_fs, tf) = PluginParameter.objects.get_or_create(
            plugin=plugin_fs,
            name="dir",
            type=self.plugin_fs_parameters["dir"]["type"],
            optional=self.plugin_fs_parameters["dir"]["optional"],
        )
        default = self.plugin_fs_parameters["dir"]["default"]
        DefaultStrParameter.objects.get_or_create(
            plugin_param=plg_param_fs, value=default
        )  # set plugin parameter default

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

        (pl_meta, tf) = PluginMeta.objects.get_or_create(
            name=self.plugin_ts_name, type="ts"
        )
        (plugin_ts, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_ts.compute_resources.set([self.compute_resource])
        plugin_ts.save()

        # add a parameter with a default
        (plg_param_ts, tf) = PluginParameter.objects.get_or_create(
            plugin=plugin_ts, name="plugininstances", type="string", optional=True
        )
        default = ""
        DefaultStrParameter.objects.get_or_create(
            plugin_param=plg_param_ts, value=default
        )  # set plugin parameter default

        # create user
        user = User.objects.create_user(username=self.username, password=self.password)

        # create a pipeline
        self.pipeline_name = "Pipeline1"
        Pipeline.objects.get_or_create(
            name=self.pipeline_name, owner=user, category="test"
        )

    def tearDown(self):
        # re-enable logging
        logging.disable(logging.NOTSET)


class PipelineSerializerTests(SerializerTests):
    def setUp(self):
        super(PipelineSerializerTests, self).setUp()

    def test_create(self):
        """Test that 'create' makes a pipeline with a plugin tree."""
        plugin_ds1 = Plugin.objects.get(meta__name=self.plugin_ds_name)
        (pl_meta, tf) = PluginMeta.objects.get_or_create(name="mri_analyze", type="ds")
        (plugin_ds2, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_ds2.compute_resources.set([self.compute_resource])
        plugin_ds2.save()

        owner = User.objects.get(username=self.username)
        plugin_tree = (
            '[{"title": "pip1", "plugin_id": '
            + str(plugin_ds1.id)
            + ', "previous": null}, {"title": "pip2", "plugin_id": '
            + str(plugin_ds2.id)
            + ', "previous": "pip1"}]'
        )
        data = {"name": "Pipeline2", "plugin_tree": plugin_tree}

        pipeline_serializer = PipelineSerializer(data=data)
        pipeline_serializer.is_valid(raise_exception=True)
        pipeline_serializer.validated_data["owner"] = owner
        pipeline = pipeline_serializer.create(pipeline_serializer.validated_data)
        pipeline_plg_names = [plugin.meta.name for plugin in pipeline.plugins.all()]
        self.assertIn(self.plugin_ds_name, pipeline_plg_names)
        self.assertIn("mri_analyze", pipeline_plg_names)

    def test_update(self):
        """Test that 'update' updates an existing pipeline.

        It works even when 'validated_data' holds 'plugin_tree' and 'plugin_inst_id'.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        validated_data = {
            "name": "Pipeline2",
            "plugin_tree": {"root_index": 0},
            "plugin_inst_id": 1,
        }
        pipeline_serializer.update(pipeline, validated_data)
        self.assertEqual(pipeline.name, "Pipeline2")

    def test_validate_validates_required_fields_on_create(self):
        """Test that validate requires 'plugin_tree' or 'plugin_inst_id' on create."""
        owner = User.objects.get(username=self.username)
        data = {"name": "Pipeline2", "owner": owner}
        pipeline_serializer = PipelineSerializer(data=data)
        with self.assertRaises(serializers.ValidationError):
            pipeline_serializer.validate(data)

    def test_validate_name(self):
        """Test that validate_name refuses the name of a pipeline already in the DB.

        It returns a unique name unchanged.
        """
        pipeline_serializer = PipelineSerializer(data={})
        with self.assertRaises(serializers.ValidationError):
            pipeline_serializer.validate_name(self.pipeline_name)
        self.assertEqual(
            pipeline_serializer.validate_name("UniquePipelineName"),
            "UniquePipelineName",
        )

    def test_validate_plugin_inst_id(self):
        """Test that validate_plugin_inst_id checks the plugin instance id.

        The id must name a plugin instance in the DB that is not of type 'fs'.
        """
        owner = User.objects.get(username=self.username)
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_fs = Plugin.objects.get(meta__name=self.plugin_fs_name)
        (plugin_fs_inst, tf) = PluginInstance.objects.get_or_create(
            plugin=plugin_fs, owner=owner, compute_resource=self.compute_resource
        )
        with self.assertRaises(serializers.ValidationError):
            pipeline_serializer.validate_plugin_inst_id(plugin_fs_inst.id + 1)
        with self.assertRaises(serializers.ValidationError):
            pipeline_serializer.validate_plugin_inst_id(plugin_fs_inst.id)

    def test_validate_plugin_tree_is_json_string(self):
        """Test that validate_plugin_tree refuses a tree that is not proper JSON."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        tree = '[{plugin_id: 8, "previous": null}]'
        with self.assertRaises(serializers.ValidationError):
            pipeline_serializer.validate_plugin_tree(tree)

    def test_validate_plugin_tree_does_not_contain_empty_list(self):
        """Test that validate_plugin_tree refuses an empty list as the tree."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        tree = "[]"
        with self.assertRaises(serializers.ValidationError):
            pipeline_serializer.validate_plugin_tree(tree)

    def test_validate_plugin_tree_plugins_exist_and_not_fs(self):
        """Test that validate_plugin_tree refuses unknown plugins and 'fs' plugins."""
        plugin_fs = Plugin.objects.get(meta__name=self.plugin_fs_name)
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        unknown = [{"plugin_id": plugin_fs.id + 100, "title": "a", "previous": None}]
        with self.assertRaisesRegex(
            serializers.ValidationError, "Couldn't find any plugin with id"
        ):
            pipeline_serializer.validate_plugin_tree(json.dumps(unknown))
        fs = [{"plugin_id": plugin_fs.id, "title": "a", "previous": None}]
        with self.assertRaisesRegex(serializers.ValidationError, "of type 'fs'"):
            pipeline_serializer.validate_plugin_tree(json.dumps(fs))

    def test_validate_plugin_tree_raises_validation_error_if_invalid_previous_found(
        self,
    ):
        """Test that validate_plugin_tree refuses a node with an invalid previous.

        First a tree with two roots, then one whose node names an unknown
        previous title.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds1 = Plugin.objects.get(meta__name=self.plugin_ds_name)

        (pl_meta, tf) = PluginMeta.objects.get_or_create(name="mri_analyze", type="ds")
        (plugin_ds2, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_ds2.compute_resources.set([self.compute_resource])
        plugin_ds2.save()

        tree_list = [
            {
                "plugin_id": plugin_ds1.id,
                "title": plugin_ds1.meta.name,
                "previous": None,
            },
            {
                "plugin_id": plugin_ds2.id,
                "title": plugin_ds2.meta.name,
                "previous": plugin_ds1.meta.name,
            },
            {"plugin_id": plugin_ds1.id, "title": "piping1", "previous": None},
        ]
        with self.assertRaisesRegex(serializers.ValidationError, "not connected"):
            pipeline_serializer.validate_plugin_tree(json.dumps(tree_list))

        tree_list = [
            {
                "plugin_id": plugin_ds1.id,
                "title": plugin_ds1.meta.name,
                "previous": None,
            },
            {
                "plugin_id": plugin_ds2.id,
                "title": plugin_ds2.meta.name,
                "previous": "unknowntitle",
            },
        ]
        with self.assertRaisesRegex(
            serializers.ValidationError, "Could not find any node with title"
        ):
            pipeline_serializer.validate_plugin_tree(json.dumps(tree_list))

    def test_validate_plugin_tree_raises_validation_error_if_no_root_found(self):
        """Test that validate_plugin_tree refuses a tree list with no root node."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds1 = Plugin.objects.get(meta__name=self.plugin_ds_name)

        (pl_meta, tf) = PluginMeta.objects.get_or_create(name="mri_analyze", type="ds")
        (plugin_ds2, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_ds2.compute_resources.set([self.compute_resource])
        plugin_ds2.save()

        tree_list = [
            {"plugin_id": plugin_ds1.id, "previous": "plugin0", "title": "plugin0"},
            {"plugin_id": plugin_ds2.id, "previous": "plugin0", "title": "plugin1"},
            {"plugin_id": plugin_ds1.id, "previous": "plugin1", "title": "plugin2"},
        ]
        with self.assertRaisesRegex(
            serializers.ValidationError, "Couldn't find the root"
        ):
            pipeline_serializer.validate_plugin_tree(json.dumps(tree_list))

    def test_validate_plugin_tree_raises_validation_error_if_missing_a_tree_title(self):
        """Test that validate_plugin_tree refuses a node without a title."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        tree = json.dumps([{"plugin_id": plugin_ds.id, "previous": None}])
        with self.assertRaisesRegex(serializers.ValidationError, "must have a title"):
            pipeline_serializer.validate_plugin_tree(tree)

    def test_validate_plugin_tree_raises_validation_error_if_duplicated_tree_title(
        self,
    ):
        """Test that validate_plugin_tree refuses a duplicated title."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        title = 20 * "s"
        tree = [
            {"plugin_id": plugin_ds.id, "title": title, "previous": None},
            {"plugin_id": plugin_ds.id, "title": title, "previous": title},
        ]
        with self.assertRaisesRegex(serializers.ValidationError, "duplicated titles"):
            pipeline_serializer.validate_plugin_tree(json.dumps(tree))

    def test_validate_plugin_tree_raises_validation_error_if_title_too_long(self):
        """Test that validate_plugin_tree refuses a title that is too long.

        The title is longer than the model's max_length=100. The auto-generated title
        field of PluginPipingSerializer does the check.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        long_title = 200 * "s"
        tree = json.dumps(
            [{"plugin_id": plugin_ds.id, "title": long_title, "previous": None}]
        )
        with self.assertRaises(serializers.ValidationError):
            pipeline_serializer.validate_plugin_tree(tree)

    def test_validate_plugin_tree_error_message_reports_failing_node_title(self):
        """Test that the ValidationError names the node that failed, not the last one.

        This is a regression test. A node that is not the last fails its own
        validation, as when its cpu_limit is below the plugin's min_cpu_limit. The
        error must name that node's title, not the title of the last node in the tree.
        """
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        below_min_cpu = plugin_ds.min_cpu_limit - 1
        failing_title = "first-node"
        last_title = "last-node-different"
        tree = json.dumps(
            [
                {
                    "plugin_id": plugin_ds.id,
                    "title": failing_title,
                    "previous": None,
                    "cpu_limit": below_min_cpu,
                },
                {
                    "plugin_id": plugin_ds.id,
                    "title": last_title,
                    "previous": failing_title,
                },
            ]
        )

        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        with self.assertRaises(serializers.ValidationError) as ctx:
            pipeline_serializer.validate_plugin_tree(tree)

        msg = str(ctx.exception.detail)
        self.assertIn(failing_title, msg)
        self.assertNotIn(last_title, msg)

    def test_validate_plugin_parameter_defaults_raises_validation_error_if_missing_default(
        self,
    ):
        """Test that a parameter default entry needs a 'default' key.

        An entry without 'name' matches no parameter and is ignored.
        """
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        title_to_ix = {"plugin0": 0, "plugin1": 1}
        prev_title = "plugin0"
        parameter_defaults = [{"name": "dummyInt"}]
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer.validate_plugin_parameter_defaults(
                plugin_ds, prev_title, title_to_ix, parameter_defaults
            )
        parameter_defaults = [{"name": "dummyInt", "default": 3}]
        PipelineSerializer.validate_plugin_parameter_defaults(
            plugin_ds, prev_title, title_to_ix, parameter_defaults
        )

    def test_validate_plugin_parameter_defaults_validates_all_defaults_can_be_defined(
        self,
    ):
        """Test that a parameter with no default at all is refused."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        # add a parameter without a default
        PluginParameter.objects.get_or_create(
            plugin=plugin_ds, name="dummyFloat", type="float", optional=False
        )
        title_to_ix = {"plugin0": 0}
        prev_title = None
        parameter_defaults = []
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer.validate_plugin_parameter_defaults(
                plugin_ds, prev_title, title_to_ix, parameter_defaults
            )

    def test_validate_plugin_parameter_defaults_raises_validation_error_if_invalid_default_value(
        self,
    ):
        """Test that validate_plugin_parameter_defaults refuses an invalid default."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        prev_ix = 0
        nplugin = 2
        parameter_defaults = [{"name": "dummyInt", "default": True}]
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer.validate_plugin_parameter_defaults(
                plugin_ds, prev_ix, nplugin, parameter_defaults
            )

    def test_validate_plugin_parameter_defaults_raises_validation_error_if_invalid_ts_default_value(
        self,
    ):
        """Test that validate_plugin_parameter_defaults checks a ts plugin's defaults.

        It raises ValidationError for an invalid default value of the plugininstances
        parameter of a ts plugin.
        """
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        title_to_ix = {"plugin0": 0, "plugin1": 1, "plugin2": 2}
        prev_title = "plugin0"

        parameter_defaults = [
            {"name": "plugininstances", "default": "plugin1"}
        ]  # list doesn't include prev_title
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer.validate_plugin_parameter_defaults(
                plugin_ts, prev_title, title_to_ix, parameter_defaults
            )

        parameter_defaults = [
            {"name": "plugininstances", "default": ""}
        ]  # empty list doesn't include prev_title
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer.validate_plugin_parameter_defaults(
                plugin_ts, prev_title, title_to_ix, parameter_defaults
            )

        parameter_defaults = [
            {"name": "plugininstances", "default": "plugin0,unknowntitle"}
        ]  # list with unknown titles
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer.validate_plugin_parameter_defaults(
                plugin_ts, prev_title, title_to_ix, parameter_defaults
            )
        prev_title = None
        parameter_defaults = [
            {"name": "plugininstances", "default": "plugin0"}
        ]  # default must be the empty string
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer.validate_plugin_parameter_defaults(
                plugin_ts, prev_title, title_to_ix, parameter_defaults
            )

    def test_validate_DAG_raises_validation_error_if_cycle_found(self):
        """Test that validate_DAG refuses a cycle of indices."""
        tree_list = [
            {
                "plugin_id": 4,
                "previous": None,
                "title": "simpleds1",
                "plugin_parameter_defaults": [],
            },
            {
                "plugin_id": 4,
                "previous": 0,
                "title": "simpleds2",
                "plugin_parameter_defaults": [],
            },
            {
                "plugin_id": 1,
                "previous": 0,
                "title": "topo1",
                "plugin_parameter_defaults": [
                    {"name": "plugininstances", "default": "0,2"}
                ],
            },
        ]

        plugin_is_ts_list = [False, False, True]

        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        with self.assertRaises(serializers.ValidationError):
            pipeline_serializer.validate_DAG(tree_list, plugin_is_ts_list)

    def test_validate_DAG(self):
        """Test that validate_DAG accepts a pipeline without cycles."""
        tree_list = [
            {
                "plugin_id": 4,
                "previous": None,
                "title": "simpleds1",
                "plugin_parameter_defaults": [],
            },
            {
                "plugin_id": 4,
                "previous": 0,
                "title": "simpleds2",
                "plugin_parameter_defaults": [],
            },
            {
                "plugin_id": 1,
                "previous": 0,
                "title": "topo1",
                "plugin_parameter_defaults": [
                    {"name": "plugininstances", "default": "0,1"}
                ],
            },
        ]

        plugin_is_ts_list = [False, False, True]

        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        result = pipeline_serializer.validate_DAG(tree_list, plugin_is_ts_list)
        self.assertIsNone(result)

    def test_validate_DAG_first_plugin_ts_and_empty_string_default(self):
        """Test that validate_DAG accepts an acyclic pipeline whose first plugin is ts.

        The default of that plugin's plugininstances parameter is the empty string.
        """
        tree_list = [
            {
                "plugin_id": 1,
                "previous": None,
                "title": "topo1",
                "plugin_parameter_defaults": [
                    {"name": "plugininstances", "default": ""}
                ],
            },
            {
                "plugin_id": 4,
                "previous": 0,
                "title": "simpleds1",
                "plugin_parameter_defaults": [],
            },
        ]

        plugin_is_ts_list = [True, False]

        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        result = pipeline_serializer.validate_DAG(tree_list, plugin_is_ts_list)
        self.assertIsNone(result)

    def test_get_tree(self):
        """Test that get_tree makes a proper dictionary tree from a tree list."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds1 = Plugin.objects.get(meta__name=self.plugin_ds_name)

        (pl_meta, tf) = PluginMeta.objects.get_or_create(name="mri_analyze", type="ds")
        (plugin_ds2, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_ds2.compute_resources.set([self.compute_resource])
        plugin_ds2.save()

        tree_list = [
            {
                "plugin_id": plugin_ds1.id,
                "title": plugin_ds1.meta.name,
                "plugin_parameter_defaults": [],
                "previous": None,
            },
            {
                "plugin_id": plugin_ds2.id,
                "title": plugin_ds2.meta.name,
                "plugin_parameter_defaults": [],
                "previous": 0,
            },
            {
                "plugin_id": plugin_ds1.id,
                "title": "piping1",
                "plugin_parameter_defaults": [],
                "previous": 1,
            },
        ]

        tree = [
            {
                "plugin_id": plugin_ds1.id,
                "title": plugin_ds1.meta.name,
                "plugin_parameter_defaults": [],
                "child_indices": [1],
            },
            {
                "plugin_id": plugin_ds2.id,
                "title": plugin_ds2.meta.name,
                "plugin_parameter_defaults": [],
                "child_indices": [2],
            },
            {
                "plugin_id": plugin_ds1.id,
                "title": "piping1",
                "plugin_parameter_defaults": [],
                "child_indices": [],
            },
        ]
        expected_tree_dict = {"root_index": 0, "tree": tree}

        tree_dict = pipeline_serializer.get_tree(tree_list)
        self.assertEqual(tree_dict, expected_tree_dict)

    def test_get_tree_propagates_per_node_resource_fields(self):
        """Test that get_tree carries per-node resource overrides into the tree nodes.

        This is a regression test. The overrides are cpu_limit, memory_limit,
        number_of_workers and gpu_limit. A canonical tree node gets them only when the
        input node has them. Without this, the resource values of a YAML/JSON pipeline
        source file silently fail to reach the created PluginPiping rows.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)

        tree_list = [
            {
                "plugin_id": plugin_ds.id,
                "title": "root",
                "plugin_parameter_defaults": [],
                "previous": None,
                "cpu_limit": "2500m",
                "memory_limit": "512Mi",
                "number_of_workers": 2,
                "gpu_limit": 1,
            },
            {
                "plugin_id": plugin_ds.id,
                "title": "child",
                "plugin_parameter_defaults": [],
                "previous": 0,
            },
        ]
        tree_dict = pipeline_serializer.get_tree(tree_list)

        root = tree_dict["tree"][tree_dict["root_index"]]
        self.assertEqual(root["cpu_limit"], "2500m")
        self.assertEqual(root["memory_limit"], "512Mi")
        self.assertEqual(root["number_of_workers"], 2)
        self.assertEqual(root["gpu_limit"], 1)

        child = tree_dict["tree"][1]
        for f in ("cpu_limit", "memory_limit", "number_of_workers", "gpu_limit"):
            self.assertNotIn(f, child)

    def test__add_plugin_tree_to_pipeline(self):
        """Test that _add_plugin_tree_to_pipeline adds a plugin tree to a pipeline.

        The tree's plugins are associated with the pipeline in the DB.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds1 = Plugin.objects.get(meta__name=self.plugin_ds_name)

        (pl_meta, tf) = PluginMeta.objects.get_or_create(name="mri_analyze", type="ds")
        (plugin_ds2, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_ds2.compute_resources.set([self.compute_resource])
        plugin_ds2.save()

        (pl_meta, tf) = PluginMeta.objects.get_or_create(name="ts_copy", type="ts")
        (plugin_ts, tf) = Plugin.objects.get_or_create(meta=pl_meta, version="0.1")
        plugin_ts.compute_resources.set([self.compute_resource])
        plugin_ts.save()
        # add a parameter with a default
        (plg_param_ts, tf) = PluginParameter.objects.get_or_create(
            plugin=plugin_ts, name="plugininstances", type="string", optional=True
        )
        default = ""
        DefaultStrParameter.objects.get_or_create(
            plugin_param=plg_param_ts, value=default
        )  # set plugin parameter default

        tree = [
            {
                "plugin_id": plugin_ds1.id,
                "title": plugin_ds1.meta.name,
                "plugin_parameter_defaults": [],
                "child_indices": [1],
            },
            {
                "plugin_id": plugin_ds2.id,
                "title": "piping2",
                "plugin_parameter_defaults": [],
                "child_indices": [2],
            },
            {
                "plugin_id": plugin_ds1.id,
                "title": "piping1",
                "plugin_parameter_defaults": [],
                "child_indices": [3],
            },
            {
                "plugin_id": plugin_ts.id,
                "title": "piping3",
                "plugin_parameter_defaults": [
                    {"name": "plugininstances", "default": "1,2"}
                ],
                "child_indices": [4],
            },
            {
                "plugin_id": plugin_ds1.id,
                "title": "piping4",
                "plugin_parameter_defaults": [],
                "child_indices": [],
            },
        ]
        tree_dict = {"root_index": 0, "tree": tree}

        pipeline_serializer._add_plugin_tree_to_pipeline(pipeline, tree_dict)
        pipeline_plg_names = [plugin.meta.name for plugin in pipeline.plugins.all()]
        self.assertEqual(len(pipeline_plg_names), 5)
        self.assertEqual(
            len([name for name in pipeline_plg_names if name == self.plugin_ds_name]), 3
        )
        self.assertEqual(1, pipeline.plugins.filter(meta__type="ts").count())

        plg_pip_ids = [pip.id for pip in pipeline.plugin_pipings.all()]
        ts_pip = pipeline.plugin_pipings.filter(plugin__meta__type="ts").first()
        param = ts_pip.string_param.filter(plugin_param__name="plugininstances").first()
        parent_ixs = [int(parent_ix) for parent_ix in param.value.split(",")]
        for ix in parent_ixs:
            self.assertIn(ix, plg_pip_ids)

    def test__parse_plugin_tree_invalid_json(self):
        """Test that _parse_plugin_tree raises ValidationError for non-JSON input."""
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._parse_plugin_tree("not-a-json")

    def test__parse_plugin_tree_empty_list(self):
        """Test that _parse_plugin_tree raises ValidationError for an empty list."""
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._parse_plugin_tree("[]")

    def test__parse_plugin_tree_returns_list(self):
        """Test that _parse_plugin_tree returns the parsed list for valid input."""
        result = PipelineSerializer._parse_plugin_tree(
            '[{"title": "a", "previous": null}]'
        )
        self.assertEqual(result, [{"title": "a", "previous": None}])

    def test__build_title_to_ix_happy_path(self):
        """Test that _build_title_to_ix returns the title-to-index mapping."""
        plugin_list = [{"title": "a"}, {"title": "b"}, {"title": "c"}]
        self.assertEqual(
            PipelineSerializer._build_title_to_ix(plugin_list), {"a": 0, "b": 1, "c": 2}
        )

    def test__build_title_to_ix_missing_title_raises(self):
        """Test that _build_title_to_ix raises ValidationError for an untitled node."""
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._build_title_to_ix([{"title": "a"}, {}])

    def test__build_title_to_ix_duplicate_title_raises(self):
        """Test that _build_title_to_ix raises ValidationError on duplicated titles."""
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._build_title_to_ix([{"title": "a"}, {"title": "a"}])

    def test__validate_node_plugin_resolves_plugin_id(self):
        """Test that _validate_node_plugin resolves plugin_id and marks the root.

        It sets found_root_node on the root. It returns the plugin, prev_title and
        found_root_node as a tuple.
        """
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {"title": "a", "plugin_id": plugin_ds.id, "previous": None}
        plg, prev, found = PipelineSerializer._validate_node_plugin(d, {"a": 0}, False)
        self.assertEqual(plg.id, plugin_ds.id)
        self.assertIsNone(prev)
        self.assertTrue(found)

    def test__validate_node_plugin_resolves_plugin_name_and_version(self):
        """Test that _validate_node_plugin resolves a node by plugin name and version.

        It uses plugin_name and plugin_version when plugin_id is absent. It then
        assigns plugin_id back to d.
        """
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {
            "title": "a",
            "plugin_name": self.plugin_ds_name,
            "plugin_version": "0.1",
            "previous": None,
        }
        plg, _, _ = PipelineSerializer._validate_node_plugin(d, {"a": 0}, False)
        self.assertEqual(plg.id, plugin_ds.id)
        self.assertEqual(d["plugin_id"], plugin_ds.id)

    def test__validate_node_plugin_rejects_fs_plugin(self):
        """Test that _validate_node_plugin refuses a resolved plugin of type 'fs'."""
        plugin_fs = Plugin.objects.get(meta__name=self.plugin_fs_name)
        d = {"title": "a", "plugin_id": plugin_fs.id, "previous": None}
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_node_plugin(d, {"a": 0}, False)

    def test__validate_node_plugin_rejects_unknown_plugin_id(self):
        """Test that _validate_node_plugin refuses a plugin_id with no plugin."""
        d = {"title": "a", "plugin_id": 999999, "previous": None}
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_node_plugin(d, {"a": 0}, False)

    def test__validate_node_plugin_rejects_unknown_previous(self):
        """Test that _validate_node_plugin refuses an unknown previous title."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {"title": "b", "plugin_id": plugin_ds.id, "previous": "unknown"}
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_node_plugin(d, {"b": 0}, False)

    def test__validate_node_plugin_rejects_disconnected_tree(self):
        """Test that _validate_node_plugin refuses a second root (previous=None)."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {"title": "b", "plugin_id": plugin_ds.id, "previous": None}
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_node_plugin(d, {"b": 0}, True)

    def test__validate_previous_pointer_root_marks_found(self):
        """Test that _validate_previous_pointer returns True for a first root."""
        self.assertTrue(PipelineSerializer._validate_previous_pointer(None, {}, False))

    def test__validate_previous_pointer_second_root_raises(self):
        """Test that _validate_previous_pointer refuses a second None previous."""
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_previous_pointer(None, {}, True)

    def test__validate_previous_pointer_unknown_title_raises(self):
        """Test that _validate_previous_pointer refuses an unknown previous title."""
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_previous_pointer("unknown", {"a": 0}, False)

    def test__validate_previous_pointer_known_title_passthrough(self):
        """Test that _validate_previous_pointer returns found_root_node as is."""
        self.assertTrue(
            PipelineSerializer._validate_previous_pointer("a", {"a": 0}, True)
        )

    def test__resolve_node_plugin_by_id(self):
        """Test that _resolve_node_plugin resolves the Plugin by plugin_id."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {"plugin_id": plugin_ds.id}
        plg = PipelineSerializer._resolve_node_plugin(d)
        self.assertEqual(plg.id, plugin_ds.id)

    def test__resolve_node_plugin_by_name_and_version(self):
        """Test that _resolve_node_plugin finds a plugin by name and version."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {"plugin_name": self.plugin_ds_name, "plugin_version": "0.1"}
        plg = PipelineSerializer._resolve_node_plugin(d)
        self.assertEqual(plg.id, plugin_ds.id)
        # it back-fills the node's plugin_id
        self.assertEqual(d["plugin_id"], plugin_ds.id)

    def test__resolve_node_plugin_malformed_raises(self):
        """Test that _resolve_node_plugin refuses a node that names no plugin."""
        with self.assertRaises(serializers.ValidationError):
            # neither plugin_id nor plugin_name with plugin_version
            PipelineSerializer._resolve_node_plugin({})

    def test__resolve_node_plugin_unknown_id_raises(self):
        """Test that _resolve_node_plugin refuses a plugin_id not in the DB."""
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._resolve_node_plugin({"plugin_id": 99999})

    def test__resolve_node_plugin_unknown_name_and_version_raises(self):
        """Test that _resolve_node_plugin refuses an unknown plugin and names it."""
        with self.assertRaises(serializers.ValidationError) as ctx:
            PipelineSerializer._resolve_node_plugin(
                {"plugin_name": "no-such-plugin", "plugin_version": "99.99"}
            )
        # a lookup by name and version names the plugin in its message
        self.assertIn("no-such-plugin", str(ctx.exception.detail))

    def test__validate_node_resources_happy_path(self):
        """Test that _validate_node_resources accepts in-range per-piping resources."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {"title": "a", "cpu_limit": plugin_ds.min_cpu_limit}
        # should not raise
        PipelineSerializer._validate_node_resources(plugin_ds, d)

    def test__validate_node_resources_includes_node_title_in_error(self):
        """Test that _validate_node_resources names the failing node in its error."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        # a resource value out of range
        d = {"title": "failing-node", "cpu_limit": plugin_ds.min_cpu_limit - 1}
        with self.assertRaises(serializers.ValidationError) as ctx:
            PipelineSerializer._validate_node_resources(plugin_ds, d)
        self.assertIn("failing-node", str(ctx.exception.detail))

    def test__normalize_node_parameter_defaults_installs_empty_list(self):
        """Test that _normalize_node_parameter_defaults adds a missing default list."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {"title": "a"}
        PipelineSerializer._normalize_node_parameter_defaults(
            d, plugin_ds, None, {"a": 0}
        )
        self.assertEqual(d["plugin_parameter_defaults"], [])

    def test__normalize_node_parameter_defaults_maps_ts_titles_to_indices(self):
        """Test that _normalize_node_parameter_defaults maps ts titles to indices.

        It rewrites the 'plugininstances' default of 'ts' plugins. Comma-separated
        titles become comma-separated indices.
        """
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        d = {
            "title": "b",
            "plugin_parameter_defaults": [
                {"name": "plugininstances", "default": "a,b"}
            ],
        }
        title_to_ix = {"a": 0, "b": 1}
        PipelineSerializer._normalize_node_parameter_defaults(
            d, plugin_ts, "a", title_to_ix
        )
        self.assertEqual(d["plugin_parameter_defaults"][0]["default"], "0,1")

    def test__validate_user_default_invalid_value_type_raises(self):
        """Test that _validate_user_default refuses a default it cannot parse.

        The typed DEFAULT_PARAMETER_SERIALIZERS cannot parse the default value.
        """
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        param = plugin_ds.parameters.get(name="dummyInt")
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_user_default(
                plugin_ds,
                None,
                {},
                param,
                {"name": "dummyInt", "default": "not-an-int"},
            )

    def test__validate_user_default_missing_default_key_raises(self):
        """Test that _validate_user_default refuses an entry without 'default' key."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        param = plugin_ds.parameters.get(name="dummyInt")
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_user_default(
                plugin_ds, None, {}, param, {"name": "dummyInt"}
            )

    def test__validate_user_default_happy_path(self):
        """Test that _validate_user_default accepts a well-formed entry."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        param = plugin_ds.parameters.get(name="dummyInt")
        # should not raise
        PipelineSerializer._validate_user_default(
            plugin_ds, None, {}, param, {"name": "dummyInt", "default": 7}
        )

    def test__validate_ts_plugininstances_default_null_previous_with_default_raises(
        self,
    ):
        """Test that _validate_ts_plugininstances_default refuses a root's default."""
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        with self.assertRaises(serializers.ValidationError):
            # previous_title is None but a default is provided
            PipelineSerializer._validate_ts_plugininstances_default(
                plugin_ts, None, {"a": 0}, "a"
            )

    def test__validate_ts_plugininstances_default_set_previous_with_empty_default_raises(
        self,
    ):
        """Test that _validate_ts_plugininstances_default refuses an empty default."""
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        with self.assertRaises(serializers.ValidationError):
            # previous_title is set but the default is empty
            PipelineSerializer._validate_ts_plugininstances_default(
                plugin_ts, "a", {"a": 0}, ""
            )

    def test__validate_ts_plugininstances_default_happy_path(self):
        """Test that _validate_ts_plugininstances_default accepts known titles."""
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        # should not raise: the list holds the previous title and only known titles
        PipelineSerializer._validate_ts_plugininstances_default(
            plugin_ts, "a", {"a": 0, "b": 1}, "a,b"
        )

    def test__resolve_instance_tree_ts_indices_rewrites_ids(self):
        """Test that _resolve_instance_tree_ts_indices rewrites ids into indices.

        It rewrites 'plugininstances' from instance ids to tree indices. It also
        flattens plugin_id from the Plugin object to its primary key.
        """
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        tree_dict = {
            "root_index": 0,
            "tree": [
                {
                    "plugin_id": plugin_ds,
                    "plugin_parameter_defaults": [],
                    "child_indices": [1],
                },
                {
                    "plugin_id": plugin_ts,
                    "plugin_parameter_defaults": [
                        {"name": "plugininstances", "default": "100,200"}
                    ],
                    "child_indices": [],
                },
            ],
        }
        inst_id_to_ix = {100: 0, 200: 1}
        PipelineSerializer._resolve_instance_tree_ts_indices(tree_dict, inst_id_to_ix)
        self.assertEqual(tree_dict["tree"][0]["plugin_id"], plugin_ds.id)
        self.assertEqual(tree_dict["tree"][1]["plugin_id"], plugin_ts.id)
        self.assertEqual(
            tree_dict["tree"][1]["plugin_parameter_defaults"][0]["default"], "0,1"
        )

    def test__collect_tree_from_instance_duplicate_titles_raises(self):
        """Test that _collect_tree_from_instance refuses two instances of one title."""
        plugin_fs = Plugin.objects.get(meta__name=self.plugin_fs_name)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        owner = User.objects.get(username=self.username)
        root, _ = PluginInstance.objects.get_or_create(
            plugin=plugin_fs,
            owner=owner,
            title="dup",
            compute_resource=self.compute_resource,
        )
        PluginInstance.objects.get_or_create(
            plugin=plugin_ds,
            owner=owner,
            title="dup",
            previous=root,
            compute_resource=self.compute_resource,
        )
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._collect_tree_from_instance(root)

    def test__create_piping_persists_plugin_piping(self):
        """Test that _create_piping creates and returns a PluginPiping row.

        The row has the requested title, plugin and previous.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        node = {
            "plugin_id": plugin_ds.id,
            "title": "fresh-piping",
            "plugin_parameter_defaults": [],
        }
        piping = PipelineSerializer._create_piping(pipeline, node, None)
        self.assertEqual(piping.title, "fresh-piping")
        self.assertEqual(piping.plugin.id, plugin_ds.id)
        self.assertIsNone(piping.previous)
        self.assertEqual(
            PluginPiping.objects.filter(
                pipeline=pipeline, title="fresh-piping"
            ).count(),
            1,
        )

    def test__create_pipings_bfs_creates_all_pipings(self):
        """Test that _create_pipings_bfs creates one PluginPiping per tree node.

        It returns the index-to-piping dict in BFS order.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        tree_dict = {
            "root_index": 0,
            "tree": [
                {
                    "plugin_id": plugin_ds.id,
                    "title": "r",
                    "plugin_parameter_defaults": [],
                    "child_indices": [1, 2],
                },
                {
                    "plugin_id": plugin_ds.id,
                    "title": "c1",
                    "plugin_parameter_defaults": [],
                    "child_indices": [],
                },
                {
                    "plugin_id": plugin_ds.id,
                    "title": "c2",
                    "plugin_parameter_defaults": [],
                    "child_indices": [],
                },
            ],
        }
        plg_pipings_dict = PipelineSerializer._create_pipings_bfs(pipeline, tree_dict)
        self.assertEqual(set(plg_pipings_dict.keys()), {0, 1, 2})
        self.assertEqual(plg_pipings_dict[0].title, "r")
        self.assertEqual(plg_pipings_dict[1].previous, plg_pipings_dict[0])
        self.assertEqual(plg_pipings_dict[2].previous, plg_pipings_dict[0])

    def test__finalize_ts_pipings_rewrites_indices_to_piping_ids(self):
        """Test that _finalize_ts_pipings rewrites tree indices into piping ids.

        It rewrites the 'plugininstances' default of ts pipings. Comma-separated tree
        indices become comma-separated piping ids.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        tree_dict = {
            "root_index": 0,
            "tree": [
                {
                    "plugin_id": plugin_ds.id,
                    "title": "r",
                    "plugin_parameter_defaults": [],
                    "child_indices": [1],
                },
                {
                    "plugin_id": plugin_ts.id,
                    "title": "t",
                    "plugin_parameter_defaults": [
                        {"name": "plugininstances", "default": "0"}
                    ],
                    "child_indices": [],
                },
            ],
        }
        plg_pipings_dict = PipelineSerializer._create_pipings_bfs(pipeline, tree_dict)
        PipelineSerializer._finalize_ts_pipings(plg_pipings_dict)
        ts_param = (
            plg_pipings_dict[1]
            .string_param.filter(plugin_param__name="plugininstances")
            .first()
        )
        self.assertEqual(ts_param.value, str(plg_pipings_dict[0].id))

    def test_create_from_plugin_inst_id(self):
        """Test that PipelineSerializer.create builds a pipeline from an instance tree.

        The tree is of existing PluginInstances: this is the plugin_inst_id flow. It
        covers _build_tree_dict_from_instance and _collect_tree_from_instance. The
        pipeline must have one PluginPiping per visited instance. The
        'plugininstances' default of the 'ts' instance must be rewritten from an
        instance id to a piping id.
        """
        # use a linear chain: fs_root --> ds_node --> ts_node
        plugin_fs = Plugin.objects.get(meta__name=self.plugin_fs_name)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        owner = User.objects.get(username=self.username)

        fs_root = PluginInstance.objects.create(
            plugin=plugin_fs,
            owner=owner,
            title="fs_root",
            compute_resource=self.compute_resource,
        )
        ds_node = PluginInstance.objects.create(
            plugin=plugin_ds,
            owner=owner,
            title="ds_node",
            previous=fs_root,
            compute_resource=self.compute_resource,
        )
        ts_node = PluginInstance.objects.create(
            plugin=plugin_ts,
            owner=owner,
            title="ts_node",
            previous=ds_node,
            compute_resource=self.compute_resource,
        )

        # ts_node's 'plugininstances' parameter references ds_node by instance id
        ts_param = plugin_ts.parameters.get(name="plugininstances")
        StrParameter.objects.create(
            plugin_inst=ts_node, plugin_param=ts_param, value=str(ds_node.id)
        )

        # PipelineSerializer.create expects 'plugin_inst_id' to be the resolved
        # instance: validate_plugin_inst_id returns the object, not the id. So this
        # test drives create() directly with the resolved object.
        ser = PipelineSerializer(data={"name": "PipelineFromInst"})
        # bypass validate (which requires plugin_tree or plugin_inst_id in data)
        validated_data = {
            "name": "PipelineFromInst",
            "owner": owner,
            "plugin_inst_id": fs_root,
        }
        pipeline = ser.create(validated_data)

        self.assertEqual(pipeline.plugin_pipings.count(), 3)
        titles = set(pipeline.plugin_pipings.values_list("title", flat=True))
        self.assertEqual(titles, {"fs_root", "ds_node", "ts_node"})

        # the ts piping's 'plugininstances' default must be rewritten from the
        # original instance id to the corresponding piping id
        ts_pip = pipeline.plugin_pipings.get(title="ts_node")
        ds_pip = pipeline.plugin_pipings.get(title="ds_node")
        ts_default = ts_pip.string_param.get(plugin_param__name="plugininstances")
        self.assertEqual(ts_default.value, str(ds_pip.id))

    def test_validate_drops_locked_when_pipeline_already_unlocked(self):
        """Test that validate drops 'locked' on the update of an unlocked pipeline.

        This is the update branch of PipelineSerializer.validate. It strips a 'locked'
        field from data when the pipeline is already unlocked. An unlocked pipeline
        cannot be locked again.
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline.locked = False
        pipeline.save()
        ser = PipelineSerializer(pipeline)
        validated = ser.validate({"name": "NewName", "locked": True})
        self.assertNotIn("locked", validated)

    def test_validate_requires_name_on_create(self):
        """Test that validate raises ValidationError without 'name' on create."""
        ser = PipelineSerializer(data={})  # no instance bound
        with self.assertRaises(serializers.ValidationError):
            ser.validate({"plugin_tree": "[]"})

    def test_validate_plugin_inst_id_returns_ds_instance(self):
        """Test that validate_plugin_inst_id returns a 'ds' plugin instance as is."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        plugin_fs = Plugin.objects.get(meta__name=self.plugin_fs_name)
        owner = User.objects.get(username=self.username)
        # need an fs root for the feed/output_folder chain
        fs_inst = PluginInstance.objects.create(
            plugin=plugin_fs,
            owner=owner,
            title="fs_for_inst_id",
            compute_resource=self.compute_resource,
        )
        ds_inst = PluginInstance.objects.create(
            plugin=plugin_ds,
            owner=owner,
            title="ds_for_inst_id",
            previous=fs_inst,
            compute_resource=self.compute_resource,
        )
        ser = PipelineSerializer(data={})
        result = ser.validate_plugin_inst_id(ds_inst.id)
        self.assertEqual(result, ds_inst)

    def test_validate_does_not_require_name_on_update(self):
        """Test that validate does not require 'name' on update."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        ser = PipelineSerializer(pipeline)
        # should not raise: with an instance bound, data needs no 'name'
        validated = ser.validate({"authors": "someone"})
        self.assertEqual(validated, {"authors": "someone"})

    def test_validate_plugin_tree_raises_when_no_root(self):
        """Test that validate_plugin_tree refuses a tree with no root.

        Every node has a non-null previous title, and every previous reference is
        otherwise valid. It still raises ValidationError.
        """
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        # both nodes reference each other as previous, leaving the tree rootless
        tree = json.dumps(
            [
                {"plugin_id": plugin_ds.id, "title": "a", "previous": "b"},
                {"plugin_id": plugin_ds.id, "title": "b", "previous": "a"},
            ]
        )
        ser = PipelineSerializer(data={})
        with self.assertRaises(serializers.ValidationError):
            ser.validate_plugin_tree(tree)

    def test__validate_node_plugin_missing_previous_key_raises(self):
        """Test that _validate_node_plugin refuses a node without the 'previous' key."""
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        d = {"title": "a", "plugin_id": plugin_ds.id}  # no 'previous': malformed
        with self.assertRaises(serializers.ValidationError):
            PipelineSerializer._validate_node_plugin(d, {"a": 0}, False)

    def test__resolve_node_plugin_non_int_plugin_id_raises(self):
        """Test that _resolve_node_plugin refuses a plugin_id it cannot coerce."""
        with self.assertRaises(serializers.ValidationError):
            # a list: the generic-Exception path
            PipelineSerializer._resolve_node_plugin({"plugin_id": ["nope"]})

    def test__validate_ts_parent_titles_list_duplicate_raises(self):
        """Test that _validate_ts_parent_titles_list refuses repeated parent titles."""
        plugin_ts = Plugin.objects.get(meta__name=self.plugin_ts_name)
        with self.assertRaises(serializers.ValidationError):
            # 'a' is listed twice
            PipelineSerializer._validate_ts_parent_titles_list(
                plugin_ts, "a", {"a": 0, "b": 1}, "a,a"
            )

    def test_get_tree_creates_prev_node_lazily(self):
        """Test that get_tree creates a parent node when it meets a child first.

        This is a regression test. The parent (prev_ix) node must be created when
        get_tree iterates a child before the parent. That is a forward reference,
        where prev_ix > ix. It covers the 'else: tree[prev_ix] = _make_node' path.
        """
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)
        # tree_list ordering creates a forward reference: the node at ix=1
        # has previous=2, so when iter reaches ix=1, tree[2] is still None
        tree_list = [
            {
                "plugin_id": plugin_ds.id,
                "title": "root",
                "plugin_parameter_defaults": [],
                "previous": None,
            },
            {
                "plugin_id": plugin_ds.id,
                "title": "leaf",
                "plugin_parameter_defaults": [],
                "previous": 2,
            },
            {
                "plugin_id": plugin_ds.id,
                "title": "middle",
                "plugin_parameter_defaults": [],
                "previous": 0,
            },
        ]
        result = PipelineSerializer.get_tree(tree_list)
        self.assertEqual(result["root_index"], 0)
        self.assertEqual(result["tree"][0]["child_indices"], [2])
        # 'middle' (ix=2) was materialized via the lazy-create path while
        # processing 'leaf' (ix=1), then its child_indices was populated
        self.assertEqual(result["tree"][2]["child_indices"], [1])
        self.assertEqual(result["tree"][1]["child_indices"], [])

    def test__add_plugin_tree_to_pipeline_normalizes_string_resource_limits(self):
        """Test that _add_plugin_tree_to_pipeline converts string resource limits.

        This is a regression test. A tree node can carry cpu_limit and memory_limit
        as Kubernetes-style strings, as on the YAML/JSON pipeline source path. The
        created PluginPiping must save them as the equal integer values. It must not
        crash in CPUField.get_prep_value with int('NNNm').
        """
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        pipeline_serializer = PipelineSerializer(pipeline)
        plugin_ds = Plugin.objects.get(meta__name=self.plugin_ds_name)

        tree_dict = {
            "root_index": 0,
            "tree": [
                {
                    "plugin_id": plugin_ds.id,
                    "title": "root",
                    "plugin_parameter_defaults": [],
                    "child_indices": [1],
                    "cpu_limit": "2500m",
                    "memory_limit": "2Gi",
                    "number_of_workers": 3,
                    "gpu_limit": 1,
                },
                {
                    "plugin_id": plugin_ds.id,
                    "title": "child",
                    "plugin_parameter_defaults": [],
                    "child_indices": [],
                },
            ],
        }

        pipeline_serializer._add_plugin_tree_to_pipeline(pipeline, tree_dict)

        root = pipeline.plugin_pipings.get(title="root")
        self.assertEqual(int(root.cpu_limit), 2500)
        self.assertEqual(int(root.memory_limit), 2048)
        self.assertEqual(root.number_of_workers, 3)
        self.assertEqual(root.gpu_limit, 1)


class PipelineSourceFileSerializerTests(SerializerTests):
    def setUp(self):
        super(PipelineSourceFileSerializerTests, self).setUp()
        self.yaml_pipeline_str = """
        name: TestPipeline
        locked: false
        plugin_tree:
        - title: simpledsapp1
          plugin: simpledsapp v0.1
          previous: ~
        - title: simpledsapp2
          plugin: simpledsapp v0.1
          previous: simpledsapp1
        - title: join
          plugin: ts_copy v0.1
          previous: simpledsapp1
          plugin_parameter_defaults:
            plugininstances: simpledsapp1,simpledsapp2
        """
        self.json_pipeline_str = (
            '{"name": "TestPipeline", "locked": false,'
            '"plugin_tree": ['
            '{"title": "simpledsapp1",'
            '"plugin_name": "simpledsapp", '
            '"plugin_version": "0.1","previous": null},'
            '{"title": "simpledsapp2",'
            '"plugin_name": "simpledsapp",'
            '"plugin_version": "0.1","previous": "simpledsapp1"},'
            '{"title": "join",'
            '"plugin_name": "ts_copy",'
            '"plugin_version": "0.1","previous": "simpledsapp1",'
            '"plugin_parameter_defaults": ['
            '{"name": "plugininstances",'
            '"default": "simpledsapp1,simpledsapp2"}]}]}'
        )

    def test_validate_fname(self):
        """Test that validate_fname refuses a name of only commas and white spaces."""
        pipeline_file_serializer = PipelineSourceFileSerializer()
        fname = mock.Mock()
        fname.name = "User/path/, ,"

        with self.assertRaises(serializers.ValidationError):
            pipeline_file_serializer.validate_fname(fname)

    def test_read_yaml_pipeline_representation(self):
        """Test that read_yaml_pipeline_representation reads an uploaded yaml file."""
        pipeline_repr = yaml.safe_load(self.yaml_pipeline_str)
        with io.BytesIO(self.yaml_pipeline_str.encode()) as f:
            self.assertEqual(
                PipelineSourceFileSerializer.read_yaml_pipeline_representation(f),
                pipeline_repr,
            )

    def test_read_yaml_pipeline_representation_raises_validation_error_if_invalid_yaml_file(
        self,
    ):
        """Test that read_yaml_pipeline_representation refuses an invalid yaml file."""
        pipeline_str = """
        name: TestPipeline
        locked: false
        plugin_tree:
        - title: simpledsapp1
          plugin: simpledsapp v0.1
          previous: ~
          - title: simpledsapp2
          plugin: simpledsapp v0.1
          previous: simpledsapp1
        """
        with self.assertRaises(serializers.ValidationError):
            with io.BytesIO(pipeline_str.encode()) as f:
                PipelineSourceFileSerializer.read_yaml_pipeline_representation(f)

    def test_read_json_pipeline_representation(self):
        """Test that read_json_pipeline_representation reads an uploaded json file."""
        pipeline_repr = json.loads(self.json_pipeline_str)
        with io.BytesIO(self.json_pipeline_str.encode()) as f:
            self.assertEqual(
                PipelineSourceFileSerializer.read_json_pipeline_representation(f),
                pipeline_repr,
            )

    def test_read_json_pipeline_representation_raises_validation_error_if_invalid_json_file(
        self,
    ):
        """Test that read_json_pipeline_representation refuses an invalid json file."""
        pipeline_str = (
            '{"name": "TestPipeline", "locked": false,'
            '"plugin_tree": ['
            '{"title": "simpledsapp1",'
            '"plugin_name": "simpledsapp", '
            '"plugin_version": "0.1","previous": null},'
            '{"title": "simpledsapp2",'
            '"plugin_name": "simpledsapp",'
            '"plugin_version": "0.1","previous": "simpledsapp1"}}'
        )
        with self.assertRaises(serializers.ValidationError):
            with io.BytesIO(pipeline_str.encode()) as f:
                PipelineSourceFileSerializer.read_json_pipeline_representation(f)

    def test_get_yaml_pipeline_canonical_representation(self):
        """Test that get_yaml_pipeline_canonical_representation converts yaml.

        It returns the canonical JSON pipeline representation of the yaml
        representation.
        """
        pipeline_repr = yaml.safe_load(self.yaml_pipeline_str)
        canonical_repr = {
            "name": "TestPipeline",
            "locked": False,
            "plugin_tree": '[{"title": "simpledsapp1", "plugin_name": "simpledsapp", "plugin_version": "0.1", "previous": null}, '
            '{"title": "simpledsapp2", "plugin_name": "simpledsapp", "plugin_version": "0.1", "previous": "simpledsapp1"}, '
            '{"title": "join", "plugin_name": "ts_copy", "plugin_version": "0.1", "previous": "simpledsapp1", '
            '"plugin_parameter_defaults": [{"name": "plugininstances", "default": "simpledsapp1,simpledsapp2"}]}]',
        }
        self.assertEqual(
            PipelineSourceFileSerializer.get_yaml_pipeline_canonical_representation(
                pipeline_repr
            ),
            canonical_repr,
        )

    def test_get_yaml_pipeline_canonical_representation_raises_validation_error_if_missing_node_plugin(
        self,
    ):
        """Test that get_yaml_pipeline_canonical_representation needs a node's plugin.

        It raises ValidationError when a node is missing its plugin.
        """
        pipeline_str = """
        name: TestPipeline
        locked: false
        plugin_tree:
        - title: simpledsapp1
          previous: ~
        """
        pipeline_repr = yaml.safe_load(pipeline_str)
        with self.assertRaises(serializers.ValidationError):
            PipelineSourceFileSerializer.get_yaml_pipeline_canonical_representation(
                pipeline_repr
            )

    def test_get_yaml_pipeline_canonical_representation_raises_validation_error_if_missing_plugin_name_or_version(
        self,
    ):
        """Test that get_yaml_pipeline_canonical_representation needs a full plugin.

        It raises ValidationError when a node is missing its plugin name or version.
        """
        pipeline_str = """
        name: TestPipeline
        locked: false
        plugin_tree:
        - title: simpledsapp1
          plugin: simpledsapp 
          previous: ~
        """
        pipeline_repr = yaml.safe_load(pipeline_str)
        with self.assertRaises(serializers.ValidationError):
            PipelineSourceFileSerializer.get_yaml_pipeline_canonical_representation(
                pipeline_repr
            )

    def test__parse_plugin_name_and_version(self):
        """Test that _parse_plugin_name_and_version splits '<name> v<version>'."""
        # the YAML 'plugin' string gives a (name, version) tuple
        name, version = PipelineSourceFileSerializer._parse_plugin_name_and_version(
            "simpledsapp v0.1"
        )
        self.assertEqual(name, "simpledsapp")
        self.assertEqual(version, "0.1")

    def test__parse_plugin_name_and_version_missing_version_raises(self):
        """Test that _parse_plugin_name_and_version needs a version in the string."""
        with self.assertRaises(serializers.ValidationError):
            # only one whitespace-separated token
            PipelineSourceFileSerializer._parse_plugin_name_and_version("simpledsapp")

    def test__convert_plugin_parameter_defaults(self):
        """Test that _convert_plugin_parameter_defaults converts a defaults mapping.

        A {name: default} mapping becomes the canonical list of {'name', 'default'}
        entries.
        """
        result = PipelineSourceFileSerializer._convert_plugin_parameter_defaults(
            {"a": 1, "b": "two"}
        )
        self.assertIn({"name": "a", "default": 1}, result)
        self.assertIn({"name": "b", "default": "two"}, result)
        self.assertEqual(len(result), 2)

    def test__convert_plugin_parameter_defaults_empty(self):
        """Test that _convert_plugin_parameter_defaults turns {} into an empty list."""
        self.assertEqual(
            PipelineSourceFileSerializer._convert_plugin_parameter_defaults({}), []
        )

    def test__build_canonical_yaml_node_full(self):
        """Test that _build_canonical_yaml_node makes the expected canonical node dict.

        The dict includes resource overrides and plugin_parameter_defaults.
        """
        node = {
            "title": "simpledsapp1",
            "plugin": "simpledsapp v0.1",
            "previous": None,
            "cpu_limit": "2500m",
            "memory_limit": "512Mi",
            "number_of_workers": 2,
            "gpu_limit": 1,
            "plugin_parameter_defaults": {"dummyInt": 7},
        }
        canonical = PipelineSourceFileSerializer._build_canonical_yaml_node(node)
        self.assertEqual(canonical["title"], "simpledsapp1")
        self.assertEqual(canonical["plugin_name"], "simpledsapp")
        self.assertEqual(canonical["plugin_version"], "0.1")
        self.assertIsNone(canonical["previous"])
        self.assertEqual(canonical["cpu_limit"], "2500m")
        self.assertEqual(canonical["memory_limit"], "512Mi")
        self.assertEqual(canonical["number_of_workers"], 2)
        self.assertEqual(canonical["gpu_limit"], 1)
        self.assertEqual(
            canonical["plugin_parameter_defaults"], [{"name": "dummyInt", "default": 7}]
        )

    def test__build_canonical_yaml_node_omits_absent_resource_fields(self):
        """Test that _build_canonical_yaml_node omits absent resources and defaults.

        It omits the resource keys that the source node lacks. It omits
        plugin_parameter_defaults when empty.
        """
        node = {"title": "simpledsapp1", "plugin": "simpledsapp v0.1", "previous": None}
        canonical = PipelineSourceFileSerializer._build_canonical_yaml_node(node)
        for f in (
            "cpu_limit",
            "memory_limit",
            "number_of_workers",
            "gpu_limit",
            "plugin_parameter_defaults",
        ):
            self.assertNotIn(f, canonical)

    def test__build_canonical_yaml_node_missing_plugin_raises(self):
        """Test that _build_canonical_yaml_node refuses a node without 'plugin'."""
        with self.assertRaises(serializers.ValidationError):
            PipelineSourceFileSerializer._build_canonical_yaml_node(
                {"title": "simpledsapp1", "previous": None}
            )

    def test__get_json_pipeline_canonical_representation(self):
        """Test that get_json_pipeline_canonical_representation converts json.

        It returns the canonical JSON pipeline representation of the json
        representation.
        """
        pipeline_repr = json.loads(self.json_pipeline_str)
        canonical_repr = {
            "name": "TestPipeline",
            "locked": False,
            "plugin_tree": '[{"title": "simpledsapp1", "plugin_name": "simpledsapp", "plugin_version": "0.1", "previous": null}, '
            '{"title": "simpledsapp2", "plugin_name": "simpledsapp", "plugin_version": "0.1", "previous": "simpledsapp1"}, '
            '{"title": "join", "plugin_name": "ts_copy", "plugin_version": "0.1", "previous": "simpledsapp1", '
            '"plugin_parameter_defaults": [{"name": "plugininstances", "default": "simpledsapp1,simpledsapp2"}]}]',
        }
        self.assertEqual(
            PipelineSourceFileSerializer.get_json_pipeline_canonical_representation(
                pipeline_repr
            ),
            canonical_repr,
        )

    def test_validate_type_accepts_supported_values(self):
        """Test that validate_type lowercases 'yaml', 'YAML', 'json' and 'JSON'."""
        ser = PipelineSourceFileSerializer()
        for v in ("yaml", "YAML", "json", "JSON"):
            self.assertIn(ser.validate_type(v), ("yaml", "json"))
        self.assertEqual(ser.validate_type("YAML"), "yaml")
        self.assertEqual(ser.validate_type("JSON"), "json")

    def test_validate_type_rejects_unsupported_value(self):
        """Test that validate_type refuses all but 'yaml' and 'json', in any case."""
        ser = PipelineSourceFileSerializer()
        with self.assertRaises(serializers.ValidationError):
            ser.validate_type("xml")

    def test_validate_dispatches_to_yaml(self):
        """Test that the top-level validate parses a YAML pipeline file.

        It stores the canonical pipeline representation under 'pipeline'.
        """
        ser = PipelineSourceFileSerializer()
        with io.BytesIO(self.yaml_pipeline_str.encode()) as f:
            f.name = "test_validate.yaml"
            data = ser.validate({"fname": f, "type": "yaml"})
        self.assertIn("pipeline", data)
        self.assertEqual(data["pipeline"]["name"], "TestPipeline")
        # plugin_tree must be a JSON-serialized list of canonical nodes
        plugin_tree = json.loads(data["pipeline"]["plugin_tree"])
        self.assertEqual(plugin_tree[0]["plugin_name"], "simpledsapp")

    def test_validate_dispatches_to_json(self):
        """Test that the top-level validate parses a JSON pipeline file.

        It stores the canonical pipeline representation under 'pipeline'.
        """
        ser = PipelineSourceFileSerializer()
        with io.BytesIO(self.json_pipeline_str.encode()) as f:
            f.name = "test_validate.json"
            data = ser.validate({"fname": f, "type": "json"})
        self.assertIn("pipeline", data)
        self.assertEqual(data["pipeline"]["name"], "TestPipeline")

    def _make_validated_data(self, filename, source_basename=None):
        """Return a PipelineSourceFileSerializer and the validated_data of its create.

        The dict holds a fresh ContentFile so that the storage upload can succeed.
        """
        chris_user, _ = User.objects.get_or_create(username="chris")
        uploader = User.objects.get(username=self.username)
        ser = PipelineSourceFileSerializer()
        with io.BytesIO(self.yaml_pipeline_str.encode()) as f:
            f.name = source_basename or filename
            validated = ser.validate({"fname": f, "type": "yaml"})
        f = ContentFile(self.yaml_pipeline_str.encode())
        f.name = source_basename or filename
        return ser, {
            "fname": f,
            "owner": chris_user,
            "uploader": uploader,
            "type": "yaml",
            "pipeline": validated["pipeline"],
        }

    def _purge_storage_path(self, storage_path):
        """Delete a storage object if it is there, ignoring any error.

        The transaction's rollback removes the DB row but not the file. This keeps
        the file from being left behind for the next run.
        """
        from core.storage import connect_storage

        try:
            mgr = connect_storage(settings)
            if mgr.obj_exists(storage_path):
                mgr.delete_obj(storage_path)
        except Exception:
            pass

    def test_create_persists_pipeline_and_source_file(self):
        """Test that PipelineSourceFileSerializer.create saves a pipeline and its file.

        It creates the Pipeline, the PipelineSourceFile in the PIPELINES space, and
        the PipelineSourceFileMeta that links them. The uploader owns the Pipeline.
        The source file's parent folder is the PIPELINES/<username> sub-folder. The
        chris superuser owns that folder, which is granted public access.
        """
        # Use a per-test storage path, cleaned up first. On leftovers of prior runs,
        # Django's storage backend would append a uniqueness suffix. File operations
        # are outside the test DB transaction.
        target_path = f"PIPELINES/{self.username}/create_persists_test.yaml"
        self._purge_storage_path(target_path)
        ser, validated_data = self._make_validated_data("create_persists_test.yaml")
        try:
            source_file = ser.create(validated_data)
            self.assertEqual(source_file.fname.name, target_path)
            self.assertTrue(source_file.public)
            uploader = User.objects.get(username=self.username)
            pipeline = Pipeline.objects.get(name="TestPipeline")
            self.assertEqual(pipeline.owner, uploader)
            self.assertEqual(source_file.meta.pipeline, pipeline)
            self.assertEqual(source_file.meta.uploader, uploader)
            self.assertEqual(source_file.meta.type, "yaml")
        finally:
            self._purge_storage_path(target_path)

    def test_create_strips_commas_from_filename(self):
        """Test that PipelineSourceFileSerializer.create strips commas from the name.

        It strips them from the uploaded file's basename before it composes the
        storage path. Commas are reserved in ChRIS path syntax.
        """
        target_path = f"PIPELINES/{self.username}/withcommastest.yaml"
        self._purge_storage_path(target_path)
        ser, validated_data = self._make_validated_data(
            "withcommastest.yaml", source_basename="with,commas,test.yaml"
        )
        try:
            source_file = ser.create(validated_data)
            self.assertEqual(source_file.fname.name, target_path)
        finally:
            self._purge_storage_path(target_path)


class PluginPipingSerializerTests(SerializerTests):
    # A value out of range is not within the limits of the piping's plugin. On
    # create, the serializer context supplies the plugin; on update, the instance.
    def setUp(self):
        super(PluginPipingSerializerTests, self).setUp()
        self.plugin = Plugin.objects.get(meta__name=self.plugin_ds_name)

    def _make_create_serializer(self):
        """Return a PluginPipingSerializer for a create."""
        # as PipelineSerializer.validate_plugin_tree invokes it: no instance, and
        # the plugin supplied via the context
        return PluginPipingSerializer(data={}, context={"plugin": self.plugin})

    def _make_update_serializer(self):
        """Return a PluginPipingSerializer for an update."""
        pipeline = Pipeline.objects.get(name=self.pipeline_name)
        piping, _ = PluginPiping.objects.get_or_create(
            title="existing-piping", pipeline=pipeline, plugin=self.plugin
        )
        # as a PUT to PluginPipingDetail: bound to an existing PluginPiping whose
        # plugin attribute is the test plugin
        return PluginPipingSerializer(instance=piping, data={}, partial=True)

    def test_validate_gpu_limit_out_of_range_on_create(self):
        """Test that validate_gpu_limit refuses a value out of range on create."""
        s = self._make_create_serializer()
        with self.assertRaises(serializers.ValidationError):
            s.validate_gpu_limit(self.plugin.min_gpu_limit - 1)
        with self.assertRaises(serializers.ValidationError):
            s.validate_gpu_limit(self.plugin.max_gpu_limit + 1)

    def test_validate_gpu_limit_out_of_range_on_update(self):
        """Test that validate_gpu_limit refuses a value out of range on update."""
        s = self._make_update_serializer()
        with self.assertRaises(serializers.ValidationError):
            s.validate_gpu_limit(self.plugin.min_gpu_limit - 1)
        with self.assertRaises(serializers.ValidationError):
            s.validate_gpu_limit(self.plugin.max_gpu_limit + 1)

    def test_validate_gpu_limit_none_does_not_raise_on_create(self):
        """Test that validate_gpu_limit does not raise for None on create."""
        self.assertIsNone(self._make_create_serializer().validate_gpu_limit(None))

    def test_validate_gpu_limit_none_does_not_raise_on_update(self):
        """Test that validate_gpu_limit does not raise for None on update."""
        self.assertIsNone(self._make_update_serializer().validate_gpu_limit(None))

    def test_validate_number_of_workers_out_of_range_on_create(self):
        """Test that validate_number_of_workers refuses a bad value on create."""
        s = self._make_create_serializer()
        with self.assertRaises(serializers.ValidationError):
            s.validate_number_of_workers(self.plugin.min_number_of_workers - 1)
        with self.assertRaises(serializers.ValidationError):
            s.validate_number_of_workers(self.plugin.max_number_of_workers + 1)

    def test_validate_number_of_workers_out_of_range_on_update(self):
        """Test that validate_number_of_workers refuses a bad value on update."""
        s = self._make_update_serializer()
        with self.assertRaises(serializers.ValidationError):
            s.validate_number_of_workers(self.plugin.min_number_of_workers - 1)
        with self.assertRaises(serializers.ValidationError):
            s.validate_number_of_workers(self.plugin.max_number_of_workers + 1)

    def test_validate_number_of_workers_none_does_not_raise_on_create(self):
        """Test that validate_number_of_workers does not raise for None on create."""
        self.assertIsNone(
            self._make_create_serializer().validate_number_of_workers(None)
        )

    def test_validate_number_of_workers_none_does_not_raise_on_update(self):
        """Test that validate_number_of_workers does not raise for None on update."""
        self.assertIsNone(
            self._make_update_serializer().validate_number_of_workers(None)
        )

    def test_validate_cpu_limit_out_of_range_on_create(self):
        """Test that validate_cpu_limit refuses a value out of range on create."""
        s = self._make_create_serializer()
        with self.assertRaises(serializers.ValidationError):
            s.validate_cpu_limit(self.plugin.min_cpu_limit - 1)
        with self.assertRaises(serializers.ValidationError):
            s.validate_cpu_limit(self.plugin.max_cpu_limit + 1)

    def test_validate_cpu_limit_out_of_range_on_update(self):
        """Test that validate_cpu_limit refuses a value out of range on update."""
        s = self._make_update_serializer()
        with self.assertRaises(serializers.ValidationError):
            s.validate_cpu_limit(self.plugin.min_cpu_limit - 1)
        with self.assertRaises(serializers.ValidationError):
            s.validate_cpu_limit(self.plugin.max_cpu_limit + 1)

    def test_validate_cpu_limit_none_does_not_raise_on_create(self):
        """Test that validate_cpu_limit does not raise for None on create."""
        self.assertIsNone(self._make_create_serializer().validate_cpu_limit(None))

    def test_validate_cpu_limit_none_does_not_raise_on_update(self):
        """Test that validate_cpu_limit does not raise for None on update."""
        self.assertIsNone(self._make_update_serializer().validate_cpu_limit(None))

    def test_validate_memory_limit_out_of_range_on_create(self):
        """Test that validate_memory_limit refuses a value out of range on create."""
        s = self._make_create_serializer()
        with self.assertRaises(serializers.ValidationError):
            s.validate_memory_limit(self.plugin.min_memory_limit - 1)
        with self.assertRaises(serializers.ValidationError):
            s.validate_memory_limit(self.plugin.max_memory_limit + 1)

    def test_validate_memory_limit_out_of_range_on_update(self):
        """Test that validate_memory_limit refuses a value out of range on update."""
        s = self._make_update_serializer()
        with self.assertRaises(serializers.ValidationError):
            s.validate_memory_limit(self.plugin.min_memory_limit - 1)
        with self.assertRaises(serializers.ValidationError):
            s.validate_memory_limit(self.plugin.max_memory_limit + 1)

    def test_validate_memory_limit_none_does_not_raise_on_create(self):
        """Test that validate_memory_limit does not raise for None on create."""
        self.assertIsNone(self._make_create_serializer().validate_memory_limit(None))

    def test_validate_memory_limit_none_does_not_raise_on_update(self):
        """Test that validate_memory_limit does not raise for None on update."""
        self.assertIsNone(self._make_update_serializer().validate_memory_limit(None))

    def test_title_is_writable_on_create(self):
        """Test that the title field is writable when no instance is bound."""
        # a create: PipelineSerializer.validate_plugin_tree can validate the title
        s = PluginPipingSerializer(
            data={"title": "a-title"}, context={"plugin": self.plugin}
        )
        self.assertFalse(s.fields["title"].read_only)

    def test_title_is_read_only_on_update(self):
        """Test that the title field is forced read-only when an instance is bound."""
        # an update: a PUT to PluginPipingDetail can never rename the piping
        s = self._make_update_serializer()
        self.assertTrue(s.fields["title"].read_only)
