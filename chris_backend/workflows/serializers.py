from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Callable, List, Optional, cast, override

from django.core.exceptions import ObjectDoesNotExist
from rest_framework import serializers

from pipelines.serializers import (
    DEFAULT_PIPING_PARAMETER_SERIALIZERS,
    PluginPipingSerializer,
)
from plugininstances.models import PluginInstance
from ._types import GivenNodeInfo, PipingId, GivenWorkflowPluginParameterDefault
from .models import Workflow, JOBS_STATUS_FIELDS

if TYPE_CHECKING:
    from pipelines.models import DefaultPipingParameter, Pipeline, PluginPiping

RESOURCE_FIELDS = ("cpu_limit", "memory_limit", "number_of_workers", "gpu_limit")


def _make_jobs_count_getter(field_name: str) -> Callable[[Any, Workflow], int]:
    """Build a SerializerMethodField-style getter of a job status count.

    The getter returns ``obj.<field_name>``, the count that
    ``Workflow.add_jobs_status_count`` annotates. It returns 0 when the workflow was
    fetched without that annotation.
    """

    def getter(self: Any, obj: Workflow) -> int:
        count: int = getattr(obj, field_name, 0)
        return count

    getter.__doc__ = (
        f"Return the number of plugin instances counted under "
        f"'{field_name}', or 0 if the queryset wasn't annotated."
    )
    return getter


class WorkflowSerializer(serializers.HyperlinkedModelSerializer):
    pipeline_id = serializers.ReadOnlyField(source="pipeline.id")
    pipeline_name = serializers.ReadOnlyField(source="pipeline.name")
    previous_plugin_inst_id = serializers.IntegerField(
        min_value=1, write_only=True, required=False
    )
    nodes_info = serializers.JSONField(write_only=True, default="[]")
    owner_username = serializers.ReadOnlyField(source="owner.username")
    created_jobs = serializers.SerializerMethodField()
    waiting_jobs = serializers.SerializerMethodField()
    copying_jobs = serializers.SerializerMethodField()
    scheduled_jobs = serializers.SerializerMethodField()
    started_jobs = serializers.SerializerMethodField()
    uploading_jobs = serializers.SerializerMethodField()
    registering_jobs = serializers.SerializerMethodField()
    finished_jobs = serializers.SerializerMethodField()
    errored_jobs = serializers.SerializerMethodField()
    cancelled_jobs = serializers.SerializerMethodField()
    pipeline: serializers.HyperlinkedRelatedField[Pipeline] = (
        serializers.HyperlinkedRelatedField(view_name="pipeline-detail", read_only=True)
    )
    plugin_instances = serializers.HyperlinkedIdentityField(
        view_name="workflow-plugininstance-list"
    )

    class Meta:
        model = Workflow
        fields = (
            "url",
            "id",
            "creation_date",
            "title",
            "pipeline_id",
            "pipeline_name",
            "owner_username",
            "previous_plugin_inst_id",
            "created_jobs",
            "waiting_jobs",
            "copying_jobs",
            "scheduled_jobs",
            "started_jobs",
            "uploading_jobs",
            "registering_jobs",
            "finished_jobs",
            "errored_jobs",
            "cancelled_jobs",
            "nodes_info",
            "pipeline",
            "plugin_instances",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if self.instance is not None:  # on update
            self.fields["previous_plugin_inst_id"].read_only = True
            self.fields["nodes_info"].read_only = True

    @override
    def create(self, validated_data):
        """Create the workflow without the two inputs that are no model fields."""
        del validated_data["previous_plugin_inst_id"]
        del validated_data["nodes_info"]
        return super(WorkflowSerializer, self).create(validated_data)

    def validate_previous_plugin_inst_id(
        self, previous_plugin_inst_id: Any
    ) -> PluginInstance:
        """Check the previous plugin instance id and the user's right to run plugins.

        The id must exist in the DB. The user must be able to run plugins within the
        corresponding feed.
        """
        try:
            pk = int(previous_plugin_inst_id)
            previous_plugin_inst = PluginInstance.objects.get(pk=pk)
        except (ValueError, ObjectDoesNotExist):
            raise serializers.ValidationError(
                [
                    f"Couldn't find any 'previous' plugin instance with id "
                    f"{previous_plugin_inst_id}."
                ]
            )

        # check that the user can run plugins within this feed
        user = self.context["request"].user
        feed = previous_plugin_inst.feed

        if not (user == feed.owner or feed.has_user_permission(user)):
            raise serializers.ValidationError(
                [f"Not allowed to write to feed for previous instance with id {pk}."]
            )
        return previous_plugin_inst

    def validate_nodes_info(self, nodes_info: Optional[str]) -> List[GivenNodeInfo]:
        """Validate the runtime data for the workflow.

        It should be an optional JSON string that encodes a list of dictionaries. Each
        dictionary is a workflow node with a plugin piping_id. It can also have any of:

        - compute_resource_name
        - title
        - plugin_parameter_defaults, a list of dictionaries
        - cpu_limit, memory_limit, number_of_workers and gpu_limit

        The returned data is made canonical. Dictionaries are created for unmentioned
        pipings. An undefined title is the piping's, plugin_parameter_defaults gets []
        and any other undefined key gets ``None``.
        """
        if self.instance:  # this validation only happens on create and not on update
            return []

        input_node_list = self._parse_nodes_info_json(nodes_info)

        pipeline = self.context["view"].get_object()
        node_list: List[GivenNodeInfo] = []
        titles: set = set()

        for piping in pipeline.plugin_pipings.all():
            raw = next(
                (d for d in input_node_list if d.get("piping_id") == piping.id), None
            )

            d = self._build_canonical_node(piping, raw, titles)

            self._validate_compute_resource(piping, d.get("compute_resource_name"))

            self._validate_piping_param_defaults(
                piping, d.get("plugin_parameter_defaults")
            )

            node_list.append(d)
        return node_list

    @staticmethod
    def _parse_nodes_info_json(nodes_info: Optional[str]) -> list:
        """Decode the ``nodes_info`` JSON payload into a list of nodes.

        Every element of the list must carry a ``piping_id``. A ``None`` payload
        defaults to an empty list, which matches the legacy behavior.
        """
        if nodes_info is None:
            nodes_info = "[]"

        try:
            input_node_list = json.loads(nodes_info)
        except json.decoder.JSONDecodeError:
            # DRF's validate_<field> methods add the field name to the message
            raise serializers.ValidationError([f"Invalid JSON string {nodes_info}."])

        if not isinstance(input_node_list, list):
            raise serializers.ValidationError([f"Invalid list in {nodes_info}"])

        for d in input_node_list:
            if "piping_id" not in d:
                raise serializers.ValidationError(
                    f'Element does not specify "piping_id": {d}'
                )
        return input_node_list

    def _build_canonical_node(
        self, piping: PluginPiping, raw_node: Optional[dict], titles: set
    ) -> GivenNodeInfo:
        """Return a canonical :class:`GivenNodeInfo` for ``piping``.

        A ``raw_node`` of ``None`` means the user did not mention this piping. A
        fully-defaulted dict is then built. Otherwise the raw dict is mutated in place.
        Its missing title becomes the piping's, and other missing keys get ``None`` or
        ``[]``. The supplied resource overrides are validated.

        ``titles`` is mutated to include the resolved title. Raises if an earlier
        piping in the same workflow tree already used the title.
        """
        if raw_node is None:
            self._register_title(piping.title, titles)
            return GivenNodeInfo(
                piping_id=PipingId(piping.id),
                compute_resource_name=None,
                title=piping.title,
                plugin_parameter_defaults=[],
                cpu_limit=None,
                memory_limit=None,
                number_of_workers=None,
                gpu_limit=None,
            )

        # collect the user-supplied piping fields for validation before
        # the canonical-form normalization below mutates the dict
        piping_data = {
            f: raw_node[f] for f in ("title", *RESOURCE_FIELDS) if f in raw_node
        }

        if "title" not in raw_node:
            raw_node["title"] = piping.title

        self._register_title(raw_node["title"], titles)

        raw_node.setdefault("compute_resource_name", None)
        raw_node.setdefault("plugin_parameter_defaults", [])

        for f in RESOURCE_FIELDS:
            raw_node.setdefault(f, None)

        self.validate_piping_overrides(piping, piping_data)
        # every key of GivenNodeInfo is set by now
        return cast(GivenNodeInfo, raw_node)

    @staticmethod
    def _register_title(title: str, titles: set) -> None:
        """Mark a node title as used, and raise if this workflow already took it."""
        if title in titles:
            raise serializers.ValidationError(
                [f"Workflow tree can not contain duplicated title: {title}"]
            )
        titles.add(title)

    @staticmethod
    def _validate_compute_resource(
        piping: PluginPiping, cr_name: Optional[str]
    ) -> None:
        """Raise unless the piping's plugin has the compute resource named cr_name.

        Without a name any compute resource of the plugin will do. The check runs
        before the workflow is saved, so a refusal leaves no workflow behind.
        """
        if piping.plugin.get_compute_resource(cr_name) is None:
            wanted = (
                f"a compute resource named {cr_name}"
                if cr_name
                else "any compute resource"
            )
            raise serializers.ValidationError(
                [
                    f"Plugin for piping with id {piping.id} has not been registered "
                    f"with {wanted}"
                ]
            )

    def _validate_piping_param_defaults(
        self,
        piping: PluginPiping,
        piping_param_defaults: List[GivenWorkflowPluginParameterDefault],
    ) -> None:
        """Validate every default-parameter row attached to ``piping``.

        It runs :meth:`validate_piping_params` on the rows of the four type-specific
        default tables.
        """
        param_sets = (
            piping.string_param,
            piping.integer_param,
            piping.float_param,
            piping.boolean_param,
        )

        for param_set in param_sets:
            for default_param in param_set.all():
                self.validate_piping_params(
                    PipingId(piping.id), default_param, piping_param_defaults
                )

    @staticmethod
    def validate_piping_overrides(piping, piping_data):
        """Validate the per-piping title and resource overrides of a workflow node.

        The resource overrides are cpu_limit, memory_limit, number_of_workers and
        gpu_limit. It delegates to PluginPipingSerializer, so that a pipeline's format
        parsing and range checks apply here too.
        """
        if not piping_data:
            return

        piping_serializer = PluginPipingSerializer(
            data=piping_data, partial=True, context={"plugin": piping.plugin}
        )

        try:
            piping_serializer.is_valid(raise_exception=True)
        except serializers.ValidationError as e:
            raise serializers.ValidationError(
                [f"Invalid data for piping with id {piping.id}: {e.detail}"]
            )

    @staticmethod
    def validate_piping_params(
        piping_id: PipingId,
        default_param: DefaultPipingParameter,
        piping_param_defaults: List[GivenWorkflowPluginParameterDefault],
    ) -> None:
        """Check that a new runtime workflow gives the defaults its pipeline lacks.

        A piping parameter with no default value in the corresponding pipeline must get
        one when creating the workflow.
        """
        matching = [
            d
            for d in piping_param_defaults
            if d.get("name") == default_param.plugin_param.name
        ]

        if default_param.value is None and (
            not matching or matching[0].get("default") is None
        ):
            raise serializers.ValidationError(
                [
                    f"Can not run workflow. Parameter "
                    f"'{default_param.plugin_param.name}' for piping with id "
                    f"{piping_id} does not have a default value in the pipeline"
                ]
            )

        if matching:
            WorkflowSerializer._validate_supplied_param_default(
                piping_id, default_param, matching[0].get("default")
            )

    @staticmethod
    def _validate_supplied_param_default(
        piping_id: PipingId, default_param: DefaultPipingParameter, supplied: Any
    ) -> None:
        """Validate a user-supplied default value for ``default_param``.

        It must be non-null and parse cleanly with the type-specific default serializer.
        """
        if supplied is None:
            raise serializers.ValidationError(
                f'"default" not provided for parameter '
                f'"{default_param.plugin_param.name}" of piping_id={piping_id}'
            )

        param_type = default_param.plugin_param.type
        default_serializer_cls = DEFAULT_PIPING_PARAMETER_SERIALIZERS[param_type]
        default_serializer = default_serializer_cls(data={"value": supplied})

        try:
            default_serializer.is_valid(raise_exception=True)
        except Exception:
            raise serializers.ValidationError(
                [
                    f"Invalid parameter default value {supplied} for "
                    f"parameter '{default_param.plugin_param.name}' and piping "
                    f"with id {piping_id}"
                ]
            )

    @override
    def validate(self, data):
        """Check that the create request passed a previous plugin instance id."""
        # this validation only happens on create and not on update
        if not self.instance:
            if "previous_plugin_inst_id" not in data:
                raise serializers.ValidationError(
                    {"previous_plugin_inst_id": ["This field is required."]}
                )
        return data


# Give WorkflowSerializer a get_<field> getter for each count of JOBS_STATUS_FIELDS.
# The count fields themselves are declared in the class and listed in Meta.fields.
for _field_name, _ in JOBS_STATUS_FIELDS:
    setattr(
        WorkflowSerializer, f"get_{_field_name}", _make_jobs_count_getter(_field_name)
    )
del _field_name
