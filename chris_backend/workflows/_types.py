from dataclasses import dataclass
from typing import TypedDict, NewType, List, Any, Optional, Sequence, Tuple, Dict

from pipelines.models import DefaultPipingParameter, PluginPiping
from plugins.fields import CPUInt, MemoryInt
from plugins.models import ComputeResource, PluginParameter

PipingId = NewType("PipingId", int)
ComputeResourceName = NewType("ComputeResourceName", str)


class GivenWorkflowPluginParameterDefault(TypedDict):
    name: str
    default: Any


class GivenNodeInfo(TypedDict):
    """Values which client may submit when creating a workflow instance
    to customize how plugin instances are created from their respective piping.
    """

    piping_id: PipingId
    compute_resource_name: Optional[ComputeResourceName]
    title: str
    plugin_parameter_defaults: List[GivenWorkflowPluginParameterDefault]
    cpu_limit: Optional[Any]
    memory_limit: Optional[Any]
    number_of_workers: Optional[int]
    gpu_limit: Optional[int]


@dataclass(frozen=True)
class WorkflowPluginInstanceTemplate:
    """Resolved data ready to be used to create a plugin instance."""

    piping: PluginPiping
    compute_resource: ComputeResource
    title: str
    params: Sequence[Tuple[PluginParameter, Any]]
    # None leaves the limit to PluginInstance.save, which takes the plugin's
    cpu_limit: Optional[int]
    memory_limit: Optional[int]
    number_of_workers: Optional[int]
    gpu_limit: Optional[int]


@dataclass(frozen=True)
class WorkflowPluginInstanceTemplateFactory:
    """Converter for :class:`GivenNodeInfo` to :class:`WorkflowPluginInstanceTemplate`"""

    tree: Dict[PipingId, Dict]

    def get_piping(self, piping_id: PipingId) -> PluginPiping:
        piping: PluginPiping = self.tree[piping_id]["piping"]
        return piping

    def get_compute_resource(
        self, piping: PluginPiping, name: Optional[ComputeResourceName]
    ) -> ComputeResource:
        compute_resource = piping.plugin.get_compute_resource(name)
        if compute_resource is None:
            raise ValueError(f"no compute resource {name!r} for piping {piping.id}")
        return compute_resource

    def inflate(self, node_info: GivenNodeInfo) -> WorkflowPluginInstanceTemplate:
        piping = self.get_piping(node_info["piping_id"])
        return WorkflowPluginInstanceTemplate(
            piping=piping,
            compute_resource=self.get_compute_resource(
                piping, node_info["compute_resource_name"]
            ),
            title=node_info["title"],
            params=self._reconcile_params(
                node_info["plugin_parameter_defaults"], piping
            ),
            cpu_limit=self._resolve_cpu(node_info.get("cpu_limit"), piping),
            memory_limit=self._resolve_memory(node_info.get("memory_limit"), piping),
            number_of_workers=self._resolve_int(
                node_info.get("number_of_workers"), piping.number_of_workers
            ),
            gpu_limit=self._resolve_int(node_info.get("gpu_limit"), piping.gpu_limit),
        )

    @staticmethod
    def _resolve_cpu(value: Any, piping: PluginPiping) -> Optional[int]:
        if value is None:
            return piping.cpu_limit
        return CPUInt(value)

    @staticmethod
    def _resolve_memory(value: Any, piping: PluginPiping) -> Optional[int]:
        if value is None:
            return piping.memory_limit
        return MemoryInt(value)

    @staticmethod
    def _resolve_int(
        value: Optional[int], piping_value: Optional[int]
    ) -> Optional[int]:
        return piping_value if value is None else value

    @classmethod
    def _reconcile_params(
        cls,
        plugin_parameter_defaults: List[GivenWorkflowPluginParameterDefault],
        piping: PluginPiping,
    ) -> Sequence[Tuple[PluginParameter, Any]]:
        piping_default_params: List[DefaultPipingParameter] = []
        piping_default_params.extend(list(piping.string_param.all()))
        piping_default_params.extend(list(piping.integer_param.all()))
        piping_default_params.extend(list(piping.float_param.all()))
        piping_default_params.extend(list(piping.boolean_param.all()))
        reconciled_params = (
            cls._reconcile_param(p, plugin_parameter_defaults)
            for p in piping_default_params
        )
        return [p for p in reconciled_params if p is not None]

    @staticmethod
    def _reconcile_param(
        default_param: DefaultPipingParameter,
        plugin_parameter_defaults: List[GivenWorkflowPluginParameterDefault],
    ) -> Optional[Tuple[PluginParameter, Any]]:
        plugin_param = default_param.plugin_param
        l = [d for d in plugin_parameter_defaults if d.get("name") == plugin_param.name]

        default_value = None
        if plugin_param.get_default() is not None:
            default_value = plugin_param.get_default().value

        if l:
            param_default = l[0]["default"]
            return plugin_param, param_default
        elif default_param.value != default_value:
            # if default piping parameter value is different from the plugin's
            # provided default (if any) then also create a new plg inst parameter
            return default_param.plugin_param, default_param.value
        return None
