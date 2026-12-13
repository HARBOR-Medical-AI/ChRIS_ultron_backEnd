"""Low-level wrapper over the Docker SDK (against the mounted socket).

One small adapter reused by the stats sampler, the recovery routine and environment
collection. It has the same access pattern as the ``justfile`` recipe
``reap-plugin-instances``: ``docker.from_env()`` and label filters. Engine-agnostic: a
podman socket exposing the Docker API works too.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Iterator, Literal, cast

import docker
from docker.errors import APIError, ImageNotFound, NotFound
from docker.models.containers import Container
from docker.models.images import Image

from .models import ResourceSample


#: pfcon labels every plugin-job container with this (see docker-compose.yml JOB_LABELS)
JOB_LABEL = "org.chrisproject.miniChRIS=plugininstance"

#: run inside a container, it reads the container's own cgroup v2 files: each container
#: gets a private cgroup namespace. ``io.stat`` is what ``docker stats`` reports as
#: block I/O. The stats API leaves out the swap and OOM-kill counters.
CGROUP_COUNTERS_CMD = [
    "sh",
    "-c",
    "cat /sys/fs/cgroup/io.stat; "
    "grep -E '^(pswpin|pswpout) ' /sys/fs/cgroup/memory.stat; "
    "grep '^oom_kill ' /sys/fs/cgroup/memory.events",
]

_CGROUP_KEYS = ("pswpin", "pswpout", "oom_kill")

#: the cgroup counters' identity: when it differs between two readings the container
#: restarted in between and its counters started again from zero
CONTAINER_START_KEY = "cgroup_container_started_at"


@dataclass(frozen=True)
class ContainerRef:
    """What a resource sample needs to know about a container.

    That is its id, the name its samples go under, its kind and when it started. The
    name is the compose service, or the container's own name for a plugin job. The
    start is in epoch seconds, ``None`` when unknown.
    """

    id: str
    name: str
    kind: str  # "service" | "job"
    started_at: float | None


@dataclass(frozen=True)
class StatsRead:
    """The outcome of one stats read.

    It is the frame, or a container that vanished between the listing and the read, or
    the error of a read that failed. A vanished container was removed, or exited: its
    frame has the zero read time.
    """

    frame: dict | None = None
    vanished: bool = False
    error: str | None = None


class DockerClient:
    """Docker access for sampling, recovery and the environment.

    It degrades to a no-op if the socket is unavailable (e.g. a non-root container on
    Docker Desktop). The rest of the harness still runs: resource sampling and recovery
    are best-effort by design. ``timeout`` bounds each call (docker-py's default is
    60 s).
    """

    def __init__(
        self,
        project: str | None = None,
        *,
        job_label: str = JOB_LABEL,
        exclude_services: tuple[str, ...] = (),
        timeout: float | None = None,
    ):
        self.project = project
        self.job_label = job_label
        self.exclude_services = exclude_services
        self._docker: docker.DockerClient | None = None
        self.unavailable_reason: str | None = None

        try:
            # docker-py takes a float, which its stubs leave out
            client = (
                docker.from_env(timeout=timeout)  # type: ignore[arg-type]
                if timeout
                else docker.from_env()
            )
            client.ping()
            self._docker = client
        except Exception as exc:  # noqa: BLE001 - no engine, or one that does not answer
            self.unavailable_reason = str(exc)

    @property
    def available(self) -> bool:
        return self._docker is not None

    @property
    def _client(self) -> docker.DockerClient:
        """Return the engine's client, or raise when no engine answered."""
        if self._docker is None:
            raise RuntimeError(f"no container engine: {self.unavailable_reason}")
        return self._docker

    # -- container discovery ---------------------------------------------------------

    def _service_filter(self) -> dict:
        """Return the label filter of the stack's containers."""
        if self.project:
            return {"label": f"com.docker.compose.project={self.project}"}
        # without a compose project, any compose service's container
        return {"label": "com.docker.compose.service"}

    def service_containers(self, all_states: bool = False) -> list[Container]:
        """Return the stack's running service containers, or all with ``all_states``.

        With it the list has those that have stopped too: a worker that exited still has
        its log.
        """
        if not self._docker:
            return []

        # a container removed while the listing inspects it is left out, not an error
        listed = self._docker.containers.list(
            all=all_states, filters=self._service_filter(), ignore_removed=True
        )
        return [
            c
            for c in listed
            if c.labels.get("com.docker.compose.service") not in self.exclude_services
        ]

    def job_containers(self, all_states: bool = False) -> list[Container]:
        if not self._docker:
            return []
        return self._docker.containers.list(
            all=all_states, ignore_removed=True, filters={"label": self.job_label}
        )

    def find_service(self, service: str) -> Container | None:
        for c in self.service_containers():
            if c.labels.get("com.docker.compose.service") == service:
                return c
        return None

    # -- sampling --------------------------------------------------------------------

    def read_stats(self, container_id: str) -> StatsRead:
        """Read a container's stats once, without ever raising.

        A one-shot read takes a few milliseconds, where a plain read waits 1-2 s for
        Docker's collector.
        """
        try:
            frame = self._client.api.stats(container_id, stream=False, one_shot=True)
        except NotFound:
            return StatsRead(vanished=True)
        except APIError as exc:
            # Podman answers 409 for a container that is no longer running, where Docker
            # gives a frame with the zero read time
            if exc.status_code == 409:
                return StatsRead(vanished=True)
            return StatsRead(error=str(exc))
        except Exception as exc:  # noqa: BLE001 - counted, not raised
            return StatsRead(error=str(exc))

        if _rfc3339(frame.get("read")) is None:  # it exited after the listing
            return StatsRead(vanished=True)
        return StatsRead(frame=frame)

    def sampled_containers(self) -> list[ContainerRef]:
        """Return the running service and plugin-job containers to sample.

        Each comes once, though one that carries both kinds of label is in both
        listings. Unlike ``service_containers``, the listings inspect nothing, because
        an inspect waits on any container being started or removed. Each ref's
        ``started_at`` is unknown until ``started_at()`` reads it.
        """
        if not self._docker:
            return []

        refs = {}
        for listed in (
            self._docker.api.containers(filters=self._service_filter()),
            self._docker.api.containers(filters={"label": self.job_label}),
        ):
            for c in listed:
                labels = c.get("Labels") or {}
                service = labels.get("com.docker.compose.service")
                # a job is named for itself, even from an image that carries compose
                # labels
                job = self.job_label.split("=")[0] in labels

                if not job and service in self.exclude_services:
                    continue

                name = (c.get("Names") or ["/" + c["Id"][:12]])[0].lstrip("/")
                refs[c["Id"]] = ContainerRef(
                    id=c["Id"],
                    name=service if service and not job else name,
                    kind="job" if job else "service",
                    started_at=None,
                )
        return list(refs.values())

    def started_at(self, container_id: str) -> float | None:
        """Return when a container started, in epoch seconds, as an inspect tells it."""
        # None when the inspect fails or the container has not started
        try:
            state = self._client.api.inspect_container(container_id).get("State") or {}
        except Exception:  # noqa: BLE001 - best effort
            return None
        return _rfc3339(state.get("StartedAt"))

    # -- ops -------------------------------------------------------------------------

    def logs(
        self,
        container: Container,
        tail: int | Literal["all"] = 200,
        since: float | None = None,
    ) -> str:
        """Return the container's last log lines, after an epoch time if given."""
        # since keeps the lines written after that epoch time, and tail the last of
        # those ("all" keeps every one)
        try:
            log: bytes = container.logs(tail=tail, since=since)
            return log.decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - best effort
            return f"<could not read logs: {exc}>"

    def log_volume(
        self,
        container: Container,
        since: float,
        needle: bytes | None = None,
    ) -> tuple[int, list[bytes]]:
        """Count the bytes the container logged since the epoch time ``since``.

        Also return the logged lines that hold ``needle``. The log is read as a stream
        so that a log of gigabytes is never held whole. Raises when the engine cannot
        give the log.
        """
        size = 0
        matches = []
        tail = b""  # an unfinished last line, kept until its end arrives

        for chunk in container.logs(stream=True, follow=False, since=since):
            size += len(chunk)

            if needle:
                lines = (tail + chunk).split(b"\n")
                tail = lines.pop()
                matches += [line for line in lines if needle in line]

        if needle and needle in tail:
            matches.append(tail)
        return size, matches

    def reap_jobs(self) -> int:
        removed = 0
        for c in self.job_containers(all_states=True):
            with contextlib.suppress(Exception):  # best effort
                c.remove(force=True)
                removed += 1
        return removed

    def exec_in_service(self, service: str, cmd: list) -> tuple[int, str]:
        """Run a command inside a service container; (-1, reason) when unavailable."""
        container = self.find_service(service)

        if container is None:
            return -1, f"service {service!r} not running"
        return _exec(container, cmd)

    def exec_stream(self, service: str, cmd: list) -> Iterator[bytes]:
        """Start a command in a service container and stream its output as it comes."""
        container = self.find_service(service)

        if container is None:
            raise RuntimeError(f"service {service!r} not running")
        # stdout and stderr together, in chunks (a line may span two), until the command
        # ends. The engine raises its own error when it refuses. With stream=True the
        # output is an iterator, which the stubs cannot tell.
        return cast(Iterator[bytes], container.exec_run(cmd, stream=True).output)

    def cgroup_counters(self, service: str) -> dict:
        """Read the counters of a service container's cgroup since it started.

        * ``cgroup_write_bytes``: bytes written to disk.
        * ``cgroup_pswpout`` and ``cgroup_pswpin``: pages swapped out and in.
        * ``cgroup_oom_kill``: the OOM kills.
        * ``CONTAINER_START_KEY``: the container's start time.

        Only the counters that could be read are present, so ``{}`` when none could.
        """
        container = self.find_service(service)

        if container is None:
            return {}

        code, out = _exec(container, CGROUP_COUNTERS_CMD)
        counters = {} if code == -1 else parse_cgroup_counters(out)

        if counters:
            counters[CONTAINER_START_KEY] = (container.attrs.get("State") or {}).get(
                "StartedAt"
            )
        return counters

    def service_limits(self) -> dict:
        """Return the engine's resource limits on each running service container.

        They are ``cpus``, ``mem_limit``, ``memswap_limit`` and ``shm_size``. Each is
        ``None`` when unset. The last three are in bytes, and a ``memswap_limit`` of -1
        is unlimited swap.
        """
        limits = {}

        for container in self.service_containers():
            host = container.attrs.get("HostConfig", {}) or {}
            service = service_name(container)

            limits[service] = {
                "cpus": _cpus(host),
                "mem_limit": host.get("Memory") or None,
                "memswap_limit": host.get("MemorySwap") or None,
                "shm_size": host.get("ShmSize") or None,
            }
        return limits

    #: the services whose command line a run records: CUBE's Celery workers and beat
    CELERY_SERVICE_PREFIXES = ("worker-", "celery-")

    def service_commands(self) -> dict:
        """Return the command line each running Celery container was started with."""
        # its concurrency and its queues, as the engine applied them rather than as an
        # environment variable asked
        return {
            service_name(c): (c.attrs.get("Config", {}) or {}).get("Cmd")
            for c in self.service_containers()
            if service_name(c).startswith(self.CELERY_SERVICE_PREFIXES)
        }

    def service_env(self, service: str) -> dict:
        """Return a service container's environment variables (e.g. POSTGRES_USER)."""
        container = self.find_service(service)
        if container is None:
            return {}

        env = container.attrs.get("Config", {}).get("Env", []) or []
        return dict(item.split("=", 1) for item in env if "=" in item)

    #: seconds a restarted service has to stop before it is killed. It is above the soft
    #: shutdown of the registration workers (docker-compose.yml worker-register and
    #: worker-heavy), which gives the broker their running late-acknowledged tasks back.
    RESTART_TIMEOUT_S = 30

    def restart_service(self, service: str) -> bool:
        c = self.find_service(service)
        if c is None:
            return False
        try:
            c.restart(timeout=self.RESTART_TIMEOUT_S)
            return True
        except Exception:  # noqa: BLE001
            return False

    def info(self) -> dict:
        try:
            info: dict = self._client.info()
            return info
        except Exception:  # noqa: BLE001
            return {}

    def version(self) -> dict:
        try:
            version: dict = self._client.version()
            return version
        except Exception:  # noqa: BLE001
            return {}

    def image_info(self, ref: str | None) -> dict | None:
        """Return the local image an image reference resolves to (``image_record``).

        ``None`` when it is not present or Docker is unavailable. ``{"error": ...}``
        when Docker could not tell.
        """
        if not self._docker or not ref:
            return None

        try:
            return image_record(self._docker.images.get(ref))
        except ImageNotFound:
            return None
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            return {"error": str(exc)}


def service_name(container: Container) -> str:
    """Return the compose service a container runs, or else its own name."""
    service: str | None = container.labels.get("com.docker.compose.service")
    return service if service is not None else (container.name or "")


def image_record(image: Image) -> dict:
    """Return what identifies a local image.

    That is its id, the digests it is known by (sorted) and its architecture. The id of
    one image differs between image stores (overlay2, containerd). The digest of a
    pulled image does not. On overlay2 only a pulled image has digests. On containerd
    a local build has one of its own.
    """
    attrs = getattr(image, "attrs", None) or {}
    return {
        "image_id": image.id,
        "repo_digests": sorted(attrs.get("RepoDigests") or []),
        "architecture": attrs.get("Architecture"),
    }


#: the shortest window between two readings that gives a CPU figure. A scenario's
#: closing tick comes anywhere after a regular one. Its shorter window would read a
#: service's burst on the 2 s beat as larger than the peaks' 1 s windows do.
MIN_CPU_WINDOW_S = 0.75
#: the shortest window since a container's start that gives one: a plugin job lives a
#: second or two, and is read once or twice
MIN_START_WINDOW_S = 0.25


def resource_sample(
    ref: ContainerRef,
    frame: dict,
    previous: dict | None,
    *,
    since: float | None = None,
    last: dict | None = None,
) -> ResourceSample:
    """Return the sample of a one-shot stats ``frame``.

    A one-shot frame has no usable precpu, so its CPU is over the time since
    ``previous``. This earlier frame of the container comes from the same sampler. It is
    the last one whose window gave a figure, so that no CPU goes unreported. A window
    shorter than ``MIN_CPU_WINDOW_S`` gives no figure.

    Without ``previous``, a container that started after ``since`` gets its CPU since
    its start. This window must last ``MIN_START_WINDOW_S`` at least. So even a plugin
    job living a second or two gets a figure. Any other container gets none.
    ``since`` is when sampling began, in epoch seconds.

    The throttling is over the time since ``last`` (``previous`` when not given), so
    two readings never count the same throttling. ``last`` is the container's frame
    just before this one.
    """
    cpu, window, _ = _cpu_since(frame, previous, ref.started_at, since)
    mem = frame.get("memory_stats") or {}
    stats = mem.get("stats") or {}
    anon = stats.get("anon", stats.get("rss"))  # cgroup v2, v1
    read, written = _blkio(frame)

    # read_stats refuses a frame without a read time
    t = _rfc3339(frame.get("read"))
    if t is None:
        raise ValueError("a stats frame without a read time")
    return ResourceSample(
        t=t,
        container=ref.name,
        kind=ref.kind,
        cpu_pct=cpu,
        mem_bytes=float(mem.get("usage", 0) or 0),
        mem_limit_bytes=float(mem.get("limit", 0) or 0),
        blkio_read_bytes=read,
        blkio_write_bytes=written,
        pids=int((frame.get("pids_stats") or {}).get("current", 0) or 0),
        cpu_window_s=window,
        cpu_total_ns=_cpu_total(frame),
        cpu_throttled_s=_throttled_s(frame, last if last is not None else previous),
        mem_anon_bytes=float(anon) if anon is not None else None,
        started_at=ref.started_at,
    )


def short_window(
    frame: dict, previous: dict | None, started_at: float | None, since: float | None
) -> bool:
    """Tell whether a frame gives no CPU figure only because its window is too short."""
    # the reading after it should then be over the same window's start, previous
    return _cpu_since(frame, previous, started_at, since)[2]


def counters_went_back(frame: dict, previous: dict) -> bool:
    """Tell whether a container restarted between two of its frames."""
    # its CPU counter fell: a restart keeps the id and starts the counters from zero
    total, total0 = _cpu_total(frame), _cpu_total(previous)
    return total is not None and total0 is not None and total < total0


def _cpu_since(
    frame: dict, previous: dict | None, started_at: float | None, since: float | None
) -> tuple[float | None, float | None, bool]:
    """Return CPU % and its window in seconds, as ``resource_sample`` says.

    The pair is ``(None, None)`` without a figure. The third value tells whether that
    window was too short for a figure.
    """
    t, total = _rfc3339(frame.get("read")), _cpu_total(frame)

    if t is None or total is None:
        return None, None, False

    if previous is not None:
        t0, total0 = _rfc3339(previous.get("read")), _cpu_total(previous)

        # counters that went backwards: a restart, which the sampler meets by inspecting
        # the start time again
        if t0 is None or total0 is None or t <= t0 or total < total0:
            return None, None, False
        began, used, shortest = t0, total - total0, MIN_CPU_WINDOW_S
    elif started_at is not None and since is not None and since <= started_at < t:
        began, used, shortest = started_at, total, MIN_START_WINDOW_S
    else:
        return None, None, False

    window = t - began
    if window < shortest:
        return None, None, True

    # over the daemon's nanosecond clock. Docker's own formula divides by the host's CPU
    # time, which /proc/stat counts in 10 ms ticks: too coarse for a short window.
    return round(used / (window * 1e9) * 100.0, 2), round(window, 3), False


def _cpu_total(frame: dict) -> int | None:
    total = ((frame.get("cpu_stats") or {}).get("cpu_usage") or {}).get("total_usage")
    return int(total) if total is not None else None


def _throttled_s(frame: dict, previous: dict | None) -> float | None:
    """Return the seconds the container's CPU limit held it back since ``previous``."""

    def throttled(f: dict) -> int | None:
        data = (f.get("cpu_stats") or {}).get("throttling_data") or {}
        value = data.get("throttled_time")
        return int(value) if value is not None else None

    if previous is None:
        return None

    now, before = throttled(frame), throttled(previous)
    if now is None or before is None or now < before:
        return None
    return round((now - before) / 1e9, 3)


_RFC3339 = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$")


def _rfc3339(value: str | None) -> float | None:
    """Return one of Docker's timestamps as epoch seconds.

    The timestamps are RFC 3339 with nanoseconds. ``None`` for the zero time, which
    Docker gives a container that is not running, or for anything else.
    """
    text = value or ""
    match = _RFC3339.match(text)

    if not match or text.startswith("0001-01-01"):
        return None

    whole, fraction, zone = match.groups()
    seconds = datetime.fromisoformat(whole + ("+00:00" if zone == "Z" else zone))
    return seconds.timestamp() + float(f"0.{fraction or 0}")


def _exec(container: Container, cmd: list) -> tuple[int, str]:
    try:
        code, output = container.exec_run(cmd)
        text = output.decode("utf-8", "replace") if isinstance(output, bytes) else ""
        return (-1 if code is None else code), text
    except Exception as exc:  # noqa: BLE001 - best effort
        return -1, str(exc)


def _cpus(host: dict) -> float | None:
    """Return a container's CPU limit, as Docker or Podman reports it."""
    if host.get("NanoCpus"):  # what Docker sets
        return float(host["NanoCpus"]) / 1e9

    # Podman can report the same limit as a CFS quota over its period
    quota, period = host.get("CpuQuota") or 0, host.get("CpuPeriod") or 0
    return quota / period if quota > 0 and period > 0 else None


def parse_cgroup_counters(text: str) -> dict:
    """Parse the output of ``CGROUP_COUNTERS_CMD``.

    It reads ``io.stat`` lines (``<major:minor> wbytes=N ...``, summed over devices).
    It reads ``<key> <value>`` lines from ``memory.stat`` and ``memory.events``.
    Anything else is ignored.
    """
    counters: dict[str, int] = {}
    written = None

    for line in text.splitlines():
        fields = line.split()

        if fields and ":" in fields[0]:  # io.stat: one line per device
            for item in fields[1:]:
                key, _, value = item.partition("=")

                if key == "wbytes" and value.isdigit():
                    written = (written or 0) + int(value)

        elif len(fields) == 2 and fields[0] in _CGROUP_KEYS and fields[1].isdigit():
            counters[f"cgroup_{fields[0]}"] = int(fields[1])

    if written is not None:
        counters["cgroup_write_bytes"] = written
    return counters


def _blkio(stats: dict) -> tuple[float, float]:
    read = write = 0.0

    for entry in stats.get("blkio_stats", {}).get("io_service_bytes_recursive") or []:
        op = entry.get("op", "").lower()

        if op == "read":
            read += entry.get("value", 0)
        elif op == "write":
            write += entry.get("value", 0)
    return read, write
