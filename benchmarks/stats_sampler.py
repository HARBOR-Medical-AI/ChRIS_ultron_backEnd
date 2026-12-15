"""Background resource sampler.

Reads every service and plugin-job container at a fixed rate. The one-shot stats reads
(a few milliseconds each) are made concurrently. When a ``BrokerClient`` is given, it
also reads the Celery queue depths on a timer of their own. The samples go into the
``MetricSink``.

A container's CPU is over the time since its previous reading. When that window was
too short for a figure, it is over the time since the one before. At the default
one-second tick it thus has the ~1 s window of Docker's own figure. Used as a context
manager so its lifetime is bound to a scenario:

    with StatsSampler(docker, sink, broker=broker) as sampler:
        ...run and poll the scenario...
    summary = sampler.summary()
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import replace
from typing import Callable

from .broker import STATUS_QUEUE, BrokerClient
from .docker_client import (
    ContainerRef,
    DockerClient,
    StatsRead,
    counters_went_back,
    resource_sample,
    short_window,
)
from .metrics import MetricSink
from .models import QueueSample, SamplerSummary


#: how ``environment.json`` names the sampling method, so bench-compare can tell runs
#: sampled this way from runs sampled another
METHOD = "one-shot reads, CPU between consecutive readings"

#: the share of a tick, from its start, that its reads may take before they count as
#: failed. The rest is left so that the next tick is not late.
READ_BUDGET = 0.8


def sampler_record(
    interval: float,
    queue_interval: float | None,
    workers: int,
    queues: tuple[str, ...] = (),
) -> dict:
    """Return the sampler's settings as ``environment.json`` records them.

    They include the Celery queues it read, so a run whose queues had other names gets
    other settings. CUBE renamed its queues in HARBOR-planning #152.
    """
    return {
        "method": METHOD,
        "interval_s": interval,
        "queue_interval_s": queue_interval,
        "workers": workers,
        "queues": list(queues),
    }


def next_slot(due: float, now: float, interval: float) -> tuple[float, int]:
    """Return when the tick after an ended one is due, and how many ticks that skips."""
    due += interval

    if now <= due:
        return due, 0

    # a tick that overran skips the slots it covered rather than running them back to
    # back
    skipped = int((now - due) // interval) + 1
    return due + skipped * interval, skipped


class FixedRate:
    """Run ``tick`` every ``interval`` seconds, start to start, in a thread of its own.

    It counts the ticks, the skipped ones, the longest and those that raised.
    """

    def __init__(
        self,
        interval: float,
        tick: Callable[[], None],
        *,
        name: str,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.interval = interval
        self.ticks = self.skipped = self.errors = 0
        self.longest = 0.0
        self._tick, self._name, self._clock = tick, name, clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
        self._thread.start()

    def stop(self, *, final_tick: bool | Callable[[], bool] = False) -> None:
        """Stop, waiting for a running tick to end.

        One more tick then runs in the calling thread when ``final_tick`` is true. A
        callable ``final_tick`` is called once the running tick ended, and the extra
        tick runs if it returns true.
        """
        self._stop.set()

        if self._thread is not None:
            self._thread.join()
            self._thread = None

        if final_tick() if callable(final_tick) else final_tick:
            self._run_tick()

    def _loop(self) -> None:
        due = self._clock()

        while not self._stop.is_set():
            self._run_tick()
            due, skipped = next_slot(due, self._clock(), self.interval)
            self.skipped += skipped
            self._stop.wait(max(0.0, due - self._clock()))

    def _run_tick(self) -> None:
        started = self._clock()
        try:
            self._tick()
        except Exception:  # noqa: BLE001 - counted, not fatal
            self.errors += 1
        finally:
            self.ticks += 1
            self.longest = max(self.longest, self._clock() - started)


class StatsSampler:
    def __init__(
        self,
        docker: DockerClient,
        sink: MetricSink,
        interval: float = 1.0,
        broker: BrokerClient | None = None,
        *,
        queue_interval: float = 0.5,
        workers: int = 8,
    ):
        self._docker = docker
        self._sink = sink
        self._broker = broker if broker is not None and broker.available else None
        self._interval = interval
        self._queue_interval = queue_interval
        self._workers = workers
        self._pool: ThreadPoolExecutor | None = None
        self._since: float | None = None

        self._resources = FixedRate(
            interval, self._sample_containers, name="stats-sampler"
        )
        self._queues = (
            FixedRate(queue_interval, self._sample_queues, name="queue-sampler")
            if self._broker is not None
            else None
        )

        self._last: dict[str, dict] = {}  # each container's last frame, by id
        self._baseline: dict[str, dict] = {}  # the frame its CPU is over
        self._started: dict[str, float] = {}  # its start time, once inspected
        self._reading: dict[str, Future] = {}  # reads still running past a tick
        self._jobs: set[str] = set()
        self._listed = True
        self._reads = self._failed = self._vanished = self._list_failures = 0
        self._busy = self._queue_failures = 0

    def start(self) -> StatsSampler:
        self._since = time.time()
        self._pool = ThreadPoolExecutor(self._workers, thread_name_prefix="stats-read")
        self._resources.start()

        if self._queues is not None:
            self._queues.start()
        return self

    def stop(self) -> None:
        """Stop both timers.

        The resources timer stops after a closing tick, so that the counters' window
        reaches the end of the workload. A tick still running is waited for first. The
        closing tick is skipped when the last tick could not list the containers: the
        engine is not answering. Nothing is recorded after this returns. Reads still
        hung on the engine are abandoned.
        """
        if self._queues is not None:
            self._queues.stop()

        self._resources.stop(final_tick=lambda: self._listed)

        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None

    def __enter__(self) -> StatsSampler:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def summary(self) -> SamplerSummary:
        queues = self._queues
        return SamplerSummary(
            interval_s=self._interval,
            queue_interval_s=self._queue_interval if queues is not None else None,
            ticks=self._resources.ticks,
            late_ticks=self._resources.skipped,
            max_tick_s=round(self._resources.longest, 3),
            reads=self._reads,
            failed_reads=self._failed,
            vanished=self._vanished,
            list_failures=self._list_failures + self._resources.errors,
            jobs_seen=len(self._jobs),
            queue_ticks=queues.ticks if queues is not None else 0,
            queue_late_ticks=queues.skipped if queues is not None else 0,
            queue_failures=self._queue_failures + (queues.errors if queues else 0),
            busy_skips=self._busy,
        )

    # -- ticks -------------------------------------------------------------------------

    def _sample_containers(self) -> None:
        began = time.monotonic()
        self._listed = False
        try:
            if not self._docker.available:  # nothing to read is not a clean tick
                raise RuntimeError(self._docker.unavailable_reason)
            refs = self._docker.sampled_containers()
        except Exception:  # noqa: BLE001 - counted
            self._list_failures += 1
            return
        self._listed = True

        # the reads run in the pool, and the tick waits for them READ_BUDGET of a tick
        # at most. A container whose read is still running is left out (counted) until
        # it ends. The samples are made and recorded here, in order.
        self._reading = {cid: f for cid, f in self._reading.items() if not f.done()}
        self._busy += sum(ref.id in self._reading for ref in refs)
        refs = [ref for ref in refs if ref.id not in self._reading]
        pool = self._pool
        if pool is None:  # never started: a tick needs the pool that start() makes
            return
        reads = {ref.id: pool.submit(self._read, ref) for ref in refs}
        budget = self._interval * READ_BUDGET - (time.monotonic() - began)
        done, late = wait(reads.values(), timeout=max(0.0, budget))

        for ref in refs:
            if reads[ref.id] not in done:
                self._reading[ref.id] = reads[ref.id]
                continue

            self._reads += 1
            try:
                self._record(ref, *reads[ref.id].result())
            except Exception:  # noqa: BLE001 - counted, not fatal
                self._failed += 1  # a frame it cannot read

        self._reads += len(late)
        self._failed += len(late)

        listed = {ref.id for ref in refs} | set(self._reading)
        for seen in (self._last, self._baseline, self._started):
            for cid in [cid for cid in seen if cid not in listed]:
                del seen[cid]

    def _read(self, ref: ContainerRef) -> tuple[float | None, StatsRead]:
        """Return a container's start time and a read of its stats."""
        started = self._started.get(ref.id)

        # an inspect the first time it is seen, and again until one succeeds
        if started is None:
            started = self._docker.started_at(ref.id)
        return started, self._docker.read_stats(ref.id)

    def _record(
        self, ref: ContainerRef, started: float | None, read: StatsRead
    ) -> None:
        self._remember_start(ref.id, started)

        if read.vanished:
            self._vanished += 1
            self._last.pop(ref.id, None)
            self._baseline.pop(ref.id, None)
            return

        if read.frame is None:
            self._failed += 1
            return

        # a restart keeps the id and starts the counters again from zero. The start
        # time is inspected again so that the rollups do not count across it.
        baseline = self._baseline.get(ref.id)

        if baseline is not None and counters_went_back(read.frame, baseline):
            started = self._docker.started_at(ref.id)
            self._remember_start(ref.id, started)
            baseline = None
            self._last.pop(ref.id, None)

        sample = resource_sample(
            replace(ref, started_at=started),
            read.frame,
            baseline,
            since=self._since,
            last=self._last.get(ref.id),
        )
        self._sink.record_resource(sample)
        self._last[ref.id] = read.frame

        # a window too short for a CPU figure keeps its start, so the next reading's
        # figure includes the CPU it covered
        if not short_window(read.frame, baseline, started, self._since):
            self._baseline[ref.id] = read.frame

        if ref.kind == "job":
            self._jobs.add(ref.id)

    def _remember_start(self, cid: str, started: float | None) -> None:
        # an inspect that failed is made again at the next tick
        if started is None:
            self._started.pop(cid, None)
        else:
            self._started[cid] = started

    def _sample_queues(self) -> None:
        broker = self._broker
        if broker is None:
            return
        depths = broker.depths()

        if not depths:
            self._queue_failures += 1
            return

        now = time.time()
        for queue, depth in depths.items():
            # the status queue's wait tells its expired checks from pending ones
            waited = (
                broker.oldest_wait(queue, now)
                if queue == STATUS_QUEUE and depth
                else None
            )
            self._sink.record_queue(QueueSample(now, queue, depth, waited))
