"""Metric aggregation (pure math) and the thread-safe ``MetricSink``.

Adapters (``chris_api``, ``stats_sampler``) emit ``RequestRecord`` and
``ResourceSample`` events into a ``MetricSink``. The pure functions here roll those
into RED, makespan/phase and USE summaries, together with the poller's
``StatusTimeline``s. No I/O.
"""

from __future__ import annotations

import math
import os
import threading
from collections import defaultdict
from typing import Iterable, Mapping, Optional, Sequence

from .broker import STATUS_QUEUE
from .models import (
    PHASE_ORDER,
    QueueSample,
    RequestRecord,
    ResourceSample,
    StatusTimeline,
)


# --- statistics helpers ---------------------------------------------------------------


def percentile(values: list[float], p: float) -> float:
    """Return the linear-interpolated percentile (p in [0, 100]), 0.0 for no values."""
    if not values:
        return 0.0

    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]

    k = (len(xs) - 1) * (p / 100.0)
    lo, hi = math.floor(k), math.ceil(k)

    if lo == hi:
        return xs[int(k)]
    return xs[lo] * (hi - k) + xs[hi] * (k - lo)


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


# --- collection point -----------------------------------------------------------------


class MetricSink:
    """Thread-safe collection point for measurement events emitted by adapters."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: list[RequestRecord] = []
        self._resources: list[ResourceSample] = []
        self._queues: list[QueueSample] = []

    def record_request(self, r: RequestRecord) -> None:
        with self._lock:
            self._requests.append(r)

    def record_resource(self, s: ResourceSample) -> None:
        with self._lock:
            self._resources.append(s)

    def record_queue(self, s: QueueSample) -> None:
        with self._lock:
            self._queues.append(s)

    def requests(self) -> list[RequestRecord]:
        with self._lock:
            return list(self._requests)

    def resources(self) -> list[ResourceSample]:
        with self._lock:
            return list(self._resources)

    def queues(self) -> list[QueueSample]:
        with self._lock:
            return list(self._queues)


# --- RED (control plane) --------------------------------------------------------------


def red_rollup(
    records: Iterable[RequestRecord], exclude_classes: Iterable[str] = ("poll",)
) -> dict:
    """Roll up Rate/Errors/Duration per endpoint class, plus an overall summary.

    ``poll`` requests (the harness's own observation traffic) are excluded from the
    workload view by default so they don't pollute latency percentiles.
    """
    records = [r for r in records if r.endpoint_class not in set(exclude_classes)]
    by_class: dict[str, list[RequestRecord]] = defaultdict(list)

    for r in records:
        by_class[r.endpoint_class].append(r)

    classes = {}

    for cls, rs in by_class.items():
        lat = [r.latency_ms for r in rs]
        classes[cls] = {
            "count": len(rs),
            "errors": sum(1 for r in rs if not r.ok),
            "status_5xx": sum(1 for r in rs if r.status_code >= 500),
            "timeouts": sum(1 for r in rs if r.status_code == 0),
            "p50_ms": round(percentile(lat, 50), 1),
            "p95_ms": round(percentile(lat, 95), 1),
            "p99_ms": round(percentile(lat, 99), 1),
            "max_ms": round(max(lat), 1) if lat else 0.0,
        }

    span = _timespan(records)
    total = len(records)

    return {
        "by_class": classes,
        "total_requests": total,
        "errors": sum(1 for r in records if not r.ok),
        "status_5xx": sum(1 for r in records if r.status_code >= 500),
        "timeouts": sum(1 for r in records if r.status_code == 0),
        "requests_per_s": round(total / span, 2) if span > 0 else 0.0,
    }


def _timespan(records: list[RequestRecord]) -> float:
    ts = [r.t for r in records if r.t]
    return (max(ts) - min(ts)) if len(ts) >= 2 else 0.0


# --- makespan & phase decomposition (orchestration) -----------------------------------


def phase_durations(timeline: StatusTimeline) -> dict[str, float]:
    """Return the seconds spent in each active phase, from first-seen timestamps."""
    seen = timeline.first_seen
    ordered = [(s, seen[s]) for s in PHASE_ORDER if s in seen]

    # include the terminal status as the closing boundary for the last active phase
    terminal_t = terminal_ts(timeline)
    out: dict[str, float] = {}

    for i, (status, t0) in enumerate(ordered):
        t1 = ordered[i + 1][1] if i + 1 < len(ordered) else terminal_t

        if t1 is not None:
            out[status] = max(0.0, t1 - t0)
    return out


def terminal_ts(timeline: StatusTimeline) -> Optional[float]:
    finals = [
        timeline.first_seen[s]
        for s in ("finishedSuccessfully", "finishedWithError", "cancelled")
        if s in timeline.first_seen
    ]
    return min(finals) if finals else None


def instance_makespan(timeline: StatusTimeline) -> Optional[float]:
    if not timeline.first_seen:
        return None
    start = min(timeline.first_seen.values())
    end = terminal_ts(timeline)
    return (end - start) if end is not None else None


def timelines_rollup(timelines: list[StatusTimeline]) -> dict:
    """Roll up the timelines across instances.

    The rollup holds the per-phase and makespan distributions and the final-status
    counts. It also holds a max-concurrency (Little's Law) estimate.
    """
    phase_samples: dict[str, list[float]] = defaultdict(list)
    makespans: list[float] = []
    final_counts: dict[str, int] = defaultdict(int)

    for tl in timelines:
        for phase, dur in phase_durations(tl).items():
            phase_samples[phase].append(dur)

        ms = instance_makespan(tl)
        if ms is not None:
            makespans.append(ms)

        if tl.final_status:
            final_counts[tl.final_status] += 1

    phases = {
        phase: {
            "mean_s": round(_mean(v), 2),
            "p50_s": round(percentile(v, 50), 2),
            "p95_s": round(percentile(v, 95), 2),
        }
        for phase, v in phase_samples.items()
    }

    completed = sum(
        final_counts.get(s, 0)
        for s in ("finishedSuccessfully", "finishedWithError", "cancelled")
    )

    span = _timelines_span(timelines)
    throughput = round(completed / span, 3) if span > 0 else 0.0

    return {
        "instances": len(timelines),
        "phases": phases,
        "makespan_mean_s": round(_mean(makespans), 2),
        "makespan_p95_s": round(percentile(makespans, 95), 2),
        "final_status_counts": dict(final_counts),
        "max_concurrent_active": max_concurrent_active(timelines),
        "completed": completed,
        "throughput_per_s": throughput,
        # Little's Law sanity check: avg in-flight ≈ completion rate × mean time in
        # system; cross-check against max_concurrent_active
        "littles_law_avg_inflight": round(throughput * _mean(makespans), 2),
    }


#: the statuses of an instance that has not started any job yet
_NOT_STARTED = frozenset({"created", "waiting", "cancelled"})


def cancel_evidence(timelines: list[StatusTimeline]) -> dict:
    """Return the ids of two kinds of cancellation that only a lost update explains.

    See HARBOR-planning #152. Each list is sorted.

    * ``orphan_cancels``: instances cancelled before they were seen to run, although
      every parent finished successfully. They have no error code of their own and no
      job ever submitted. CUBE's cancellation of a waiting child does that when it read
      a parent as cancelled or failed. A stale write then moved that parent's status
      back to finished. A child that ran and failed between two scans is not counted,
      because it leaves a trace. A failed copy or submission carries the code of its
      failure. A registration that failed without one leaves the pfcon responses of its
      jobs (``submitted``).
    * ``masked_cancels``: instances seen cancelled that then showed another status. A
      stale write undid the cancellation, whether or not a later one cancelled them
      again. ``started`` → ``cancelled`` → ``started`` → ``cancelled`` thus counts
      once. An instance seen cancelled last alone is not counted: a descendant of a
      cancelled one, relabelled whatever its status. A timeline without its ``history``
      (an older record) is read in the order its statuses were first seen.
    """
    by_id = {tl.instance_id: tl for tl in timelines}
    orphans, masked = [], []

    for tl in timelines:
        seen = [
            status
            for status, _ in (
                tl.history or sorted(tl.first_seen.items(), key=lambda item: item[1])
            )
        ]

        if "cancelled" in seen and set(seen[seen.index("cancelled") :]) != {
            "cancelled"
        }:
            masked.append(tl.instance_id)

        if (
            tl.final_status != "cancelled"
            or tl.error_code
            or tl.submitted
            or not tl.parent_ids
            or set(tl.first_seen) - _NOT_STARTED
        ):
            continue

        parents = [by_id.get(p) for p in tl.parent_ids]

        if all(
            p is not None and p.final_status == "finishedSuccessfully" for p in parents
        ):
            orphans.append(tl.instance_id)
    return {"orphan_cancels": sorted(orphans), "masked_cancels": sorted(masked)}


def _timelines_span(timelines: list[StatusTimeline]) -> float:
    """Return the span from the first observed status to the last terminal one."""
    starts = [min(tl.first_seen.values()) for tl in timelines if tl.first_seen]
    ends = [e for e in (terminal_ts(tl) for tl in timelines) if e is not None]

    if not starts or not ends:
        return 0.0
    return max(ends) - min(starts)


def max_concurrent_active(timelines: list[StatusTimeline]) -> int:
    """Return the peak number of simultaneously-active instances.

    It sweeps the (created -> terminal) intervals.
    """
    events: list[tuple[float, int]] = []

    for tl in timelines:
        if not tl.first_seen:
            continue

        start = min(tl.first_seen.values())
        end = terminal_ts(tl)
        events.append((start, +1))
        events.append((end if end is not None else float("inf"), -1))

    events.sort()
    cur = peak = 0

    for _, delta in events:
        cur += delta
        peak = max(peak, cur)
    return peak


# --- broker queues --------------------------------------------------------------------

#: how long CUBE keeps a status check's message alive (CUBE_CELERY_PENDING_TTL, its
#: default in chris_backend/core/tasks.py). An older one stays in the queue until a
#: worker pops it and drops it, beside the check published again in its place.
PENDING_TTL_S = 60.0

#: how close to its expiry a check counts as expired already, since the check
#: published in its place may already be beside it. Its marker is set a moment before
#: its message is stamped, and the sampler rounds the wait to 0.1 s.
FRESH_MARGIN_S = 0.5


def pending_ttl_s(env: Optional[Mapping[str, str]] = None) -> float:
    """Return the status checks' lifetime in the run."""
    env = os.environ if env is None else env
    try:
        # CUBE_CELERY_PENDING_TTL as the envelope sets it for both the stack and the
        # harness, else its default
        return float(env.get("CUBE_CELERY_PENDING_TTL") or PENDING_TTL_S)
    except ValueError:
        return PENDING_TTL_S


def queue_rollup(
    samples: list[QueueSample], pending_ttl: float = PENDING_TTL_S
) -> dict:
    """Roll up the peak and mean depth per Celery queue.

    Sustained growth means the workers are the bottleneck for that queue's task class.

    The sampler reads the wait of the ``status`` queue's oldest message, so that queue
    also gets ``depth_peak_fresh``. That is its peak over the samples in which no
    message was within FRESH_MARGIN_S of outliving ``pending_ttl``. In such a sample
    the queue is empty, or its oldest message is younger than ``pending_ttl`` less
    FRESH_MARGIN_S. ``pending_ttl`` is the run's CUBE_CELERY_PENDING_TTL. The fresh
    peak is there to compare with the bound of one pending check per instance, which
    expired checks still in the list exceed. It is 0 when the queue was empty at every
    sample. It is left out when the queue held messages but no wait could be read
    (messages without CUBE's stamp).
    """
    by_queue: dict[str, list[QueueSample]] = defaultdict(list)

    for s in samples:
        by_queue[s.queue].append(s)

    rollup = {}

    for queue, queue_samples in by_queue.items():
        depths = [s.depth for s in queue_samples]
        rollup[queue] = {
            "depth_peak": max(depths),
            "depth_mean": round(_mean(depths), 1),
            "samples": len(depths),
        }

        if queue == STATUS_QUEUE and (
            max(depths) == 0 or any(s.waited_s is not None for s in queue_samples)
        ):
            fresh = [
                s.depth
                for s in queue_samples
                if s.depth == 0
                or (
                    s.waited_s is not None and s.waited_s < pending_ttl - FRESH_MARGIN_S
                )
            ]
            rollup[queue]["depth_peak_fresh"] = max(fresh, default=0)
    return rollup


# --- USE (resources) ------------------------------------------------------------------


def resource_rollup(samples: list[ResourceSample]) -> dict:
    """Roll up the readings of each container.

    Per container, the rollup holds:

    - peak and mean CPU% over the readings that have a CPU window (``None`` without
      one);
    - peak memory with and without the page cache;
    - the block I/O and CPU throttling in the scenario's window;
    - peak pids.
    """
    by_container: dict[str, list[ResourceSample]] = defaultdict(list)

    for s in samples:
        by_container[s.container].append(s)

    out = {}
    for container, ss in by_container.items():
        ss = sorted(ss, key=lambda s: s.t)
        cpu = [s.cpu_pct for s in ss if s.cpu_pct is not None]
        anon = [s.mem_anon_bytes for s in ss if s.mem_anon_bytes is not None]
        throttled = [s.cpu_throttled_s for s in ss if s.cpu_throttled_s is not None]

        out[container] = {
            "kind": ss[0].kind,
            "cpu_pct_peak": round(max(cpu), 1) if cpu else None,
            "cpu_pct_mean": round(_mean(cpu), 1) if cpu else None,
            "cpu_windows": len(cpu),
            "cpu_throttled_s": round(sum(throttled), 3) if throttled else None,
            "mem_bytes_peak": int(max(s.mem_bytes for s in ss)),
            "mem_anon_peak": int(max(anon)) if anon else None,
            # blkio counters are cumulative since the container started
            "blkio_read_bytes": counter_increase(ss, "blkio_read_bytes"),
            "blkio_write_bytes": counter_increase(ss, "blkio_write_bytes"),
            "pids_peak": max((s.pids for s in ss), default=0),
            "samples": len(ss),
        }
    return out


def counter_increase(samples: list[ResourceSample], counter: str) -> int:
    """Return how much a counter that runs from the container's start grew.

    The ``samples`` are time-ordered. The growth is the sum of the counter's increases
    between consecutive readings of one start. A pair across a restart is left out, so
    the counter's climb from zero is not counted from the value before it. The sampler
    reads the start time again after a restart, which tells the readings apart. A fall
    is never counted.
    """
    total = 0.0

    for before, after in zip(samples, samples[1:]):
        grew = getattr(after, counter) - getattr(before, counter)

        if after.started_at == before.started_at and grew > 0:
            total += grew
    return int(total)
