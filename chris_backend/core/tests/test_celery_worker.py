import threading
from unittest import mock

from celery.worker import state
from django.test import SimpleTestCase

from core.celery import app as celery_app
from core.tests.celery_worker import finish_worker_tasks


@mock.patch.object(celery_app.control, "purge")
class FinishWorkerTasksTests(SimpleTestCase):
    """Test finish_worker_tasks() with a task that the worker is running."""

    def setUp(self):
        self.request = mock.Mock()
        state.reserved_requests.add(self.request)
        self.addCleanup(state.reserved_requests.discard, self.request)

    def test_waits_until_the_task_ends(self, purge_mock):
        end = threading.Timer(0.2, state.reserved_requests.discard, [self.request])
        end.start()
        self.addCleanup(end.join)

        finish_worker_tasks()

        purge_mock.assert_called_once_with()
        self.assertNotIn(self.request, state.reserved_requests)

    def test_gives_up_after_the_timeout(self, purge_mock):
        finish_worker_tasks(timeout=0.1)

        self.assertIn(self.request, state.reserved_requests)
