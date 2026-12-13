"""Shared data contracts for the benchmark harness.

These frozen/lightweight dataclasses are the *only* coupling between layers: pure
logic modules produce and consume them, adapters emit them, and the runner wires
the flow. Keeping the contracts here (and nowhere else) keeps every other module
small and independently testable.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


# --- plugin instance status vocabulary (mirrors chris_backend/plugininstances/enums.py)

ACTIVE_STATUSES: frozenset[str] = frozenset(
    {
        "created",
        "waiting",
        "copying",
        "scheduled",
        "started",
        "uploading",
        "registeringFiles",
    }
)

INACTIVE_STATUSES: frozenset[str] = frozenset(
    {"finishedSuccessfully", "finishedWithError", "cancelled"}
)

HARD_FAILURE_STATUSES: frozenset[str] = frozenset({"finishedWithError", "cancelled"})

#: phases whose *duration* we report (active phases, in order)
PHASE_ORDER: tuple[str, ...] = (
    "created",
    "waiting",
    "copying",
    "scheduled",
    "started",
    "uploading",
    "registeringFiles",
)


class PluginRole(str, enum.Enum):
    """The three plugin kinds the harness drives."""

    FS = "fs"  # dbg-bigfiles  — feed root, generates data
    DS = "ds"  # pl-simpledsapp — downstream node
    TS = "ts"  # pl-topologicalcopy — fan-in / merge


class Verdict(str, enum.Enum):
    PASS = "PASS"  # nosec B105 - classification label, not a credential
    DEGRADED = "DEGRADED"
    FAIL = "FAIL"


# --- topology shape (pure; no API ids) ------------------------------------------------


@dataclass(frozen=True)
class NodeSpec:
    """One logical node of a topology, before it is instantiated in CUBE.

    ``params`` carries only plugin-specific parameters (e.g. dbg-bigfiles total/size,
    simpledsapp sleepLength). Linkage params (``previous_id`` / ``plugininstances``)
    are derived by the executor from ``parents`` once real instance ids are known.
    ``output_files`` is how many files CUBE registers in the node's output once it
    finished successfully.
    """

    key: str
    role: PluginRole
    params: dict
    parents: tuple[str, ...] = ()  # logical keys; () for the FS root
    output_files: int = 0


@dataclass(frozen=True)
class Topology:
    kind: str  # "linear" | "fanout_fanin" | "diamond" | "diamond_constant"
    nodes: tuple[NodeSpec, ...]  # topological order: parents precede children
    params: dict  # shape params that generated it (for recording)

    @property
    def expected_files(self) -> int:
        """Count the files CUBE registers for a feed whose instances all succeeded."""
        return sum(node.output_files for node in self.nodes)


# --- instantiated references ----------------------------------------------------------


@dataclass(frozen=True)
class FeedRef:
    feed_id: int
    root_instance_id: int
    instance_ids: tuple[int, ...]


@dataclass(frozen=True)
class InstanceRef:
    """A created instance plus the logical node it came from and its parents' ids.

    The parents' ids seed timelines.
    """

    instance_id: int
    feed_id: int
    node_key: str
    role: PluginRole
    parent_ids: tuple[int, ...] = ()


# --- measurement events ---------------------------------------------------------------


@dataclass(frozen=True)
class RequestRecord:
    """One measured API call.

    ``status_code == 0`` means no HTTP response (timeout / connection error).
    """

    endpoint_class: str  # "create" | "poll" | "list" | "delete" | "health"
    method: str
    status_code: int
    latency_ms: float
    ok: bool
    t: float
    error: Optional[str] = None


@dataclass
class StatusTimeline:
    """Client-observed status history for one plugin instance.

    CUBE keeps no transition history (start/end dates are overwritten), so the poller
    records the wall-clock time each status was *first seen*. In ``history`` it records
    each change of the status it saw, in order. A status seen again after another is
    there twice. The resolution is the poll cadence.

    The feed and the parents are those the harness created it with, unknown for an
    unexpected one. ``error_code`` is the one the last read showed (CUBE's ``CODEnn``,
    blank for none). ``submitted`` says whether any read showed a pfcon response
    recorded for it (``raw``). If so, one of its jobs went out, which never happens to
    an instance cancelled from ``waiting``.
    """

    instance_id: int
    node_key: str
    role: Optional[PluginRole]  # None for instances the poller didn't expect
    first_seen: dict[str, float] = field(default_factory=dict)
    final_status: Optional[str] = None
    feed_id: Optional[int] = None
    parent_ids: tuple[int, ...] = ()
    error_code: str = ""
    history: list[tuple[str, float]] = field(default_factory=list)
    submitted: bool = False

    def observe(
        self, status: str, t: float, error_code: str = "", submitted: bool = False
    ) -> None:
        self.submitted = self.submitted or submitted
        if status and status not in self.first_seen:
            self.first_seen[status] = t
        if status:
            if not self.history or self.history[-1][0] != status:
                self.history.append((status, t))
            self.final_status = status
            self.error_code = error_code


@dataclass(frozen=True)
class ResourceSample:
    """One reading of a container at time ``t``.

    ``cpu_pct`` is the CPU it used over the ``cpu_window_s`` before ``t`` (100 = one
    core). It is ``None`` when the reading has no window of its own.
    ``docker_client.resource_sample`` says when: a service's first reading in a
    scenario, among others. The blkio counters and ``cpu_total_ns`` count from the
    container's start, ``started_at``. The sampler reads ``started_at`` again after a
    restart, because a restart keeps the container's id and starts its counters from
    zero.
    """

    t: float
    container: str
    kind: str  # "service" | "job"
    cpu_pct: Optional[float]
    mem_bytes: float
    mem_limit_bytes: float
    blkio_read_bytes: float = 0.0
    blkio_write_bytes: float = 0.0
    pids: int = 0
    cpu_window_s: Optional[float] = None
    cpu_total_ns: Optional[int] = None
    cpu_throttled_s: Optional[float] = None  # held back by its CPU limit in the window
    mem_anon_bytes: Optional[float] = None  # memory without the page cache
    started_at: Optional[float] = None


def _count(trouble: bool = False) -> Any:
    """Declare a count that a level's repeats add up."""
    # with trouble, any count above 0 means the sampling fell behind or failed
    return field(default=0, metadata={"rollup": "sum", "trouble": trouble})


@dataclass(frozen=True)
class SamplerSummary:
    """How a scenario's resource and queue sampling went.

    Its counts make a sampler that fell behind or failed show in the report, not hide in
    thinner numbers.

    - A late tick is a slot skipped (never run) because the tick before it overran.
    - A vanished container was removed or had exited between the listing and its read.
      Job churn does that all the time.
    - A busy skip is a container left out of a tick because its read from an earlier
      tick was still running.
    - A failed listing includes a tick that raised.
    """

    interval_s: float = field(metadata={"rollup": "first"})
    queue_interval_s: Optional[float] = field(metadata={"rollup": "first"})
    ticks: int = _count()
    late_ticks: int = _count(trouble=True)
    max_tick_s: float = field(default=0.0, metadata={"rollup": "max"})
    reads: int = _count()
    failed_reads: int = _count(trouble=True)
    vanished: int = _count()
    list_failures: int = _count(trouble=True)
    jobs_seen: int = _count()
    queue_ticks: int = _count()
    queue_late_ticks: int = _count(trouble=True)
    queue_failures: int = _count(trouble=True)
    busy_skips: int = _count(trouble=True)


def describe_sampler(record: dict) -> str:
    """Describe a run's sampler record in one line.

    The record is ``environment.json``'s ``sampler``. The report and bench-compare show
    it this way.
    """
    queues = (
        f"queues every {record['queue_interval_s']} s"
        if record.get("queue_interval_s")
        else "no queue timer"
    )
    return (
        f"{record.get('method')}: every {record.get('interval_s')} s, {queues}, "
        f"{record.get('workers')} workers"
    )


@dataclass(frozen=True)
class QueueSample:
    """Depth of one Celery broker queue at time ``t``, a backpressure indicator.

    For the ``status`` queue it also holds how long its oldest message had waited
    (``waited_s``). That is 0 when a worker took its last message between the two reads.
    It is ``None`` when the queue was empty or the message had no stamp of when CUBE
    published it.
    """

    t: float
    queue: str
    depth: int
    waited_s: Optional[float] = None


# --- scenario parameterization & results ----------------------------------------------


@dataclass(frozen=True)
class ScenarioParams:
    """Fully-resolved parameters for a single scenario run (one repeat)."""

    topology: str
    axis: str
    level: int
    file_count: int
    file_size: str
    depth: int
    branches: int
    layers: int
    merges: int
    feeds: int
    sleep_length: float
    poll_interval: float  # CUBE_CELERY_POLL_INTERVAL in effect (recorded)
    repeat_index: int = 0

    def scenario_id(self) -> str:
        return (
            f"{self.topology}_{self.axis}-{self.level}"
            f"_fc{self.file_count}_d{self.depth}_b{self.branches}"
            f"_L{self.layers}_feeds{self.feeds}_r{self.repeat_index}"
        )


@dataclass(frozen=True)
class Classification:
    verdict: Verdict
    criteria: tuple[str, ...] = ()


@dataclass
class PollResult:
    """Facts observed while polling a scenario's feeds to completion.

    Policy (PASS/DEGRADED/FAIL) is applied separately by ``classifier``.
    """

    timelines: list[StatusTimeline]
    makespan_s: Optional[float]
    terminal: bool
    hard_failures: tuple[str, ...]
    no_progress: bool
    timed_out: bool
    final_status_counts: dict[str, int]


@dataclass
class ScenarioResult:
    params: ScenarioParams
    classification: Classification
    makespan_s: Optional[float]
    feeds: list[FeedRef]
    timelines: list[StatusTimeline]
    red: dict
    resources: dict
    db_deltas: dict
    started_at: float
    ended_at: float
    queues: dict = field(default_factory=dict)  # broker queue depth rollup
    notes: list[str] = field(default_factory=list)
    # Postgres and db-container counter deltas per window (pg_stats.counter_windows)
    db_counters: dict = field(default_factory=dict)
    # the database's wait events per window (pg_waits.WaitSampler.record)
    waits: dict = field(default_factory=dict)
    sampler: Optional[SamplerSummary] = None
    # what the services' logs show from the scenario's start to its cleanup's end
    # (run_bench.log_evidence); {} when Docker could not tell
    logs: dict = field(default_factory=dict)
    # the cancellations only a lost update explains (metrics.cancel_evidence)
    cancels: dict = field(default_factory=dict)


@dataclass
class LevelResult:
    """Aggregate of the R repeats run at one escalation level."""

    topology: str
    axis: str
    level: int
    verdict: Verdict
    criteria: tuple[str, ...]
    repeats: list[ScenarioResult]


@dataclass(frozen=True)
class BreakingPoint:
    topology: str
    axis: str
    level: int
    criteria: tuple[str, ...]


# --- persisted runs (read side) -------------------------------------------------------


@dataclass(frozen=True)
class RunData:
    """A persisted benchmark run loaded read-only.

    ``results.load_run`` produces it and ``compare`` consumes it. ``levels`` keeps the
    tidy ``levels.jsonl`` row dicts: they are already the cross-run contract.
    """

    run_id: str
    path: Path
    environment: dict
    summary: dict
    levels: list[dict]
