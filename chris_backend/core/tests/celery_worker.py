import time

from celery.worker import state

from core.celery import app as celery_app


def finish_worker_tasks(timeout=10):
    """Drop the queued Celery tasks and wait until the running one ends."""
    # A task that outlives its test finds no database rows, or submits a job that no
    # cleanup deletes. The tests' worker runs in this process, so its state is here. It
    # answers no inspect command while it runs a task.
    celery_app.control.purge()
    deadline = time.monotonic() + timeout
    while state.reserved_requests and time.monotonic() < deadline:
        time.sleep(0.05)
