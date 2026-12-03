"""
Tests for benchmarks.topologies — DAG builders for the topologies.
"""

import re

import pytest

from benchmarks.models import PluginRole
from benchmarks.topologies import (
    build,
    build_fanout_fanin,
    build_layered_diamond,
    build_linear,
    constant_data_filters,
)


# -- helpers ---------------------------------------------------------------------------

def _by_key(topo):
    return {n.key: n for n in topo.nodes}


# -- linear ----------------------------------------------------------------------------

def test_linear_shape_and_chain():
    topo = build_linear(depth=3, file_count=5, file_size="1KiB")
    
    assert topo.kind == "linear"
    assert len(topo.nodes) == 4              # root + 3 ds
    assert topo.nodes[0].role is PluginRole.FS
    assert topo.nodes[0].parents == ()

    # each ds chains to the previous node
    assert topo.nodes[1].parents == ("root",)
    assert topo.nodes[2].parents == ("ds0",)
    assert topo.nodes[3].parents == ("ds1",)
    assert all(n.role is PluginRole.DS for n in topo.nodes[1:])


def test_linear_root_encodes_file_count():
    topo = build_linear(depth=1, file_count=10, file_size="1KiB")
    assert topo.nodes[0].params == {"total": "10240B", "size": "1024B"}


# -- fan-out / fan-in ------------------------------------------------------------------

def test_fanout_fanin_shape():
    topo = build_fanout_fanin(branches=4, file_count=1, file_size="1KiB")
    nodes = _by_key(topo)
    assert len(topo.nodes) == 1 + 4 + 1      # root + 4 branches + 1 merge
    merge = nodes["merge0"]
    assert merge.role is PluginRole.TS
    assert set(merge.parents) == {"b0", "b1", "b2", "b3"}
    assert all(nodes[f"b{i}"].parents == ("root",) for i in range(4))


def test_sleep_length_emits_integer_string_for_integral_values():
    # simpledsapp does time.sleep(int(v)) — "60.0" would crash the plugin
    topo = build_linear(depth=1, file_count=1, file_size="1KiB", sleep_length=60.0)
    assert topo.nodes[1].params["sleepLength"] == "60"
    topo = build_linear(depth=1, file_count=1, file_size="1KiB", sleep_length=0.0)
    assert "sleepLength" not in topo.nodes[1].params


def test_merge_runs_with_group_by_instance():
    # the usual way pl-topologicalcopy is run; also keeps same-named files from
    # sibling branches from colliding in the merged output
    topo = build_fanout_fanin(branches=2, file_count=1, file_size="1KiB")
    merge = _by_key(topo)["merge0"]
    assert merge.params == {"filter": ".*", "groupByInstance": True}


def test_fanout_multiple_merges():
    topo = build_fanout_fanin(branches=2, file_count=1, file_size="1KiB", merges=3)
    merges = [n for n in topo.nodes if n.role is PluginRole.TS]
    assert len(merges) == 3
    assert all(set(m.parents) == {"b0", "b1"} for m in merges)


# -- layered diamond -------------------------------------------------------------------

def test_diamond_layers_linkage():
    topo = build_layered_diamond(branches=2, layers=2, file_count=1, file_size="1KiB")
    nodes = _by_key(topo)

    # root + layers * (branches + 1 merge)
    assert len(topo.nodes) == 1 + 2 * (2 + 1)

    # layer 0 branches hang off root; layer 1 branches hang off merge0
    assert nodes["l0b0"].parents == ("root",)
    assert nodes["l1b0"].parents == ("merge0",)
    assert set(nodes["merge1"].parents) == {"l1b0", "l1b1"}


def test_topological_order_parents_precede_children():
    topo = build_layered_diamond(branches=3, layers=2, file_count=2, file_size="1KiB")
    seen: set[str] = set()

    for node in topo.nodes:
        assert all(p in seen for p in node.parents), f"{node.key} before its parents"
        seen.add(node.key)


# -- dispatch --------------------------------------------------------------------------

def test_build_dispatch():
    class P:
        depth = branches = layers = merges = 2
        file_count = 1
        file_size = "1KiB"
        sleep_length = 0

    assert build("linear", P()).kind == "linear"
    assert build("fanout_fanin", P()).kind == "fanout_fanin"
    assert build("diamond", P()).kind == "diamond"
    assert build("diamond_constant", P()).kind == "diamond_constant"  # nosec B101 - pytest assertion


# -- constant-data diamond -------------------------------------------------------------


def _names(file_count, layer):
    # a path shaped like a merge input's at ``layer`` (the filters read only its end):
    # dbg-bigfiles' name, prefixed by a simpledsapp branch, under folders of the merges
    # before it
    folders = "/".join(f"merge{i}/data/l{i}b0_/data" for i in range(layer))
    return [
        f"home/bench/feeds/feed_1/{folders}/l{layer}b0_file-{n}.dat"
        for n in range(file_count)
    ]


@pytest.mark.parametrize("branches", [*range(1, 17), 32, 64])
def test_constant_data_filters_keep_each_file_once(branches):
    filters = constant_data_filters(branches)
    names = _names(1000, layer=2)

    assert len(filters) == branches  # nosec B101 - pytest assertion
    # CUBE splits the parameter on commas and keeps it in a 600-character field
    assert all("," not in f for f in filters)  # nosec B101 - pytest assertion
    assert len(",".join(filters)) <= 600  # nosec B101 - pytest assertion
    kept = [sum(1 for f in filters if re.search(f, name)) for name in names]
    assert kept == [1] * len(names)  # nosec B101 - pytest assertion


def test_constant_data_filters_past_the_tenth_branch_keep_nothing():
    filters = constant_data_filters(12)
    names = _names(100, layer=1)

    assert filters[10:] == ("(?!)", "(?!)")  # nosec B101 - pytest assertion
    assert not any(re.search(f, n) for f in filters[10:] for n in names)  # nosec B101 - pytest assertion


def test_constant_data_filters_reject_no_branches():
    with pytest.raises(ValueError):
        constant_data_filters(0)


def test_diamond_constant_pairs_each_branch_with_its_filter():
    topo = build_layered_diamond(
        branches=4, layers=2, file_count=10, file_size="1KiB", constant_data=True
    )
    merge = _by_key(topo)["merge1"]

    assert topo.kind == "diamond_constant"  # nosec B101 - pytest assertion
    # the executor lists the parents in this order, which CUBE pairs with the filters
    assert merge.parents == ("l1b0", "l1b1", "l1b2", "l1b3")  # nosec B101 - pytest assertion
    assert merge.params == {  # nosec B101 - pytest assertion
        "filter": "[048][.]dat$,[159][.]dat$,[26][.]dat$,[37][.]dat$",
        "groupByInstance": True,
    }
    assert merge.output_files == 10  # nosec B101 - pytest assertion


def test_diamond_constant_has_the_shape_of_the_diamond():
    constant = build_layered_diamond(3, 2, 5, "1KiB", constant_data=True)
    multiplying = build_layered_diamond(3, 2, 5, "1KiB")

    assert (
        [(n.key, n.role, n.parents) for n in constant.nodes]  # nosec B101 - pytest assertion
        == [(n.key, n.role, n.parents) for n in multiplying.nodes]
    )


# -- expected files --------------------------------------------------------------------
# The registered file counts of the raw runs (db_deltas.files_delta) follow these forms.


@pytest.mark.parametrize("depth,file_count", [(1, 1), (2, 10), (4, 100000)])
def test_linear_expected_files(depth, file_count):
    topo = build_linear(depth, file_count, "1KiB")
    assert topo.expected_files == file_count * (1 + depth)  # nosec B101 - pytest assertion


@pytest.mark.parametrize(
    "branches,merges,file_count", [(1, 1, 1000), (2, 1, 1), (64, 1, 1000), (4, 3, 10)]
)
def test_fanout_fanin_expected_files(branches, merges, file_count):
    topo = build_fanout_fanin(branches, file_count, "1KiB", merges=merges)
    expected = file_count * (1 + branches + merges * branches)
    assert topo.expected_files == expected  # nosec B101 - pytest assertion


@pytest.mark.parametrize(
    "branches,layers,file_count",
    [(1, 1, 1), (2, 2, 1), (4, 1, 10), (4, 4, 10), (4, 8, 10)],
)
def test_diamond_expected_files(branches, layers, file_count):
    topo = build_layered_diamond(branches, layers, file_count, "1KiB")
    grown = sum(branches**layer for layer in range(1, layers + 1))
    assert topo.expected_files == file_count * (1 + 2 * grown)  # nosec B101 - pytest assertion


def test_diamond_expected_files_match_a_measured_run():
    # diamond · layers = 8 registered 1,747,610 files (run 2026-09-17T072731Z)
    assert build_layered_diamond(4, 8, 10, "1KiB").expected_files == 1_747_610  # nosec B101 - pytest assertion


@pytest.mark.parametrize(
    "branches,layers,file_count", [(1, 1, 1), (4, 16, 10), (12, 2, 100)]
)
def test_diamond_constant_expected_files(branches, layers, file_count):
    topo = build_layered_diamond(
        branches, layers, file_count, "1KiB", constant_data=True
    )
    assert topo.expected_files == file_count * (1 + layers * (branches + 1))  # nosec B101 - pytest assertion
