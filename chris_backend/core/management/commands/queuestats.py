"""``manage.py queuestats``: the backlog of each of CUBE's Celery queues.

It provides how many tasks wait in each queue, and for how long the next one to be
taken has waited.
"""

import contextlib
import json
import time
from typing import override

from django.core.management.base import BaseCommand

from core.celery import PUBLISHED_AT_HEADER, QUEUES, app


def queue_stats(celery_app=app, queues=QUEUES, now=None):
    """Return the depth of each queue and how long its next message has waited.

    The wait is in seconds since the message was published. It is None when the queue
    has none, or when the broker cannot tell. It also returns how many messages the
    workers hold unacknowledged, reserved or running a late-acknowledged task. That is
    None when the broker cannot tell. Message ages and unacknowledged messages are read
    on Redis-protocol brokers only, the depth on any.
    """
    now = time.time() if now is None else now

    with celery_app.connection_for_read() as conn:
        redis = conn.transport.driver_type == "redis"
        channel = conn.default_channel
        client = getattr(channel, "client", None) if redis else None
        rows = []

        for queue in queues:
            depth = _depth(conn, channel if redis else None, queue)
            waited = _waited(client, queue, now) if depth else None
            rows.append({"queue": queue, "depth": depth, "waited_s": waited})

        unacked = client.hlen(channel.unacked_key) if client is not None else None
    return {"queues": rows, "unacknowledged": unacked}


def _depth(conn, channel, queue):
    """Return how many messages wait in ``queue``.

    It is 0 for a queue never declared, or for an empty Redis list. For an AMQP broker
    the caller passes no ``channel``, so the queue gets a channel of its own. A passive
    declare of a missing queue closes its channel there.
    """
    try:
        if channel is not None:
            return channel.queue_declare(queue, passive=True).message_count

        own = conn.channel()
        try:
            return own.queue_declare(queue, passive=True).message_count
        finally:
            with contextlib.suppress(Exception):  # closed by the broker already
                own.close()
    except conn.channel_errors:
        return 0


def _waited(client, queue, now):
    """Return how long the message a worker would take next from ``queue`` has waited.

    That message is the end of its Redis list that BRPOP pops. The wait comes from the
    header CUBE stamps it with when published.
    """
    if client is None:
        return None

    raw = client.lindex(queue, -1)
    if raw is None:
        return None

    try:
        published = json.loads(raw)["headers"][PUBLISHED_AT_HEADER]
    except (ValueError, KeyError, TypeError):
        return None  # published by something else (oxidicom) or before the stamp
    return round(now - float(published), 1)


class Command(BaseCommand):
    help = (
        "Print how many tasks wait in each Celery queue, how long the next one has "
        "waited, and how many messages the workers hold unacknowledged."
    )

    @override
    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true", help="print JSON")

    @override
    def handle(self, *args, **options):
        stats = queue_stats()

        if options["json"]:
            self.stdout.write(json.dumps(stats))
            return

        width = max(map(len, ["queue", *(row["queue"] for row in stats["queues"])]))
        self.stdout.write(f"{'queue':<{width}} {'depth':>7}  next waited")
        for row in stats["queues"]:
            waited = "-" if row["waited_s"] is None else f"{row['waited_s']} s"
            self.stdout.write(f"{row['queue']:<{width}} {row['depth']:>7}  {waited}")

        unacked = stats["unacknowledged"]
        self.stdout.write(f"unacknowledged: {'-' if unacked is None else unacked}")
