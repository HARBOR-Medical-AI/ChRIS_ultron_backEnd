"""The shared cache and the coordination helpers built on it.

``CACHES['default']`` is Django's ``RedisCache`` on a Redis-protocol server of its own.
In the compose stacks it is ``chris-cache``, a Dragonfly apart from the Celery broker's.
It evicts when it is full and starts empty after a restart. So whatever it holds may go
missing at any time. All coordination keys created by these helpers expire
automatically. Do not call cache.clear(): it deletes every key in this cache's Redis
logical database, not just keys with this application's prefix (Redis/Dragonfly
FLUSHDB). The settings take the server from a URL (``CACHE_URL`` in production). They
move its credentials into ``OPTIONS`` with ``split_credentials``.

The helpers, all safe to call from any thread or process:

- ``acquire_lock`` / ``release_lock``: a lock held until released or for ``ttl`` seconds
- ``mark_once`` / ``clear_mark``: true for the first caller in a window of ``ttl``
  seconds
- ``acquire_slot`` / ``release_slot``: a bounded counter, at most ``ceiling`` leases of
  ``ttl`` seconds each, so a lease its holder never releases frees itself

``acquire_lock`` returns a ``Lease``, or None when another holder has the lock. A
release returns whether this call freed the lock or slot. A lock that has expired and
changed hands since is not freed.

They fail open. When the cache does not answer or refuses a command, they go ahead as
if it had granted it. An acquire then returns a degraded ``Lease``: the caller goes
ahead as if it held the lock. So whatever a lock or marker guards must stay correct
when it runs twice. When the cache does not answer, they also log the degraded mode,
again every few minutes while it lasts. They stop trying for a few seconds. Then one
call tries it while the others keep skipping it. A release or a clear that cannot reach
the cache is kept. Once the cache answers again, the process's next helper calls replay
it, a bounded batch each. A process that makes no further call leaves it to its TTL.
"""

import contextlib
import logging
import math
import os
import re
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit

import redis
from redis.commands.core import Script
from django.core.cache import caches
from django.core.cache.backends.redis import RedisCache, RedisCacheClient
from django.core.exceptions import ImproperlyConfigured
from django.core.signals import setting_changed
from django.dispatch import receiver
from django.utils.module_loading import import_string


logger = logging.getLogger(__name__)

#: the longest lease, lock or marker the helpers accept, in seconds
MAX_TTL = 7 * 24 * 3600

#: the longest socket timeout the start-up check accepts in a cache URL, in seconds (the
#: settings set 0.5 s; a query string overrides them)
MAX_SOCKET_TIMEOUT = 5.0

# The scripts return integers only and stay within Lua 5.1 (real Redis) as well as the
# 5.4 that Dragonfly runs. Dragonfly runs a script only on the keys it declares.
_RELEASE_LOCK = Script(
    None,  # type: ignore[arg-type]  # each call names its client
    b"""
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
""",
)

# A sorted set of leases, scored by their expiry in server milliseconds. Drop the
# expired ones, and admit when fewer than the ceiling (ARGV[1]) are left. Keep the set
# as long as its longest lease.
_ACQUIRE_SLOT = Script(
    None,  # type: ignore[arg-type]  # each call names its client
    b"""
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
  return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[3])
local last = redis.call('ZRANGE', KEYS[1], -1, -1, 'WITHSCORES')
redis.call('PEXPIREAT', KEYS[1], last[2])
return 1
""",
)

# both, for the start-up check to load whatever replaces the names above in a test
_SCRIPTS = (_RELEASE_LOCK, _ACQUIRE_SLOT)

# the cache does not answer: a connection or a reply failed, or timed out
_UNREACHABLE = (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)

# what _call returns instead of a reply: nothing was sent or no usable reply came back
_SKIPPED = object()
_FAILED = object()

# the operation a kept release replays, by its kind, as the live call names it
_RELEASE_OPS = {"lock": "release_lock", "slot": "release_slot", "mark": "clear_mark"}


@dataclass(frozen=True)
class Lease:
    """A lock or slot this process acquired.

    ``degraded`` is true when the cache did not answer the acquire or refused it. The
    caller then goes ahead without the guarantee. ``token`` is None when the acquire
    sent nothing, the helpers being in their pause after a failure. Otherwise the
    release removes the lease by its token. That also covers a write the server applied
    after its reply timed out.
    """

    kind: str  # 'lock' or 'slot'
    key: str
    token: int | None
    degraded: bool = False


def acquire_lock(name, ttl):
    """Take an expiring named lock, and return a Lease or None if another holds it."""
    px = _milliseconds(ttl)
    key = _cache().make_key(f"lock:{name}")
    token = _new_token()
    reply = _call("acquire_lock", lambda client: client.set(key, token, nx=True, px=px))
    return _lease("lock", key, token, reply)


def release_lock(lease):
    """Release a lock unless it changed hands, and return whether this call freed it."""
    return _release(lease, "lock")


def mark_once(key, ttl, token=None):
    """Return whether this is the first call for ``key`` in the last ``ttl`` seconds.

    The window starts over at a ``clear_mark``. It returns true when the cache does not
    answer or refuses the command. With a ``token`` (a string) the mark is that
    token's: ``clear_mark`` clears it only with it.
    """
    px = _milliseconds(ttl)
    cache_key = _cache().make_key(f"mark:{key}")
    value = 1 if token is None else token
    reply = _call(
        "mark_once", lambda client: client.set(cache_key, value, nx=True, px=px)
    )
    return reply is _SKIPPED or reply is _FAILED or bool(reply)


def clear_mark(key, token=None):
    """Clear a mark, so that the next ``mark_once`` for its key returns true."""
    # With a token, it clears the mark only if mark_once set it with that token. A later
    # caller's mark stays.
    clear = ("mark", _cache().make_key(f"mark:{key}"), token)
    # An outage keeps a clear for replay, with its token if it has one. One without a
    # token may then end a window that another caller opened after the outage. That
    # caller's work then runs twice at worst.
    _call("clear_mark", lambda client: _apply(client, *clear), defer=clear)


def acquire_slot(name, ceiling, ttl):
    """Take one of the ``ceiling`` slots of ``name`` for at most ``ttl`` seconds.

    ``release_slot`` frees it sooner. Returns a ``Lease``, or None when all of them are
    taken. When the cache does not answer or refuses the script, it returns a degraded
    ``Lease``: the caller goes ahead without the bound.
    """
    if isinstance(ceiling, bool) or not isinstance(ceiling, int) or ceiling < 1:
        raise ValueError(f"ceiling must be a positive integer, not {ceiling!r}")

    px = _milliseconds(ttl)
    key = _cache().make_key(f"slots:{name}")
    token = _new_token()

    reply = _call(
        "acquire_slot",
        lambda client: _ACQUIRE_SLOT(
            keys=[key], args=[ceiling, px, token], client=client
        ),
    )
    return _lease("slot", key, token, reply)


def release_slot(lease):
    """Release a slot from ``acquire_slot``, and return whether this call freed it."""
    return _release(lease, "slot")


#: the query-string parameters of a cache URL that redis-py takes as credentials
CREDENTIAL_PARAMETERS = ("username", "password", "ssl_password")


def split_credentials(location):
    """Split the credentials out of a cache ``LOCATION``, into ``OPTIONS``.

    The ``LOCATION`` is one URL or several, split at ``;`` and ``,`` as ``RedisCache``
    splits them. The result is a pair. The first is the ``LOCATION`` without its
    credentials, its URLs joined by commas. The second is the credentials, as the
    ``OPTIONS`` redis-py takes them from when a URL has none. The credentials are the
    URL's user name and password, and those redis-py reads from its query string. Those
    in the query string are read as redis-py reads them: the first of a repeated
    parameter, decoded twice.

    Celery's settings dump (``celery report``, ``inspect conf``) masks the value of a
    key named like a password, such as ``OPTIONS['password']``. It does not mask a
    password inside the cache's ``LOCATION``, and a user name shows either way.

    Raises ``ImproperlyConfigured`` when a URL cannot be parsed, without quoting it. It
    also raises when the servers have different credentials: one ``OPTIONS`` serves
    them all.
    """
    servers, found = [], set()

    for server in re.split("[;,]", location):
        try:
            parts = urlsplit(server)
        except ValueError:
            # Python's message quotes the URL's network location, password included
            raise ImproperlyConfigured(
                "CACHES['default'] LOCATION is no URL CUBE can parse (percent-encode the "
                "characters of its credentials)"
            ) from None

        query = parse_qsl(parts.query, keep_blank_values=True)
        credentials = {
            name: unquote(values[0])
            for name, values in parse_qs(parts.query).items()
            if name in CREDENTIAL_PARAMETERS
        }

        # the user part wins over the query string, as in redis-py
        if parts.username:
            credentials["username"] = unquote(parts.username)
        if parts.password:
            credentials["password"] = unquote(parts.password)

        found.add(tuple(sorted(credentials.items())))
        rest = [(k, v) for k, v in query if k not in CREDENTIAL_PARAMETERS]

        if "@" in parts.netloc or len(rest) < len(query):
            # by hand: urlunsplit drops a unix:// URL's // when its netloc is now empty
            server = (
                f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"
                f"{'?' + urlencode(rest) if rest else ''}"
                f"{'#' + parts.fragment if parts.fragment else ''}"
            )
        servers.append(server)

    if len(found) > 1:
        raise ImproperlyConfigured(
            "CACHES['default'] LOCATION names servers with different credentials: one "
            "OPTIONS gives them all the same ones"
        )

    return ",".join(servers), dict(found.pop())


def set_location(cache_settings, location):
    """Point a CACHES entry at a URL, and move the URL's credentials to its options."""
    cache_settings["LOCATION"], credentials = split_credentials(location)
    cache_settings["OPTIONS"] = {**cache_settings.get("OPTIONS", {}), **credentials}


def verify_cache_connection(cache_settings, broker_url=None):
    """Check ``CACHES['default']`` at start-up, as ``verify_storage_connection`` does.

    It raises ``ImproperlyConfigured`` when the configuration is wrong:

    - another backend than Django's ``RedisCache``
    - no server, or an empty one
    - a URL redis-py cannot parse or use, or no logical database in it
    - retries, or a socket timeout outside (0, MAX_SOCKET_TIMEOUT] in its query string
    - the Celery broker's host and port as written: names are not resolved, so an IP
      address or an alias gets past this
    - a refused password, or a database the server does not have
    - a server that refuses the helpers' scripts

    It only logs a warning when the server does not answer, so CUBE starts while it is
    down and the helpers fail open. That warning covers most TLS mistakes: a refused
    certificate, or a scheme the server does not speak. But a TLS-only Dragonfly answers
    the password of a plain-text URL with an error, which raises. It also only warns
    when the server refuses the scripts because it is full. Otherwise it says nothing.
    """
    backend = cache_settings.get("BACKEND", "")

    try:
        backend_class = import_string(backend)
    except ImportError as e:
        raise ImproperlyConfigured(f"CACHES['default'] BACKEND {backend!r}: {e}")

    if not (isinstance(backend_class, type) and issubclass(backend_class, RedisCache)):
        raise ImproperlyConfigured(
            f"CACHES['default'] BACKEND is {backend}: core.cache "
            f"needs django.core.cache.backends.redis.RedisCache"
        )

    location = cache_settings.get("LOCATION", "")

    # split as RedisCache does; the helpers write to the first server
    servers: list[str] = (
        list(location)
        if isinstance(location, (list, tuple))
        else re.split("[;,]", location)
    )

    if not servers or not all(servers):
        raise ImproperlyConfigured(
            "CACHES['default'] LOCATION names no server, or an empty one"
        )

    try:
        params = redis.connection.parse_url(servers[0])
    except ValueError:
        # not chained: redis-py's error can quote part of a password
        raise ImproperlyConfigured(
            "CACHES['default'] LOCATION is no Redis URL redis-py can parse (a / # ? or @ "
            "in its credentials must be percent-encoded)"
        ) from None

    if "db" not in params:
        # names no server: a / # or , in the credentials ends the URL's host early, so
        # what would be named here can be part of a password
        raise ImproperlyConfigured(
            "CACHES['default'] LOCATION names no logical database, e.g. "
            "redis://chris-cache:6379/0 (a / # ? or @ in its credentials must be "
            "percent-encoded)"
        )

    where = _describe(params)

    # the settings' OPTIONS hold the retries at 0 under retry_on_timeout, but a retry
    # here replaces them. Also, redis-py parses retry_on_error into a list of
    # characters, with which a failed call raises TypeError
    if (
        "retry" in params
        or params.get("retry_on_timeout")
        or params.get("retry_on_error")
    ):
        raise ImproperlyConfigured(
            f"CACHES['default'] LOCATION ({where}) asks for retries: a SET NX retried "
            f"after its reply was lost finds its own key, and the helpers would wait out "
            f"a TTL"
        )

    # a query string overrides the settings' bounded timeouts
    for name in ("socket_timeout", "socket_connect_timeout"):
        if name in params and not 0 < params[name] <= MAX_SOCKET_TIMEOUT:
            raise ImproperlyConfigured(
                f"CACHES['default'] LOCATION ({where}) sets {name}={params[name]}: the "
                f"helpers need a timeout above 0 and at most {MAX_SOCKET_TIMEOUT} s"
            )

    if broker_url and broker_url.startswith(("redis://", "rediss://", "unix://")):
        try:
            broker = redis.connection.parse_url(broker_url)
        except ValueError:
            broker = None  # Celery reports its own URL

        if broker is not None and _server(params) == _server(broker):
            raise ImproperlyConfigured(
                f"CACHES['default'] LOCATION ({where}) is on the Celery broker's "
                f"server: one server has one memory limit and eviction policy, so a "
                f"full cache would refuse the broker's writes, evicting would drop its "
                f"queues, and clearing its database would delete them"
            )

    options = cache_settings.get("OPTIONS", {})
    client = RedisCacheClient(servers, **options)
    connection = client.get_client(write=True)

    # KEY_PREFIX, VERSION and KEY_FUNCTION make the check's keys like the helpers'
    make_key = backend_class(location, cache_settings).make_key

    try:
        connection.ping()
        _check_scripts(connection, make_key, where)
    except (redis.exceptions.AuthenticationError, redis.exceptions.ResponseError) as e:
        # AuthenticationError is a ConnectionError, so it goes first
        raise ImproperlyConfigured(f"CACHES['default'] ({where}): {e}")
    except _UNREACHABLE as e:
        # logged before LOGGING is configured, so the message says what it is about
        logger.warning(
            "CUBE shared cache: %s does not answer (%s); starting without it, "
            "and the helpers in core.cache go ahead without it until it does. "
            "If it is up check redis:// against rediss:// and its TLS options",
            where,
            e,
        )
    except (redis.exceptions.RedisError, TypeError) as e:
        # what redis-py makes of a query string it cannot use (?nonsense=1 or
        # ?ssl_cert_reqs=bad), or of a server that does not speak its protocol
        raise ImproperlyConfigured(f"CACHES['default'] LOCATION ({where}): {e}")
    finally:
        # no socket for a forked worker to inherit
        connection.connection_pool.disconnect()


def _check_scripts(client, make_key, where):
    """Load both scripts and run them once, as the helpers would.

    They run on keys of the check's own, which expire within a second and sit among the
    helpers' keys. A server that refuses them stops start-up here, rather than leaving
    every helper to fail open later. It may have:

    - an ACL that denies SCRIPT LOAD or SCRIPT EXISTS (which a replay's pipeline asks)
    - an ACL that denies EVALSHA, TIME or the helpers' keys
    - a provider that blocks scripts

    The explicit load matters. A server that holds the scripts already runs them
    without one, until its next restart empties its script cache. A full Dragonfly
    refuses them too, and then the check only warns. By the time the helpers need it,
    it may evict or empty. Redis and Valkey run them even when full. Each script's first
    write only deletes, and a script that has written may go on writing.
    """
    key = make_key(f"core.cache:start-up-check:{_new_token()}")
    token = _new_token()

    try:
        for script in _SCRIPTS:
            client.script_load(script.script)
            client.script_exists(script.sha)
        _ACQUIRE_SLOT(keys=[key], args=[1, 1000, token], client=client)
        _RELEASE_LOCK(keys=[f"{key}:lock"], args=[token], client=client)
        client.zrem(key, token)
    except redis.exceptions.ResponseError as e:
        # a script refused between ZADD and PEXPIREAT leaves a key that never expires
        with contextlib.suppress(redis.exceptions.RedisError):
            client.zrem(key, token)

        if not _out_of_memory(e):
            raise ImproperlyConfigured(
                f"CACHES['default'] ({where}) refuses the scripts the helpers in "
                f"core.cache run: {e}"
            )

        logger.warning(
            "CUBE shared cache: %s is full (%s); starting all the same, and "
            "the helpers go ahead without it while it refuses writes",
            where,
            e,
        )


def _out_of_memory(error):
    """Return whether an error reply refused a write for want of memory."""
    # Dragonfly answers -ERR Out of memory as a plain ResponseError. When a script ran
    # the write, that reply is inside the script's error. redis-py raises Redis's -OOM
    # as OutOfMemoryError.
    return (
        isinstance(error, redis.exceptions.OutOfMemoryError)
        or "out of memory" in str(error).lower()
    )


class _CacheHealth:
    """What this process knows about the shared cache.

    When the cache stops answering, the helpers skip it for RETRY_AFTER seconds. Then
    one call tries it. The others go on skipping it until that call's outcome is known,
    or another RETRY_AFTER has passed. So a hung cache costs one socket timeout per
    pause rather than one per caller. The releases and clears that could not be sent
    wait here. They go out once the cache answers again.
    """

    #: seconds the helpers stop trying after the cache failed to answer
    RETRY_AFTER = 5.0
    #: seconds between two WARNING lines while the cache stays down
    REPEAT_WARNING_AFTER = 300.0
    #: releases and clears kept for replay; beyond that the oldest are left to their TTL
    MAX_PENDING = 4096
    #: releases and clears one helper call replays, in one pipeline
    REPLAY_BATCH = 256
    #: seconds between two ERROR lines for refusals of one operation
    REFUSAL_LOG_INTERVAL = 60.0

    def __init__(self):
        self.reset()

    def reset(self):
        self._lock = threading.Lock()
        self._pending: deque[tuple[Any, ...]] = deque(maxlen=self.MAX_PENDING)
        self._down_since: float | None = None
        self._tripped_at = 0.0
        self._warned_at = 0.0
        self._failed_open = 0
        self._refusals_logged = {}

    def available(self):
        """Return whether a call may try the cache.

        Any call may while it answers, and one call per RETRY_AFTER while it does not.
        """
        if self._down_since is None:
            return True

        with self._lock:
            now = time.monotonic()

            if self._down_since is None:
                return True

            if now < self._tripped_at + self.RETRY_AFTER:
                return False

            # this call is the trial: the others pause again until it reports
            self._tripped_at = now
            return True

    def skipped(self):
        with self._lock:
            self._failed_open += 1

    def failed(self, op, error):
        """Record that a call found the cache not answering, and log the outage.

        The first call of an outage says so, then one every REPEAT_WARNING_AFTER while
        it lasts. Only one call per RETRY_AFTER tries the cache meanwhile. So this sees
        the outage at that pace, whatever the load.
        """
        with self._lock:
            now = time.monotonic()
            self._tripped_at = now
            self._failed_open += 1
            first = self._down_since is None
            if self._down_since is None:
                self._down_since = now

            repeat = not first and now - self._warned_at >= self.REPEAT_WARNING_AFTER
            if first or repeat:
                self._warned_at = now
            outage, failed_open = now - self._down_since, self._failed_open

        if first:
            logger.warning(
                "The shared cache does not answer (%s during %s): CUBE goes "
                "ahead without its locks, markers and slots until it does",
                error,
                op,
            )
        elif repeat:
            logger.warning(
                "The shared cache still does not answer after %.0f s (%s "
                "during %s): %d calls went ahead without it so far",
                outage,
                error,
                op,
                failed_open,
            )

    def succeeded(self, started):
        if self._down_since is None:
            return

        with self._lock:
            # a call that started before the last failure says nothing about now
            if self._down_since is None or started < self._tripped_at:
                return

            outage = time.monotonic() - self._down_since
            failed_open = self._failed_open
            self._down_since = None
            self._failed_open = 0

        logger.info(
            "The shared cache answers again after %.1f s; calls that went ahead "
            "without it: %d",
            outage,
            failed_open,
        )

    def refused(self, op, error, started=None):
        """Record that the cache answered a call with an error.

        The error may be out of memory, or a key of another type. The call went ahead
        without the cache, but the cache is not down. So a call that ``started`` after
        the last failure ends an outage, as an answer would.
        """
        now = time.monotonic()

        with self._lock:
            last = self._refusals_logged.get(op)
            log = last is None or now - last >= self.REFUSAL_LOG_INTERVAL

            if log:
                self._refusals_logged[op] = now

        if log:
            logger.error(
                "The shared cache refused %s (%s); it went ahead without it", op, error
            )

        if started is not None:
            self.succeeded(started)

    def defer(self, release):
        self._pending.append(release)

    def replay(self, client):
        """Send the oldest kept releases and clears, up to REPLAY_BATCH.

        These are the ones that could not reach the cache. They go in one pipeline,
        before the call that found the cache answering again. The next calls send the
        rest. It raises when the cache stops answering again, and keeps the whole batch
        for later. A release sent twice finds its token gone. A tokenless clear may end
        a window that another caller opened meanwhile. That caller's work then runs
        twice at worst.
        """
        batch = self._next_batch()

        if not batch:
            return

        try:
            with client.pipeline(transaction=False) as pipeline:
                for release in batch:
                    _apply(pipeline, *release)
                replies = pipeline.execute(raise_on_error=False)
        except _UNREACHABLE:
            # back at the front, so the order holds. Were the queue full meanwhile, this
            # would drop its newest entries rather than its oldest. The TTLs bound those
            # releases all the same.
            self._pending.extendleft(reversed(batch))
            raise
        except redis.exceptions.RedisError as e:  # SCRIPT EXISTS, sent ahead of them
            replies = [e] * len(batch)

        for release, reply in zip(batch, replies):
            if isinstance(reply, redis.exceptions.RedisError):
                self.refused(_RELEASE_OPS[release[0]], reply)

    def _next_batch(self):
        batch: list[tuple[Any, ...]] = []

        try:
            while len(batch) < self.REPLAY_BATCH:
                batch.append(self._pending.popleft())
        except IndexError:  # no more, or another thread took the last one
            pass

        return batch


_health = _CacheHealth()

# a forked child starts with its own state, and no lock held by a thread it lacks
os.register_at_fork(after_in_child=_health.reset)


@receiver(setting_changed)
def _reset_on_new_cache_settings(setting, **kwargs):
    if setting == "CACHES":
        _health.reset()


def _cache():
    # looked up on every call: Django keeps a cache per asgiref context (per thread, and
    # per request under ASGI). It replaces them all when the settings change.
    return caches["default"]


def _client():
    cache = _cache()
    if not isinstance(cache, RedisCache):
        raise ImproperlyConfigured(
            f"core.cache needs CACHES['default'] to be Django's "
            f"RedisCache, not {type(cache).__name__}"
        )
    # Django has no public accessor for the redis-py client of its RedisCache;
    # its own tests use this one
    return cache._cache.get_client(write=True)


def _call(op, command, defer=None):
    """Run ``command(client)`` on the shared cache, and return its reply.

    It returns ``_SKIPPED`` when the cache is not tried. It returns ``_FAILED`` when the
    cache does not answer or refuses. ``defer`` is a release to replay later when it
    cannot reach the cache now.
    """
    if not _health.available():
        _health.skipped()

        if defer:
            _health.defer(defer)
        return _SKIPPED

    started = time.monotonic()
    try:
        client = _client()
        _health.replay(client)
        reply = command(client)
    except _UNREACHABLE as e:
        _health.failed(op, e)
        if defer:
            _health.defer(defer)
        return _FAILED
    except redis.exceptions.RedisError as e:
        _health.refused(op, e, started)
        return _FAILED

    _health.succeeded(started)
    return reply


def _apply(client, kind, key, token):
    """Release a lock or slot by its token, or clear a mark, on a client or pipeline.

    A mark with a token is cleared only while it is still that token's. A client
    returns how many it freed, 0 or 1.
    """
    if kind == "lock" or (kind == "mark" and token is not None):
        # the compare-and-delete of a lock's release
        return _RELEASE_LOCK(keys=[key], args=[token], client=client)

    if kind == "slot":
        return client.zrem(key, token)

    if kind == "mark":
        return client.delete(key)

    raise ValueError(f"unknown release kind {kind!r}")


def _lease(kind, key, token, reply):
    if reply is _SKIPPED:
        return Lease(kind, key, None, degraded=True)

    if reply is _FAILED:
        return Lease(kind, key, token, degraded=True)

    return Lease(kind, key, token) if reply else None


def _release(lease, kind):
    if not isinstance(lease, Lease) or lease.kind != kind:
        raise TypeError(
            f"release_{kind} takes a Lease from acquire_{kind} not {lease!r}"
        )

    if lease.token is None:
        return False

    release = (kind, lease.key, lease.token)
    reply = _call(
        _RELEASE_OPS[kind], lambda client: _apply(client, *release), defer=release
    )

    return reply == 1


def _milliseconds(ttl):
    """Return a TTL in seconds as whole milliseconds, rounded up.

    It raises before any I/O for anything but a number of seconds in (0, MAX_TTL]. So
    a caller's mistake never fails open.
    """
    if (
        isinstance(ttl, bool)
        or not isinstance(ttl, (int, float))
        or not 0 < ttl <= MAX_TTL
    ):
        raise ValueError(
            f"ttl must be a number of seconds in (0, {MAX_TTL}] not {ttl!r}"
        )

    return math.ceil(ttl * 1000)


def _new_token():
    # an int is stored as its digits, which the release script compares
    return secrets.randbelow(2**62) + 1


def _describe(params):
    """Return where a parsed Redis URL points, without its credentials."""
    host, port = params.get("host", "localhost"), params.get("port", 6379)
    server = params.get("path") or f"{host}:{port}"
    return f"{server}/{params['db']}"


def _server(params):
    """Return the server a parsed Redis URL names, to compare it with another's."""
    # its socket path, or its host and port, the host compared as DNS compares names
    return params.get("path") or (
        params.get("host", "localhost").lower().rstrip("."),
        int(params.get("port", 6379)),
    )
