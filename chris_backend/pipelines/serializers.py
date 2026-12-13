from __future__ import annotations

import os
import json
from collections import deque
from typing import TYPE_CHECKING, Any, override

import yaml

from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone
from rest_framework import serializers
from rest_framework.reverse import reverse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field

from core.graph import Graph
from core.models import ChrisFolder
from core.serializers import ChrisFileSerializer
from collectionjson.fields import ItemLinkField
from plugins.enums import TYPES
from plugins.fields import CPUInt, MemoryInt
from plugins.models import Plugin
from plugins.serializers import DEFAULT_PARAMETER_SERIALIZERS
from plugininstances.models import PluginInstance

from .models import Pipeline, PluginPiping, PipelineSourceFile, PipelineSourceFileMeta
from .models import DefaultPipingParameter
from .models import DefaultPipingFloatParameter, DefaultPipingIntParameter
from .models import DefaultPipingBoolParameter, DefaultPipingStrParameter

if TYPE_CHECKING:
    from plugins.models import PluginParameter


class PluginPipingSerializer(serializers.HyperlinkedModelSerializer):
    previous_id = serializers.ReadOnlyField(source="previous.id", allow_null=True)
    plugin_id = serializers.ReadOnlyField(source="plugin.id")
    plugin_name = serializers.ReadOnlyField(source="plugin.meta.name")
    plugin_version = serializers.ReadOnlyField(source="plugin.version")
    pipeline_id = serializers.ReadOnlyField(source="pipeline.id")
    previous: serializers.HyperlinkedRelatedField[PluginPiping] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginpiping-detail", read_only=True
        )
    )
    plugin: serializers.HyperlinkedRelatedField[Plugin] = (
        serializers.HyperlinkedRelatedField(view_name="plugin-detail", read_only=True)
    )
    pipeline: serializers.HyperlinkedRelatedField[Pipeline] = (
        serializers.HyperlinkedRelatedField(view_name="pipeline-detail", read_only=True)
    )

    class Meta:
        model = PluginPiping
        fields = (
            "url",
            "id",
            "previous_id",
            "title",
            "plugin_id",
            "plugin_name",
            "plugin_version",
            "pipeline_id",
            "cpu_limit",
            "memory_limit",
            "number_of_workers",
            "gpu_limit",
            "previous",
            "plugin",
            "pipeline",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if self.instance is not None:  # on update
            self.fields["title"].read_only = True

    def _get_plugin(self):
        """Return the Plugin of this piping."""
        if self.instance is not None:  # on update
            return self.instance.plugin
        # Without an instance the caller passes the plugin in the context, as
        # PipelineSerializer and WorkflowSerializer do when they validate overrides.
        return self.context["plugin"]

    def validate_gpu_limit(self, gpu_limit):
        """Check that the GPU limit is within the plugin's range."""
        plugin = self._get_plugin()
        self.validate_value_within_interval(
            gpu_limit, plugin.min_gpu_limit, plugin.max_gpu_limit
        )
        return gpu_limit

    def validate_number_of_workers(self, number_of_workers):
        """Check that the number of workers is within the plugin's range."""
        plugin = self._get_plugin()
        self.validate_value_within_interval(
            number_of_workers,
            plugin.min_number_of_workers,
            plugin.max_number_of_workers,
        )
        return number_of_workers

    def validate_cpu_limit(self, cpu_limit):
        """Check that the CPU limit is within the plugin's range."""
        plugin = self._get_plugin()
        self.validate_value_within_interval(
            cpu_limit, plugin.min_cpu_limit, plugin.max_cpu_limit
        )
        return cpu_limit

    def validate_memory_limit(self, memory_limit):
        """Check that the memory limit is within the plugin's range."""
        plugin = self._get_plugin()
        self.validate_value_within_interval(
            memory_limit, plugin.min_memory_limit, plugin.max_memory_limit
        )
        return memory_limit

    @staticmethod
    def validate_value_within_interval(val, min_val, max_val):
        if val is None:
            return
        if val < min_val or val > max_val:
            raise serializers.ValidationError(["This field value is out of range."])


class PipelineSerializer(serializers.HyperlinkedModelSerializer):
    plugin_tree = serializers.JSONField(write_only=True, required=False)
    plugin_inst_id = serializers.IntegerField(
        min_value=1, write_only=True, required=False
    )
    name = serializers.CharField(required=False)
    owner_username = serializers.ReadOnlyField(source="owner.username", allow_null=True)
    plugins = serializers.HyperlinkedIdentityField(view_name="pipeline-plugin-list")
    plugin_pipings = serializers.HyperlinkedIdentityField(
        view_name="pipeline-pluginpiping-list"
    )
    default_parameters = serializers.HyperlinkedIdentityField(
        view_name="pipeline-defaultparameter-list"
    )
    workflows = serializers.HyperlinkedIdentityField(view_name="workflow-list")
    json_repr = serializers.HyperlinkedIdentityField(
        view_name="pipeline-customjson-detail"
    )

    class Meta:
        model = Pipeline
        fields = (
            "url",
            "id",
            "name",
            "locked",
            "authors",
            "category",
            "description",
            "plugin_tree",
            "plugin_inst_id",
            "owner_username",
            "creation_date",
            "modification_date",
            "plugins",
            "plugin_pipings",
            "default_parameters",
            "workflows",
            "json_repr",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if self.instance is not None:  # on update
            self.fields["plugin_tree"].read_only = True
            self.fields["plugin_inst_id"].read_only = True

    @override
    def create(self, validated_data):
        """Create the pipeline and associate a tree of plugins with it.

        The tree comes either from an existing plugin instance or from a passed tree.
        """
        tree_dict = validated_data.pop("plugin_tree", None)
        root_plg_inst = validated_data.pop("plugin_inst_id", None)

        pipeline = super(PipelineSerializer, self).create(validated_data)

        if not tree_dict:
            tree_dict = PipelineSerializer._build_tree_dict_from_instance(root_plg_inst)

        PipelineSerializer._add_plugin_tree_to_pipeline(pipeline, tree_dict)
        return pipeline

    @staticmethod
    def _build_tree_dict_from_instance(root_plg_inst):
        """Return the canonical tree dict of the plugin instances under a root."""
        # first tree traversal
        tree_dict, inst_id_to_ix = PipelineSerializer._collect_tree_from_instance(
            root_plg_inst
        )

        # second tree traversal
        PipelineSerializer._resolve_instance_tree_ts_indices(tree_dict, inst_id_to_ix)
        # _add_plugin_tree_to_pipeline takes this (root_index, tree[]) shape
        return tree_dict

    @staticmethod
    def _collect_tree_from_instance(root_plg_inst):
        """Walk the plugin instance tree into a tree list and an id-to-index map.

        The tree list keeps the Plugin objects in 'plugin_id' for the second pass. The
        map is from instance id to tree index. Raise ValidationError if any two visited
        instances share the same title.
        """
        tree_dict: dict[str, Any] = {"root_index": 0, "tree": []}
        curr_ix = 0
        queue = [root_plg_inst]
        inst_id_to_ix = {}
        titles = set()

        while len(queue) > 0:
            visited_instance = queue.pop()

            if visited_instance.title in titles:  # avoid duplicated titles
                raise serializers.ValidationError(
                    {
                        "non_field_errors": [
                            "The tree of plugin instances contain "
                            "duplicated (perhaps empty) titles"
                        ]
                    }
                )

            titles.add(visited_instance.title)
            inst_id_to_ix[visited_instance.id] = curr_ix
            child_instances = list(visited_instance.next.all())
            queue.extend(child_instances)

            lower_ix = curr_ix + 1
            upper_ix = lower_ix + len(child_instances)
            child_indices = list(range(lower_ix, upper_ix))

            tree_dict["tree"].append(
                PipelineSerializer._instance_to_tree_node(
                    visited_instance, child_indices
                )
            )
            curr_ix = upper_ix - 1

        return tree_dict, inst_id_to_ix

    @staticmethod
    def _instance_to_tree_node(visited_instance, child_indices):
        """Return the canonical tree node dict of a visited PluginInstance.

        Its 'plugin_id' is left as the Plugin object for the ts-resolution pass.
        _resolve_instance_tree_ts_indices flattens it to the integer pk.
        """
        # parameter defaults assigned from the plugin instance's parameter values
        defaults = [
            {"name": p_inst.plugin_param.name, "default": p_inst.value}
            for p_inst in visited_instance.get_parameter_instances()
        ]

        return {
            "plugin_id": visited_instance.plugin,
            "title": visited_instance.title,
            "cpu_limit": visited_instance.cpu_limit,
            "memory_limit": visited_instance.memory_limit,
            "number_of_workers": visited_instance.number_of_workers,
            "gpu_limit": visited_instance.gpu_limit,
            "plugin_parameter_defaults": defaults,
            "child_indices": child_indices,
        }

    @staticmethod
    def _resolve_instance_tree_ts_indices(tree_dict, inst_id_to_ix):
        """Rewrite instance ids into tree indices for the 'ts' plugins of a tree.

        The 'plugininstances' default of any 'ts' plugin goes from comma-separated
        instance ids to comma-separated tree indices. Also flatten 'plugin_id' from
        the Plugin object to its primary key.
        """
        root_ix = tree_dict["root_index"]
        tree = tree_dict["tree"]
        queue: deque[int] = deque()
        queue.append(root_ix)

        while len(queue):
            curr_ix = queue.popleft()
            curr_node = tree[curr_ix]
            queue.extend(curr_node["child_indices"])

            for d in curr_node["plugin_parameter_defaults"]:
                name = d["name"]
                default = d["default"]
                plg = curr_node["plugin_id"]

                if name == "plugininstances" and plg.meta.type == "ts":
                    parent_ixs = [
                        str(inst_id_to_ix[int(s)]) for s in default.split(",")
                    ]
                    d["default"] = ",".join(parent_ixs)
                    break

            tree[curr_ix]["plugin_id"] = curr_node["plugin_id"].id

    @override
    def update(self, instance, validated_data):
        """Set the modification date to now, then update the pipeline."""
        validated_data.update({"modification_date": timezone.now()})
        return super(PipelineSerializer, self).update(instance, validated_data)

    @override
    def validate(self, data):
        """Check that data has the required fields when creating a new pipeline.

        Also delete the 'locked' parameter if the pipeline is not locked.
        """
        if self.instance:
            if not self.instance.locked and "locked" in data:
                # this pipeline was made available to the public so it cannot be locked
                del data["locked"]
        else:
            if "name" not in data:
                raise serializers.ValidationError({"name": ["This field is required."]})

            if "plugin_tree" not in data and "plugin_inst_id" not in data:
                raise serializers.ValidationError(
                    {
                        "non_field_errors": [
                            "At least one of the fields 'plugin_tree' "
                            "or 'plugin_inst_id' must be provided."
                        ]
                    }
                )
        return data

    def validate_name(self, name):
        """Refuse the name of a pipeline already in the DB."""
        try:
            Pipeline.objects.get(name=name)
        except ObjectDoesNotExist:
            pass
        else:
            msg = f"Pipeline with name {name} already exists."
            raise serializers.ValidationError([msg])
        return name

    def validate_plugin_inst_id(self, plugin_inst_id):
        """Return the plugin instance of the id, refusing a missing or non-'ds' one."""
        try:
            plg_inst = PluginInstance.objects.get(pk=plugin_inst_id)
        except ObjectDoesNotExist:
            raise serializers.ValidationError(
                ["Couldn't find any plugin instance with id %s." % plugin_inst_id]
            )

        plg = plg_inst.plugin
        if plg.meta.type != "ds":
            raise serializers.ValidationError(
                [
                    f"Plugin instance of {plg.meta.name} which is of type {plg.meta.type} "
                    f"and therefore can not be used as the root of a new pipeline."
                ]
            )
        return plg_inst

    def validate_plugin_tree(self, plugin_tree):
        """Validate the JSON list of tree nodes and return its canonical tree dict.

        Each node holds a title unique within the tree and the title of its previous
        node. It also holds a plugin id, or a plugin name and a plugin version.
        """
        plugin_list = PipelineSerializer._parse_plugin_tree(plugin_tree)
        title_to_ix = PipelineSerializer._build_title_to_ix(plugin_list)

        plugin_is_ts_list = []
        found_root_node = False

        for d in plugin_list:
            plg, prev_title, found_root_node = PipelineSerializer._validate_node_plugin(
                d, title_to_ix, found_root_node
            )

            PipelineSerializer._validate_node_resources(plg, d)

            plugin_is_ts_list.append(plg.meta.type == "ts")

            PipelineSerializer._normalize_node_parameter_defaults(
                d, plg, prev_title, title_to_ix
            )

            d["previous"] = None if prev_title is None else title_to_ix[prev_title]

        if not found_root_node:
            raise serializers.ValidationError(["Couldn't find the root of the tree"])

        if True in plugin_is_ts_list:
            PipelineSerializer.validate_DAG(plugin_list, plugin_is_ts_list)

        return PipelineSerializer.get_tree(plugin_list)

    @staticmethod
    def _parse_plugin_tree(plugin_tree):
        """Parse the user-supplied plugin_tree and return its list of node dicts.

        The plugin_tree is a JSON string of that list. Raise ValidationError for
        invalid JSON, a non-list payload or an empty list.
        """
        try:
            plugin_list = list(json.loads(plugin_tree))
        except json.decoder.JSONDecodeError:
            # DRF's validate_<field> methods add the field name to the message
            raise serializers.ValidationError(["Invalid JSON string %s." % plugin_tree])
        except Exception:
            raise serializers.ValidationError(["Invalid tree list in %s" % plugin_tree])

        if len(plugin_list) == 0:
            raise serializers.ValidationError(
                ["Invalid empty list in %s" % plugin_tree]
            )
        return plugin_list

    @staticmethod
    def _build_title_to_ix(plugin_list):
        """Return the title-to-index map of the plugin tree list.

        Every node must have a unique title. Raise ValidationError on a missing or
        duplicated title.
        """
        title_to_ix = {}

        for ix, d in enumerate(plugin_list):
            title = d.get("title")

            if title is None:
                raise serializers.ValidationError(
                    ["All nodes in the pipeline must have a title"]
                )

            if title in title_to_ix:
                raise serializers.ValidationError(
                    ["Pipeline tree can not contain duplicated titles"]
                )

            title_to_ix[title] = ix
        return title_to_ix

    @staticmethod
    def _validate_node_plugin(d, title_to_ix, found_root_node):
        """Validate the `previous` and plugin fields of a single tree node.

        Return (plugin, prev_title, updated_found_root_node). Set d['plugin_id'] to the
        resolved Plugin's id when only plugin_name and plugin_version were provided.
        Raise ValidationError when:

        - the previous pointer is invalid
        - the plugin can't be found
        - the node is malformed
        - the resolved plugin is of type 'fs'
        """
        try:
            prev_title = d["previous"]
        except KeyError:
            raise serializers.ValidationError(
                [PipelineSerializer._malformed_node_error(d)]
            )

        found_root_node = PipelineSerializer._validate_previous_pointer(
            prev_title, title_to_ix, found_root_node
        )
        plg = PipelineSerializer._resolve_node_plugin(d)

        if plg.meta.type == "fs":
            raise serializers.ValidationError(
                [
                    "Plugin %s is of type 'fs' and therefore can not be used to "
                    "create a pipeline." % plg
                ]
            )
        return plg, prev_title, found_root_node

    @staticmethod
    def _validate_previous_pointer(prev_title, title_to_ix, found_root_node):
        """Check a tree node's `previous` value against title_to_ix.

        Return the found_root_node flag, which may be updated. Raise ValidationError
        when previous is None on a second root or names an unknown title.
        """
        if prev_title is None:
            if found_root_node:
                raise serializers.ValidationError(["Pipeline's tree is not connected!"])
            return True

        if prev_title not in title_to_ix:
            raise serializers.ValidationError(
                [f"Could not find any node with title {prev_title}"]
            )
        return found_root_node

    @staticmethod
    def _resolve_node_plugin(d):
        """Resolve and return the Plugin of a tree node.

        Use d['plugin_id'] directly when it is present. Otherwise plugin_name and
        plugin_version are required, and d['plugin_id'] is back-filled with the
        resolved Plugin's id. Raise ValidationError if the plugin can't be found or
        the node is malformed.
        """
        plg_name = plg_version = plg_id = None
        try:
            if "plugin_id" not in d:
                plg_name = d["plugin_name"]
                plg_version = d["plugin_version"]
                plg = Plugin.objects.get(meta__name=plg_name, version=plg_version)
                d["plugin_id"] = plg.id
            else:
                plg_id = int(d["plugin_id"])
                plg = Plugin.objects.get(pk=plg_id)
        except ObjectDoesNotExist:
            if "plugin_id" not in d:
                msg = [
                    "Couldn't find any plugin with name %s and version %s."
                    % (plg_name, plg_version)
                ]
            else:
                msg = ["Couldn't find any plugin with id %s." % plg_id]
            raise serializers.ValidationError(msg)
        except Exception:
            raise serializers.ValidationError(
                [PipelineSerializer._malformed_node_error(d)]
            )
        return plg

    @staticmethod
    def _malformed_node_error(d):
        """Return the shared error message of a malformed tree node."""
        # a node that misses required keys or has a non-coercible plugin_id
        return (
            f"Object {d} must be a JSON object with a previous (str or null) "
            "property and either plugin_id (int) or plugin_name (str) and  "
            "plugin_version (str) properties."
        )

    @staticmethod
    def _validate_node_resources(plg, d):
        """Validate the per-piping resource overrides with PluginPipingSerializer.

        The overrides are cpu_limit, memory_limit, number_of_workers and gpu_limit.
        Raise a ValidationError with the offending node's title when the underlying
        serializer rejects any field.
        """
        data = {"title": d["title"]}

        for f in ("cpu_limit", "memory_limit", "number_of_workers", "gpu_limit"):
            if f in d:
                data[f] = d[f]

        piping_serializer = PluginPipingSerializer(data=data, context={"plugin": plg})
        try:
            piping_serializer.is_valid(raise_exception=True)
        except serializers.ValidationError as e:
            raise serializers.ValidationError(
                [f"Invalid data for: '{d['title']}', detail: {str(e)}"]
            )

    @staticmethod
    def _normalize_node_parameter_defaults(d, plg, prev_title, title_to_ix):
        """Validate and normalize the node's plugin_parameter_defaults.

        If absent, an empty list is installed in d. For 'ts' plugins, rewrite the
        'plugininstances' default from comma-separated titles to comma-separated
        indices.
        """
        if "plugin_parameter_defaults" in d:
            PipelineSerializer.validate_plugin_parameter_defaults(
                plg, prev_title, title_to_ix, d["plugin_parameter_defaults"]
            )

            for default_d in d["plugin_parameter_defaults"]:
                if default_d["name"] == "plugininstances":
                    if default_d["default"]:  # map list of titles to indices
                        parent_ixs = [
                            str(title_to_ix[t]) for t in default_d["default"].split(",")
                        ]
                        default_d["default"] = ",".join(parent_ixs)
                    break
        else:
            d["plugin_parameter_defaults"] = []

    @staticmethod
    def validate_plugin_parameter_defaults(
        plugin, previous_title, titles, req_param_defaults
    ):
        """Check that each plugin parameter gets a default, and validate those given."""
        for param in plugin.parameters.all():
            param_default = param.get_default()
            param_default_value = param_default.value if param_default else None
            req_default = [d for d in req_param_defaults if d.get("name") == param.name]

            if param_default_value is None and not req_default:
                # no default provided by the plugin or the user
                error_msg = (
                    f"Missing default value for parameter {param.name} "
                    f"for plugin {plugin}. Pipeline can not be created "
                    f"until all plugin parameters have default values."
                )
                raise serializers.ValidationError([error_msg])

            if req_default:
                PipelineSerializer._validate_user_default(
                    plugin, previous_title, titles, param, req_default[0]
                )

    @staticmethod
    def _validate_user_default(
        plugin, previous_title, titles, param, req_default_entry
    ):
        """Validate a single parameter default entry that the user supplied.

        Extract its name and value, then run the type-specific value check. For the
        'plugininstances' parameter of 'ts' plugins, also run the ts-specific
        validations.
        """
        name = req_default_entry["name"]
        try:
            default = req_default_entry["default"]
        except KeyError:
            error_msg = (
                f"Invalid parameter default object "
                f"{req_default_entry}. Each valid default object must "
                f"have 'name' and 'default' properties."
            )
            raise serializers.ValidationError([error_msg])

        default_param_serializer = DEFAULT_PARAMETER_SERIALIZERS[param.type](
            data={"value": default}
        )

        if not default_param_serializer.is_valid():
            error_msg = (
                f"Invalid default value {default} for parameter {name} "
                f"for plugin {plugin.meta.name}."
            )
            raise serializers.ValidationError([error_msg])

        if name == "plugininstances" and plugin.meta.type == "ts":
            PipelineSerializer._validate_ts_plugininstances_default(
                plugin, previous_title, titles, default
            )

    @staticmethod
    def _validate_ts_plugininstances_default(plugin, previous_title, titles, default):
        """Validate the 'plugininstances' default of a 'ts' plugin.

        It must be empty at the root and only there. A non-empty one must list distinct
        known titles, including the previous one.
        """
        PipelineSerializer._validate_ts_default_consistency(
            plugin, previous_title, default
        )

        if default:
            PipelineSerializer._validate_ts_parent_titles_list(
                plugin, previous_title, titles, default
            )

    @staticmethod
    def _validate_ts_default_consistency(plugin, previous_title, default):
        """Check the 'plugininstances' default of a 'ts' plugin against previous_title.

        The default must be empty at the root node, and only there.
        """
        if previous_title is None and default:
            error_msg = (
                "The plugininstances parameter's default must be "
                "the empty string for 'ts' plugins with null "
                "previous"
            )
            raise serializers.ValidationError([error_msg])

        if previous_title is not None and not default:
            error_msg = (
                f"Invalid default value '{default}' for parameter "
                f"plugininstances for plugin {plugin.meta.name}. "
                f"Must contain the title of the previous."
            )
            raise serializers.ValidationError([error_msg])

    @staticmethod
    def _validate_ts_parent_titles_list(plugin, previous_title, titles, default):
        """Validate the parent titles in the 'plugininstances' default of a 'ts' plugin.

        The default is a comma-separated list of parent titles. They must be unique,
        must all exist in `titles` and must include the previous_title.
        """
        parent_titles = default.split(",")

        if len(parent_titles) > len(set(parent_titles)):
            error_msg = (
                f"Invalid default value '{default}' for "
                f"parameter plugininstances for plugin "
                f"{plugin.meta.name}. Duplicated title."
            )
            raise serializers.ValidationError([error_msg])

        for title in parent_titles:
            if title not in titles:
                error_msg = (
                    f"Invalid default value '{default}' for "
                    f"parameter plugininstances for plugin "
                    f"{plugin.meta.name}. Could not find any "
                    f"node with title '{title}'"
                )
                raise serializers.ValidationError([error_msg])

        if previous_title not in parent_titles:
            error_msg = (
                f"Invalid default value '{default}' for "
                f"parameter plugininstances for plugin "
                f"{plugin.meta.name}. Must contain the title "
                f"of the previous."
            )
            raise serializers.ValidationError([error_msg])

    @staticmethod
    def validate_DAG(tree_list, plugin_is_ts_list):
        """Check that the DAG (Directed Acyclic Graph) in tree_list has no cycles."""
        nvert = len(tree_list)
        g = Graph(nvert, directed=True)
        root_vert = 1

        for ix, d in enumerate(tree_list):
            previous_ix = d["previous"]
            if previous_ix is None:
                root_vert = ix + 1
            else:
                g.insert_edge(previous_ix + 1, ix + 1)  # graph's vertices are int >= 1

            if plugin_is_ts_list[ix] and d["plugin_parameter_defaults"]:
                for default_d in d["plugin_parameter_defaults"]:
                    if default_d["name"] == "plugininstances":
                        default = default_d["default"]

                        if default:
                            parent_ixs = [int(str_ix) for str_ix in default.split(",")]

                            for p_ix in parent_ixs:
                                if p_ix != previous_ix:
                                    g.insert_edge(p_ix + 1, ix + 1)
                        break

        g.dfs(root_vert)

        if g.cycle:
            cycle = ",".join([str(vert - 1) for vert in g.cycle])
            error_msg = f"Pipeline's DAG has an indices cycle: {cycle}!"
            raise serializers.ValidationError([error_msg])

    @staticmethod
    def get_tree(tree_list):
        """Return a dict with the list of nodes of a plugin tree and its root's index.

        Each node is a dictionary that holds:

        - the node's title and plugin id
        - its parameter defaults
        - the list of child indices
        - any per-piping resource overrides that the input node has (cpu_limit,
          memory_limit, number_of_workers or gpu_limit)
        """
        resource_fields = (
            "cpu_limit",
            "memory_limit",
            "number_of_workers",
            "gpu_limit",
        )

        def _make_node(d):
            node = {
                "plugin_id": d["plugin_id"],
                "title": d["title"],
                "plugin_parameter_defaults": d["plugin_parameter_defaults"],
                "child_indices": [],
            }

            for f in resource_fields:
                if f in d:
                    node[f] = d[f]
            return node

        root_ix = [ix for ix, d in enumerate(tree_list) if d["previous"] is None][0]

        tree = [None] * len(tree_list)
        tree[root_ix] = _make_node(tree_list[root_ix])

        for ix, d in enumerate(tree_list):
            if ix != root_ix:
                if not tree[ix]:
                    tree[ix] = _make_node(d)

                prev_ix = d["previous"]
                if tree[prev_ix]:
                    tree[prev_ix]["child_indices"].append(ix)
                else:
                    tree[prev_ix] = _make_node(tree_list[prev_ix])
                    tree[prev_ix]["child_indices"].append(ix)
        return {"root_index": root_ix, "tree": tree}

    @staticmethod
    def _piping_resource_kwargs(node):
        """Return the per-piping resource kwargs of a canonical tree node.

        The kwargs are for PluginPiping.objects.create. The cpu_limit and memory_limit
        may come as Kubernetes-style strings ('150m', '1Gi') from the YAML/JSON
        pipeline source path. They come as plain ints from the plugin-instance path.
        CPUInt/MemoryInt accept both and yield the int form the model field expects on
        save. None values are left out, so PluginPiping.save takes the plugin's minimum.
        """
        converters = {"cpu_limit": CPUInt, "memory_limit": MemoryInt}
        kwargs = {}

        for f in ("cpu_limit", "memory_limit", "number_of_workers", "gpu_limit"):
            if f in node and node[f] is not None:
                converter = converters.get(f)
                kwargs[f] = converter(node[f]) if converter else node[f]
        return kwargs

    @staticmethod
    def _add_plugin_tree_to_pipeline(pipeline, tree_dict):
        """Associate a tree of plugins with a pipeline in the DB."""
        # here a piping precedes another piping if its corresponding plugin precedes
        # the other piping's plugin in the pipeline
        plg_pipings_dict = PipelineSerializer._create_pipings_bfs(pipeline, tree_dict)
        PipelineSerializer._finalize_ts_pipings(plg_pipings_dict)

    @staticmethod
    def _create_piping(pipeline, node, previous_piping):
        """Create and return the PluginPiping of a canonical tree node.

        Its parameter defaults are saved too. The previous_piping is None for the root.
        """
        plg = Plugin.objects.get(pk=node["plugin_id"])
        kwargs = PipelineSerializer._piping_resource_kwargs(node)

        plg_piping = PluginPiping.objects.create(
            title=node["title"],
            pipeline=pipeline,
            plugin=plg,
            previous=previous_piping,
            **kwargs,
        )

        plg_piping.save(parameter_defaults=node["plugin_parameter_defaults"])
        return plg_piping

    @staticmethod
    def _create_pipings_bfs(pipeline, tree_dict):
        """Create the PluginPiping rows of every canonical tree node, breadth first.

        Return an index-to-piping dict.
        """
        root_ix = tree_dict["root_index"]
        tree = tree_dict["tree"]
        root_plg_piping = PipelineSerializer._create_piping(
            pipeline, tree[root_ix], None
        )
        plg_pipings_dict = {root_ix: root_plg_piping}

        piping_queue: deque[PluginPiping] = deque()
        piping_queue.append(root_plg_piping)
        ix_queue: deque[int] = deque()
        ix_queue.append(root_ix)

        while len(piping_queue):
            curr_ix = ix_queue.popleft()
            curr_piping = piping_queue.popleft()

            for ix in tree[curr_ix]["child_indices"]:
                plg_piping = PipelineSerializer._create_piping(
                    pipeline, tree[ix], curr_piping
                )
                plg_pipings_dict[ix] = plg_piping
                ix_queue.append(ix)
                piping_queue.append(plg_piping)
        return plg_pipings_dict

    @staticmethod
    def _finalize_ts_pipings(plg_pipings_dict):
        """Rewrite tree indices into piping ids for every 'ts' piping.

        The 'plugininstances' default goes from comma-separated tree indices to
        comma-separated piping ids.
        """
        # update the 'plugininstances' param with parent piping ids for any 'ts' piping
        for plg_piping in plg_pipings_dict.values():
            if plg_piping.plugin.meta.type == "ts":
                param = plg_piping.string_param.filter(
                    plugin_param__name="plugininstances"
                ).first()

                if param and param.value:
                    parent_ixs = [
                        int(parent_ix) for parent_ix in param.value.split(",")
                    ]
                    parent_pip_ids = [str(plg_pipings_dict[ix].id) for ix in parent_ixs]
                    param.value = ",".join(parent_pip_ids)
                    param.save()


class PipelineCustomJsonSerializer(serializers.HyperlinkedModelSerializer):
    plugin_tree = serializers.SerializerMethodField()

    class Meta:
        model = Pipeline
        fields = (
            "url",
            "name",
            "locked",
            "authors",
            "category",
            "description",
            "plugin_tree",
        )

    def get_plugin_tree(self, obj: Pipeline) -> str:
        """Return the pipeline's plugin tree as a JSON string."""
        return json.dumps(obj.get_plugin_tree())


class PipelineSourceFileSerializer(ChrisFileSerializer):
    fname = serializers.FileField(use_url=False, required=True)
    # allow_null: drf-spectacular misses the nullable relation these sources cross
    # (tfranzel/drf-spectacular#1307). Without it, a null relation drops the key,
    # against the schema's `required`. The fields are read-only, so input is unaffected.
    ftype = serializers.ReadOnlyField(source="meta.type", allow_null=True)
    type = serializers.CharField(write_only=True, required=False)
    uploader_username = serializers.ReadOnlyField(
        source="meta.uploader.username", allow_null=True
    )
    pipeline_id = serializers.ReadOnlyField(source="meta.pipeline.id", allow_null=True)
    pipeline_name = serializers.ReadOnlyField(
        source="meta.pipeline.name", allow_null=True
    )

    class Meta:
        model = PipelineSourceFile
        fields = (
            "url",
            "id",
            "creation_date",
            "fname",
            "fsize",
            "public",
            "type",
            "ftype",
            "uploader_username",
            "owner_username",
            "pipeline_id",
            "pipeline_name",
            "file_resource",
            "parent_folder",
            "owner",
        )

    @override
    def create(self, validated_data):
        """Create the pipeline from the source file data.

        Also set the file's saving path, parent folder and meta info.
        """
        owner = validated_data.get("owner")
        uploader = validated_data.pop("uploader")
        file_type = validated_data.pop("type", "yaml")

        # create pipeline
        pipeline_repr = validated_data.pop("pipeline")
        pipeline_serializer = PipelineSerializer(data=pipeline_repr)
        pipeline_serializer.is_valid(raise_exception=True)
        # uploader owns the pipeline
        pipeline = pipeline_serializer.save(owner=uploader)

        folder_path = f"PIPELINES/{uploader.username}"
        (parent_folder, tf) = ChrisFolder.objects.get_or_create(
            path=folder_path, owner=owner
        )
        if tf:
            parent_folder.grant_public_access()

        fname = validated_data["fname"]
        filename = os.path.basename(fname.name).replace(",", "")
        validated_data["parent_folder"] = parent_folder
        source_file = PipelineSourceFile(**validated_data)
        source_file.public = True
        source_file.fname.name = f"{folder_path}/{filename}"
        source_file.save()

        # create file's meta info
        PipelineSourceFileMeta.objects.get_or_create(
            type=file_type,
            pipeline=pipeline,
            source_file=source_file,
            uploader=uploader,
        )
        return source_file

    def validate_fname(self, fname):
        """Refuse a file name of only commas and white space."""
        name = os.path.basename(fname.name)

        if name.replace(",", "").strip() == "":
            raise serializers.ValidationError([f"Invalid object name '{name}'."])
        return fname

    def validate_type(self, value):
        """Refuse a type other than yaml or json, and return it lowercased."""
        if value not in ("yaml", "YAML", "json", "JSON"):
            raise serializers.ValidationError(
                [
                    f"Unsupported pipeline source file type '{value}'. Must be either "
                    "'yaml' or 'json'."
                ]
            )
        return value.lower()

    @override
    def validate(self, data):
        """Validate the source file's pipeline data and convert it to canonical JSON."""
        file_type = data.get("type", "yaml")
        pipeline_repr = ""

        if file_type == "yaml":
            pipeline_repr = self.read_yaml_pipeline_representation(data["fname"])
            pipeline_repr = self.get_yaml_pipeline_canonical_representation(
                pipeline_repr
            )
        else:
            pipeline_repr = self.read_json_pipeline_representation(data["fname"])
            pipeline_repr = self.get_json_pipeline_canonical_representation(
                pipeline_repr
            )

        data["pipeline"] = pipeline_repr
        return data

    @staticmethod
    def read_yaml_pipeline_representation(pipeline_source_file):
        """Read the submitted yaml pipeline source file."""
        try:
            pipeline_repr = yaml.safe_load(pipeline_source_file.read().decode())
            pipeline_source_file.seek(0)
        except Exception:
            error_msg = "Invalid yaml representation file."
            raise serializers.ValidationError({"fname": [error_msg]})
        return pipeline_repr

    @staticmethod
    def read_json_pipeline_representation(pipeline_source_file):
        """Read the submitted json pipeline source file."""
        try:
            pipeline_repr = json.loads(pipeline_source_file.read().decode())
            pipeline_source_file.seek(0)
        except Exception:
            error_msg = "Invalid json representation file."
            raise serializers.ValidationError({"fname": [error_msg]})
        return pipeline_repr

    @staticmethod
    def get_yaml_pipeline_canonical_representation(pipeline_repr):
        """Convert a submitted yaml pipeline representation to canonical JSON."""
        plugin_tree = [
            PipelineSourceFileSerializer._build_canonical_yaml_node(node)
            for node in pipeline_repr.get("plugin_tree", [])
        ]
        pipeline_repr["plugin_tree"] = json.dumps(plugin_tree)
        return pipeline_repr

    @staticmethod
    def _parse_plugin_name_and_version(plugin_str):
        """Parse a YAML 'plugin' string of the form '<name> v<version>'.

        The string may have arbitrary whitespace. Return (plugin_name,
        plugin_version). Raise ValidationError on malformed input.
        """
        try:
            plg_list = plugin_str.strip().split(" ")
            plugin_name = plg_list[0]
            plugin_version = plg_list[1:][-1][1:]
        except Exception:
            raise serializers.ValidationError(
                {"fname": ["Missing plugin name or version."]}
            )
        return plugin_name, plugin_version

    @staticmethod
    def _convert_plugin_parameter_defaults(defaults_dict):
        """Convert a YAML mapping of parameter defaults into canonical entries."""
        # each param_name and its default become one {'name', 'default'} entry
        return [{"name": key, "default": value} for key, value in defaults_dict.items()]

    @staticmethod
    def _build_canonical_yaml_node(node):
        """Return the canonical tree node of a YAML pipeline_tree node.

        Raise ValidationError if 'plugin' is missing or malformed.
        """
        plugin = node.get("plugin")

        if not plugin:
            raise serializers.ValidationError(
                {"fname": ["A 'plugin' key is required for all plugin_tree nodes."]}
            )
        plugin_name, plugin_version = (
            PipelineSourceFileSerializer._parse_plugin_name_and_version(plugin)
        )

        plg_param_defaults = (
            PipelineSourceFileSerializer._convert_plugin_parameter_defaults(
                node.get("plugin_parameter_defaults", {})
            )
        )

        canonical_node = {
            "title": node.get("title"),
            "plugin_name": plugin_name,
            "plugin_version": plugin_version,
            "previous": node.get("previous"),
        }

        for f in ("cpu_limit", "memory_limit", "number_of_workers", "gpu_limit"):
            if f in node:
                canonical_node[f] = node[f]

        if plg_param_defaults:
            canonical_node["plugin_parameter_defaults"] = plg_param_defaults
        return canonical_node

    @staticmethod
    def get_json_pipeline_canonical_representation(pipeline_repr):
        """Convert a submitted json pipeline representation to canonical JSON."""
        plugin_tree = pipeline_repr.get("plugin_tree", [])
        pipeline_repr["plugin_tree"] = json.dumps(plugin_tree)
        return pipeline_repr


class DefaultPipingStrParameterSerializer(serializers.HyperlinkedModelSerializer):
    previous_plugin_piping_id = serializers.ReadOnlyField(
        source="plugin_piping.previous_id"
    )
    plugin_piping_id = serializers.ReadOnlyField(source="plugin_piping.id")
    plugin_piping_title = serializers.ReadOnlyField(source="plugin_piping.title")
    plugin_piping_cpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.cpu_limit"
    )
    plugin_piping_memory_limit = serializers.ReadOnlyField(
        source="plugin_piping.memory_limit"
    )
    plugin_piping_gpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.gpu_limit"
    )
    plugin_piping_number_of_workers = serializers.ReadOnlyField(
        source="plugin_piping.number_of_workers"
    )
    plugin_id = serializers.ReadOnlyField(source="plugin_piping.plugin_id")
    plugin_name = serializers.ReadOnlyField(source="plugin_param.plugin.meta.name")
    plugin_version = serializers.ReadOnlyField(source="plugin_param.plugin.version")
    param_id = serializers.ReadOnlyField(source="plugin_param.id")
    param_name = serializers.ReadOnlyField(source="plugin_param.name")
    type = serializers.ReadOnlyField(source="plugin_param.type")
    plugin_piping: serializers.HyperlinkedRelatedField[PluginPiping] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginpiping-detail", read_only=True
        )
    )
    plugin_param: serializers.HyperlinkedRelatedField[PluginParameter] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginparameter-detail", read_only=True
        )
    )

    class Meta:
        model = DefaultPipingStrParameter
        fields = (
            "url",
            "id",
            "value",
            "type",
            "plugin_piping_id",
            "plugin_piping_title",
            "plugin_piping_cpu_limit",
            "plugin_piping_memory_limit",
            "plugin_piping_gpu_limit",
            "plugin_piping_number_of_workers",
            "previous_plugin_piping_id",
            "param_name",
            "param_id",
            "plugin_piping",
            "plugin_name",
            "plugin_version",
            "plugin_id",
            "plugin_param",
        )


class DefaultPipingIntParameterSerializer(serializers.HyperlinkedModelSerializer):
    previous_plugin_piping_id = serializers.ReadOnlyField(
        source="plugin_piping.previous_id"
    )
    plugin_piping_id = serializers.ReadOnlyField(source="plugin_piping.id")
    plugin_piping_title = serializers.ReadOnlyField(source="plugin_piping.title")
    plugin_piping_cpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.cpu_limit"
    )
    plugin_piping_memory_limit = serializers.ReadOnlyField(
        source="plugin_piping.memory_limit"
    )
    plugin_piping_gpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.gpu_limit"
    )
    plugin_piping_number_of_workers = serializers.ReadOnlyField(
        source="plugin_piping.number_of_workers"
    )
    plugin_id = serializers.ReadOnlyField(source="plugin_piping.plugin_id")
    plugin_name = serializers.ReadOnlyField(source="plugin_param.plugin.meta.name")
    plugin_version = serializers.ReadOnlyField(source="plugin_param.plugin.version")
    param_id = serializers.ReadOnlyField(source="plugin_param.id")
    param_name = serializers.ReadOnlyField(source="plugin_param.name")
    type = serializers.ReadOnlyField(source="plugin_param.type")
    plugin_piping: serializers.HyperlinkedRelatedField[PluginPiping] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginpiping-detail", read_only=True
        )
    )
    plugin_param: serializers.HyperlinkedRelatedField[PluginParameter] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginparameter-detail", read_only=True
        )
    )

    class Meta:
        model = DefaultPipingIntParameter
        fields = (
            "url",
            "id",
            "value",
            "type",
            "plugin_piping_id",
            "plugin_piping_title",
            "plugin_piping_cpu_limit",
            "plugin_piping_memory_limit",
            "plugin_piping_gpu_limit",
            "plugin_piping_number_of_workers",
            "previous_plugin_piping_id",
            "param_name",
            "param_id",
            "plugin_piping",
            "plugin_name",
            "plugin_version",
            "plugin_id",
            "plugin_param",
        )


class DefaultPipingFloatParameterSerializer(serializers.HyperlinkedModelSerializer):
    previous_plugin_piping_id = serializers.ReadOnlyField(
        source="plugin_piping.previous_id"
    )
    plugin_piping_id = serializers.ReadOnlyField(source="plugin_piping.id")
    plugin_piping_title = serializers.ReadOnlyField(source="plugin_piping.title")
    plugin_piping_cpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.cpu_limit"
    )
    plugin_piping_memory_limit = serializers.ReadOnlyField(
        source="plugin_piping.memory_limit"
    )
    plugin_piping_gpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.gpu_limit"
    )
    plugin_piping_number_of_workers = serializers.ReadOnlyField(
        source="plugin_piping.number_of_workers"
    )
    plugin_id = serializers.ReadOnlyField(source="plugin_piping.plugin_id")
    plugin_name = serializers.ReadOnlyField(source="plugin_param.plugin.meta.name")
    plugin_version = serializers.ReadOnlyField(source="plugin_param.plugin.version")
    param_id = serializers.ReadOnlyField(source="plugin_param.id")
    param_name = serializers.ReadOnlyField(source="plugin_param.name")
    type = serializers.ReadOnlyField(source="plugin_param.type")
    plugin_piping: serializers.HyperlinkedRelatedField[PluginPiping] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginpiping-detail", read_only=True
        )
    )
    plugin_param: serializers.HyperlinkedRelatedField[PluginParameter] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginparameter-detail", read_only=True
        )
    )

    class Meta:
        model = DefaultPipingFloatParameter
        fields = (
            "url",
            "id",
            "value",
            "type",
            "plugin_piping_id",
            "plugin_piping_title",
            "plugin_piping_cpu_limit",
            "plugin_piping_memory_limit",
            "plugin_piping_gpu_limit",
            "plugin_piping_number_of_workers",
            "previous_plugin_piping_id",
            "param_name",
            "param_id",
            "plugin_piping",
            "plugin_name",
            "plugin_version",
            "plugin_id",
            "plugin_param",
        )


class DefaultPipingBoolParameterSerializer(serializers.HyperlinkedModelSerializer):
    previous_plugin_piping_id = serializers.ReadOnlyField(
        source="plugin_piping.previous_id"
    )
    plugin_piping_id = serializers.ReadOnlyField(source="plugin_piping.id")
    plugin_piping_title = serializers.ReadOnlyField(source="plugin_piping.title")
    plugin_piping_cpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.cpu_limit"
    )
    plugin_piping_memory_limit = serializers.ReadOnlyField(
        source="plugin_piping.memory_limit"
    )
    plugin_piping_gpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.gpu_limit"
    )
    plugin_piping_number_of_workers = serializers.ReadOnlyField(
        source="plugin_piping.number_of_workers"
    )
    plugin_id = serializers.ReadOnlyField(source="plugin_piping.plugin_id")
    plugin_name = serializers.ReadOnlyField(source="plugin_param.plugin.meta.name")
    plugin_version = serializers.ReadOnlyField(source="plugin_param.plugin.version")
    param_id = serializers.ReadOnlyField(source="plugin_param.id")
    param_name = serializers.ReadOnlyField(source="plugin_param.name")
    type = serializers.ReadOnlyField(source="plugin_param.type")
    plugin_piping: serializers.HyperlinkedRelatedField[PluginPiping] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginpiping-detail", read_only=True
        )
    )
    plugin_param: serializers.HyperlinkedRelatedField[PluginParameter] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginparameter-detail", read_only=True
        )
    )

    class Meta:
        model = DefaultPipingBoolParameter
        fields = (
            "url",
            "id",
            "value",
            "type",
            "plugin_piping_id",
            "plugin_piping_title",
            "plugin_piping_cpu_limit",
            "plugin_piping_memory_limit",
            "plugin_piping_gpu_limit",
            "plugin_piping_number_of_workers",
            "previous_plugin_piping_id",
            "param_name",
            "param_id",
            "plugin_piping",
            "plugin_name",
            "plugin_version",
            "plugin_id",
            "plugin_param",
        )


class GenericDefaultPipingParameterSerializer(serializers.HyperlinkedModelSerializer):
    previous_plugin_piping_id = serializers.ReadOnlyField(
        source="plugin_piping.previous_id"
    )
    plugin_piping_id = serializers.ReadOnlyField(source="plugin_piping.id")
    plugin_piping_title = serializers.ReadOnlyField(source="plugin_piping.title")
    plugin_piping_cpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.cpu_limit"
    )
    plugin_piping_memory_limit = serializers.ReadOnlyField(
        source="plugin_piping.memory_limit"
    )
    plugin_piping_gpu_limit = serializers.ReadOnlyField(
        source="plugin_piping.gpu_limit"
    )
    plugin_piping_number_of_workers = serializers.ReadOnlyField(
        source="plugin_piping.number_of_workers"
    )
    plugin_id = serializers.ReadOnlyField(source="plugin_piping.plugin_id")
    plugin_name = serializers.ReadOnlyField(source="plugin_param.plugin.meta.name")
    plugin_version = serializers.ReadOnlyField(source="plugin_param.plugin.version")
    param_id = serializers.ReadOnlyField(source="plugin_param.id")
    param_name = serializers.ReadOnlyField(source="plugin_param.name")
    type = serializers.ReadOnlyField(source="plugin_param.type")
    # not get_value, which would override DRF's Field.get_value
    value = serializers.SerializerMethodField(method_name="get_param_value")
    url = ItemLinkField("_get_url")
    plugin_piping: serializers.HyperlinkedRelatedField[PluginPiping] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginpiping-detail", read_only=True
        )
    )
    plugin_param: serializers.HyperlinkedRelatedField[PluginParameter] = (
        serializers.HyperlinkedRelatedField(
            view_name="pluginparameter-detail", read_only=True
        )
    )

    class Meta:
        model = DefaultPipingStrParameter
        fields = (
            "url",
            "id",
            "value",
            "type",
            "plugin_piping_id",
            "plugin_piping_title",
            "plugin_piping_cpu_limit",
            "plugin_piping_memory_limit",
            "plugin_piping_gpu_limit",
            "plugin_piping_number_of_workers",
            "previous_plugin_piping_id",
            "param_name",
            "param_id",
            "plugin_piping",
            "plugin_name",
            "plugin_version",
            "plugin_id",
            "plugin_param",
        )

    @extend_schema_field(OpenApiTypes.URI)
    def _get_url(self, obj):
        """Return the URL of the default parameter's detail view, whatever its type."""
        request = self.context["request"]
        # here default piping parameter detail view names are assumed to
        # follow a convention
        view_name = "defaultpiping" + TYPES[obj.plugin_param.type] + "parameter-detail"
        return reverse(view_name, request=request, kwargs={"pk": obj.id})

    def get_param_value(
        self, obj: DefaultPipingParameter
    ) -> str | int | float | bool | None:
        """Return the default parameter value of any type, or null when it is unset."""
        value: str | int | float | bool | None = obj.value
        return value


DEFAULT_PIPING_PARAMETER_SERIALIZERS = {
    "string": DefaultPipingStrParameterSerializer,
    "integer": DefaultPipingIntParameterSerializer,
    "float": DefaultPipingFloatParameterSerializer,
    "boolean": DefaultPipingBoolParameterSerializer,
}
