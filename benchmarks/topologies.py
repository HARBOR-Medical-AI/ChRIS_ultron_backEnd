"""Pure topology builders.

Each builder returns a :class:`~benchmarks.models.Topology` — an ordered tuple of
:class:`~benchmarks.models.NodeSpec` (parents always precede children) plus the shape
params that produced it. No API calls happen here; the executor turns a Topology into
real plugin instances.
"""

from __future__ import annotations

from typing import Any

from .models import NodeSpec, PluginRole, Topology
from .units import to_dbg_params


def _root(file_count: int, file_size: str, key: str = "root") -> NodeSpec:
    return NodeSpec(
        key=key,
        role=PluginRole.FS,
        params=to_dbg_params(file_count, file_size),
        parents=(),
        output_files=file_count,
    )


def _ds(key: str, parent: NodeSpec, sleep_length: float) -> NodeSpec:
    # simpledsapp copies every input file to its output, its name prefixed
    params: dict = {"prefix": f"{key}_"}

    if sleep_length:
        # simpledsapp does time.sleep(int(value)): "60.0" crashes it, so emit an
        # integer string for integral values
        value = int(sleep_length) if float(sleep_length).is_integer() else sleep_length
        params["sleepLength"] = str(value)

    return NodeSpec(
        key=key,
        role=PluginRole.DS,
        params=params,
        parents=(parent.key,),
        output_files=parent.output_files,
    )


def _ts(
    key: str,
    parents: tuple[NodeSpec, ...],
    filters: tuple[str, ...] = (".*",),
    output_files: int | None = None,
) -> NodeSpec:
    # output_files defaults to all the parents' files (what '.*' keeps): a caller whose
    # filters keep fewer passes the count
    if output_files is None:
        output_files = sum(parent.output_files for parent in parents)

    return NodeSpec(
        key=key,
        role=PluginRole.TS,
        # the plugin usually runs with groupByInstance: each parent gets its own subdir
        # in the output, so same-named files from sibling branches cannot collide
        params={"filter": ",".join(filters), "groupByInstance": True},
        # CUBE pairs the filters with the parents in order. A parent past the last
        # filter is copied whole, so one '.*' covers every parent. The previous
        # instance must be one of the parents.
        parents=tuple(parent.key for parent in parents),
        output_files=output_files,
    )


def constant_data_filters(branches: int) -> tuple[str, ...]:
    """Return one ``filter`` regex per branch of a merge.

    Together they keep one copy of each file of the layer. From branch ``b`` they keep
    the files whose index ends in a digit ``d`` with ``d % branches == b``. Files are
    named by dbg-bigfiles as ``file-<n>.dat``, n from 0. The simpledsapp nodes only
    prefix the names. Branches past the tenth keep none (``(?!)`` matches nothing).

    CUBE runs ``re.search`` on an object's whole path, so each regex is anchored at the
    end: ``[.]dat$``, with ``[.]`` a literal dot. CUBE splits the parameter on commas,
    so no regex holds one.
    """
    if branches < 1:
        raise ValueError("branches must be >= 1")

    digits = [[d for d in range(10) if d % branches == b] for b in range(branches)]

    return tuple(
        f"[{''.join(map(str, kept))}][.]dat$" if kept else "(?!)" for kept in digits
    )


def build_linear(
    depth: int, file_count: int, file_size: str, sleep_length: float = 0
) -> Topology:
    """Build a chain: root -> ds -> ds -> ... (``depth`` downstream ds nodes)."""
    if depth < 1:
        raise ValueError("linear depth must be >= 1")

    nodes = [_root(file_count, file_size)]

    for i in range(depth):
        nodes.append(_ds(f"ds{i}", nodes[-1], sleep_length))

    return Topology(
        kind="linear",
        nodes=tuple(nodes),
        params={
            "depth": depth,
            "file_count": file_count,
            "file_size": file_size,
            "sleep_length": sleep_length,
        },
    )


def build_fanout_fanin(
    branches: int,
    file_count: int,
    file_size: str,
    sleep_length: float = 0,
    merges: int = 1,
) -> Topology:
    """Build a fan-out/fan-in: root -> [ds x branches] -> [ts x merges].

    Each ts merges all the branches.
    """
    if branches < 1:
        raise ValueError("branches must be >= 1")

    if merges < 1:
        raise ValueError("merges must be >= 1")

    root = _root(file_count, file_size)
    branch_nodes = tuple(_ds(f"b{b}", root, sleep_length) for b in range(branches))
    nodes = [root, *branch_nodes]

    for m in range(merges):
        nodes.append(_ts(f"merge{m}", branch_nodes))

    return Topology(
        kind="fanout_fanin",
        nodes=tuple(nodes),
        params={
            "branches": branches,
            "merges": merges,
            "file_count": file_count,
            "file_size": file_size,
            "sleep_length": sleep_length,
        },
    )


def build_layered_diamond(
    branches: int,
    layers: int,
    file_count: int,
    file_size: str,
    sleep_length: float = 0,
    constant_data: bool = False,
) -> Topology:
    """Build a layered diamond: root -> (fan-out ``branches`` -> merge) x ``layers``.

    Each merge collects every file of its branches, so the data grows by ``branches``
    at each layer (``diamond``). With ``constant_data`` each branch's filter keeps its
    share of the files (``constant_data_filters``), so every merge outputs
    ``file_count`` files. The layers then add work, not data (``diamond_constant``).
    """
    if branches < 1:
        raise ValueError("branches must be >= 1")

    if layers < 1:
        raise ValueError("layers must be >= 1")

    filters = constant_data_filters(branches) if constant_data else (".*",)
    merged_files = file_count if constant_data else None
    nodes = [_root(file_count, file_size)]
    layer_parent = nodes[0]

    for layer in range(layers):
        branch_nodes = tuple(
            _ds(f"l{layer}b{b}", layer_parent, sleep_length) for b in range(branches)
        )
        layer_parent = _ts(f"merge{layer}", branch_nodes, filters, merged_files)
        nodes += [*branch_nodes, layer_parent]

    return Topology(
        kind="diamond_constant" if constant_data else "diamond",
        nodes=tuple(nodes),
        params={
            "branches": branches,
            "layers": layers,
            "file_count": file_count,
            "file_size": file_size,
            "sleep_length": sleep_length,
        },
    )


def max_width(topology: Topology) -> int:
    """Return the most nodes of one topology that can run at once.

    That is the largest number at one depth (the longest path from the root). Every
    node of a depth here shares the parents of the others, so no two depths overlap
    and this is the exact bound.
    """
    depth: dict[str, int] = {}

    for node in topology.nodes:  # parents precede children
        depth[node.key] = 1 + max((depth[p] for p in node.parents), default=-1)

    widths: dict[int, int] = {}

    for d in depth.values():
        widths[d] = widths.get(d, 0) + 1
    return max(widths.values(), default=0)


def build(kind: str, params: Any) -> Topology:
    """Dispatch to a builder by topology kind using a ``ScenarioParams``-like object."""
    if kind == "linear":
        return build_linear(
            params.depth, params.file_count, params.file_size, params.sleep_length
        )
    if kind == "fanout_fanin":
        return build_fanout_fanin(
            params.branches,
            params.file_count,
            params.file_size,
            params.sleep_length,
            params.merges,
        )
    if kind in ("diamond", "diamond_constant"):
        return build_layered_diamond(
            params.branches,
            params.layers,
            params.file_count,
            params.file_size,
            params.sleep_length,
            constant_data=kind == "diamond_constant",
        )

    raise ValueError(f"unknown topology kind: {kind!r}")
