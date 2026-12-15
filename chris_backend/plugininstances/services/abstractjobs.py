"""Provide the base interface for the jobs that run in a remote compute environment.

It is the ChRIS / pfcon interface for submitting jobs, checking their execution status
and deleting them once finished.

Several tasks can act on one plugin instance at once: overlapping status checks, a
cancel from the API, a redelivered task. Thus the job classes never save an instance
whole:

- Every write of its status is a transition (``PluginInstance.transition``) from the
  statuses the writer expects.
- Its other fields are written while it is in the status the writer expects
  (``update_if_status``). The retry counters are the exception.
- The remote cleanup moves on only from the step it expects (``move_remote_cleanup``).

Only the task that won a transition does what follows it: it submits the next job, or
the remote cleanup's first one. A cancel that lost to another task's end makes sure the
cleanup is scheduled. A task that alone moves the instance on from the status a
transition wrote goes out through ``publish_or_cancel``. That cancels the instance with
CODE01 when the task cannot be published.
"""

import logging
import io
import abc
import itertools
import json
import re
import time
from typing import Iterator, Optional, override

from celery.exceptions import SoftTimeLimitExceeded
from pfconclient import client as pfcon
from pfconclient.client import JobType
from pfconclient.exceptions import (
    PfconRequestException,
    PfconRequestInvalidTokenException,
)

from django.conf import settings
from django.utils import timezone

from core.storage import connect_storage, sanitized_path
from core.models import ChrisFile, ChrisInstance, ChrisLinkFile
from plugininstances.enums import ARM_REMOTE_CLEANUP, INACTIVE_STATUSES


logger = logging.getLogger(__name__)

# an environment variable's name, set in a job description or printed in a job's logs
_VARIABLE = re.compile(r"(?<![A-Za-z0-9_])([A-Z0-9_]+)=")
_VALUE = re.compile(r"\S*")


def mask_tokens(text):
    """Return ``text`` without the values of the environment variables that hold tokens.

    Such a variable's name has the word TOKEN (``CHRIS_USER_TOKEN=...``). One inside
    another's value is masked too, in one pass.
    """
    out, end = [], 0

    for match in _VARIABLE.finditer(text):
        if match.start() >= end and "TOKEN" in match[1].split("_"):
            out += [text[end : match.end()], "********"]
            value = _VALUE.match(text, match.end())
            end = value.end() if value else match.end()
    return "".join(out) + text[end:]


class LogJson:
    """A job description or a pfcon response for a DEBUG log line.

    It is formatted as JSON only when the line is emitted. Its strings lose the value of
    any environment variable that holds a token. Such variables appear in the
    description's environment and in the job's logs in a response. CHRIS_USER_TOKEN
    gives the job its owner's API access.
    """

    def __init__(self, data):
        self.data = data

    @override
    def __str__(self):
        return json.dumps(self._masked(self.data), default=str)

    @classmethod
    def _masked(cls, data):
        if isinstance(data, str):
            return mask_tokens(data)
        if isinstance(data, dict):
            return {key: cls._masked(value) for key, value in data.items()}
        if isinstance(data, (list, tuple)):
            return [cls._masked(value) for value in data]
        return data


class PluginInstanceJob(abc.ABC):
    """The interface for managing the remote jobs of a plugin instance.

    Its methods help submit jobs and check their status, through the full flow of
    running a plugin instance's app on a remote compute environment.
    """

    #: the status a plugin instance is in while this job runs; None for a job that runs
    #: after the instance's terminal status
    status: str | None = None

    #: How long a job lists a folder in storage again for objects it expects there that
    #: a listing did not show (listing_tries). In seconds after the first listing ends.
    LISTING_DEADLINE = 60
    #: the seconds between two of those listings, the last again from then on
    LISTING_WAITS = (1, 2, 4, 8)

    # not annotated as a PluginInstance yet: mypy would then flag each use of a relation
    # of it that may be null
    def __init__(self, plugin_instance):
        """Make a job of ``plugin_instance``, a ``PluginInstance``."""
        self.c_plugin_inst = plugin_instance

        self.str_job_id_prefix = ChrisInstance.load().job_id_prefix
        self.str_job_id = self.str_job_id_prefix + str(plugin_instance.id)

        cr = self.c_plugin_inst.compute_resource
        self.pfcon_client = pfcon.Client(cr.compute_url, cr.compute_auth_token)
        self.pfcon_client.pfcon_innetwork = cr.compute_innetwork
        self.pfcon_client.requires_copy_job = cr.compute_requires_copy_job
        self.pfcon_client.requires_upload_job = cr.compute_requires_upload_job

        self.storage_manager = connect_storage(settings)
        self.storage_env = settings.STORAGE_ENV

    @abc.abstractmethod
    def run(self):
        """Submit the job to the remote compute service for execution."""
        ...

    @abc.abstractmethod
    def check_exec_status(self):
        """Check the job's execution status in the remote compute service."""
        ...

    def cancel_exec(self, error_code="", source=None):
        """Cancel the plugin instance, and make sure its remote cleanup is scheduled.

        It cancels from the statuses ``source``: any active one by default. A status
        check passes the status it checked. The cancel writes ``error_code`` when given.
        ``PluginInstance.cancel`` arms the remote cleanup in the same UPDATE when the
        instance may have a remote job, and logs the final status. This method then
        submits the cleanup's first job if the cleanup was armed. An instance that
        another writer has already ended only gets its cleanup scheduled if nothing has
        scheduled it yet. Returns the ``StatusWrite``.
        """
        fields = {"error_code": error_code} if error_code else {}
        ended = self.c_plugin_inst.cancel(source, job_id=self.str_job_id, **fields)

        if ended:
            if self.c_plugin_inst.remote_cleanup_status == "deletingData":
                self._submit_remote_cleanup()
        elif ended.status in INACTIVE_STATUSES:
            self.schedule_remote_cleanup()
        return ended

    def end(self, to, source, error_code="", **fields):
        """Move the plugin instance to the terminal status ``to``.

        It moves from the statuses ``source``, in which it has or may have a job in the
        remote compute. The write sets ``error_code`` when given, and ``fields``. It
        arms the remote cleanup in the same UPDATE. The winner then logs the final
        status and submits the cleanup's first job. Returns the ``StatusWrite``.
        """
        if error_code:
            fields["error_code"] = error_code

        ended = self.c_plugin_inst.transition(
            to, source, **fields, **ARM_REMOTE_CLEANUP
        )

        if ended:
            self.log_final_status()
            self._submit_remote_cleanup()
        return ended

    def log_final_status(self):
        """Log the line that tells how the instance ended, as this job left it."""
        self.c_plugin_inst.log_final_status(self.str_job_id)

    def is_runnable(self):
        """Tell whether the plugin instance is in the status this job runs in.

        A task for one that another task has moved on, or cancelled, submits nothing.
        """
        if self.c_plugin_inst.status == self.status:
            return True

        logger.info(
            f"Not running {type(self).__name__} {self.str_job_id}: the plugin "
            f"instance is {self.c_plugin_inst.status}, not {self.status}"
        )
        return False

    def previous_output_path(self, check: bool = True) -> str:
        """Return the output folder of the previous instance, a 'ds' plugin's input."""
        output_path: str = self.c_plugin_inst.get_previous().get_output_path()

        # With check, wait until a listing shows all of the folder (_wait_until_listed).
        # Only the first job that sends it to the remote checks: the copy job when there
        # is one. On a filesystem a listing finds what is there.
        if check and self.storage_env not in ("fslink", "filesystem"):
            self._wait_until_listed(output_path)
        return output_path

    def _wait_until_listed(self, folder: str) -> None:
        job_id = self.str_job_id
        prefix = folder + "/"
        # Wait until a listing finds as many objects as the folder has file and link
        # file rows. An object store's listing may miss objects written a moment before
        # (eventual consistency).
        count = (
            ChrisFile.objects.filter(fname__startswith=prefix).count()
            + ChrisLinkFile.objects.filter(fname__startswith=prefix).count()
        )
        if not count:
            return

        # each listing stops once it has counted that many, LISTING_WAITS apart
        for _ in self.listing_tries():
            try:
                if self._lists_at_least(folder, count):
                    return
            except SoftTimeLimitExceeded:
                raise
            except Exception as e:
                logger.error(
                    f"[CODE06,{job_id}]: Error while listing storage files "
                    f"in {folder}, detail: {str(e)}"
                )

        # none found them all within LISTING_DEADLINE seconds
        logger.error(
            f"[CODE11,{job_id}]: Error while listing storage files in "
            f"{folder}, detail: Presumable eventual consistency problem"
        )
        self.c_plugin_inst.error_code = "CODE11"
        raise NameError("Presumable eventual consistency problem.")

    def _lists_at_least(self, folder: str, count: int) -> bool:
        """Tell whether a listing of ``folder`` finds ``count`` objects.

        It lists no further. A name with commas is left out of the count: the
        folder's registration renamed it. A listing may still show the old name in
        place of the new one.
        """
        start, listed = len(folder) + 1, 0

        for obj in self.storage_manager.walk(folder):
            if sanitized_path(obj.path[start:]) == obj.path[start:]:
                listed += 1
                if listed == count:
                    return True
        return False

    def listing_tries(self) -> Iterator[None]:
        """Yield when to list a folder in storage that may not show all its objects yet.

        The objects are those a job expects there. An object store's listings are
        eventually consistent. A network filesystem's caches can lag the writes of
        another node. It yields before each listing: the first at once, the next ones
        after each of LISTING_WAITS. The last wait repeats from then on. It goes on as
        long as a listing can start within LISTING_DEADLINE seconds of the end of the
        first one. The caller stops once a listing has found them all.
        """
        yield
        deadline = time.monotonic() + self.LISTING_DEADLINE

        for wait in itertools.chain(
            self.LISTING_WAITS, itertools.repeat(self.LISTING_WAITS[-1])
        ):
            if time.monotonic() + wait > deadline:
                return
            time.sleep(wait)
            yield

    def submitted(self, to=None, **fields):
        """Record what a successful submission returned (``fields``).

        It also moves the plugin instance to the status ``to`` when given. The write
        happens only while the instance is still in this job's status. When it is not
        and it was cancelled meanwhile, the job just submitted may be the only one left
        in the remote. So its cleanup is scheduled again, also after it completed.
        Another status means another task got there first, and nothing is left to do.
        Returns the ``StatusWrite``.
        """
        if to is None:
            written = self.c_plugin_inst.update_if_status(self.status, **fields)
        else:
            written = self.c_plugin_inst.transition(to, self.status, **fields)

        if not written and written.status == "cancelled":
            self.schedule_remote_cleanup(rearm=True)
        return written

    def enqueue_run(self, job_class_name, moved_to=None):
        """Have a task submit the job of the class named ``job_class_name``.

        The job is for the plugin instance. A status check of a copy, plugin or upload
        job has a job submitted only through this. ``moved_to`` is the status the
        caller has just moved the instance to, where only that task moves it on. When
        that task cannot be published, ``publish_or_cancel`` cancels the instance.
        Without ``moved_to``, a publish that fails only raises. The next status check
        then has the job submitted again, as the periodic task does for the remote
        cleanup. The delete job of the remote cleanup has a task of its own, on the
        cleanup's queue. Its status check, on that queue too, submits it again itself
        when the remote does not have it.
        """
        from plugininstances.tasks import (
            publish_or_cancel,
            run_plugin_instance_cleanup_job,
            run_plugin_instance_job,
        )

        if job_class_name == "PluginInstanceDeleteJob":
            run_plugin_instance_cleanup_job.delay(self.c_plugin_inst.id)
        elif moved_to is None:
            run_plugin_instance_job.delay(self.c_plugin_inst.id, job_class_name)
        else:
            publish_or_cancel(
                self.c_plugin_inst,
                moved_to,
                run_plugin_instance_job.delay,
                self.c_plugin_inst.id,
                job_class_name,
                job_id=self.str_job_id,
            )

    def enqueue_registration(self):
        """Have a task on the queue of registrations register the output files.

        A status check never registers them itself. The caller has just moved the
        instance to 'registeringFiles', where only that task moves it on. So a task that
        cannot be published cancels the instance (``publish_or_cancel``).
        """
        from plugininstances.tasks import (
            publish_or_cancel,
            register_plugin_instance_output,
        )

        publish_or_cancel(
            self.c_plugin_inst,
            "registeringFiles",
            register_plugin_instance_output.delay,
            self.c_plugin_inst.id,
            job_id=self.str_job_id,
        )
        logger.info(
            f"Queued the registration of the output files of job {self.str_job_id}: "
            f"its task, on the register queue or the one it sends it on to, saves "
            f"the final status"
        )

    def submitted_elsewhere(
        self, job_type: JobType, kind: str, error: PfconRequestException
    ) -> dict | None:
        """Return the remote's status response when a job's submission raised ``error``.

        The job is of the ``kind`` given: copy, plugin, upload or data delete. It
        returns that response when another task submitted the job, or an earlier try of
        this one that timed out. That is no failure, only a warning. It returns None,
        with the CODE01 error, when the remote has no such job.
        """
        job_id, pfcon_url = self.str_job_id, self.pfcon_client.url
        d_resp = self.job_exists(job_type)

        if d_resp is None:
            logger.error(
                f"[CODE01,{job_id}]: Error submitting {kind} job to pfcon url "
                f"-->{pfcon_url}<--, detail: {str(error)}"
            )
        else:
            logger.warning(
                f"Submitting {kind} job {job_id} to pfcon url -->{pfcon_url}<-- "
                f"failed ({str(error)}), but pfcon has the job: another task, "
                f"or an earlier try of this one, submitted it"
            )
        return d_resp

    def job_exists(self, job_type: JobType) -> dict | None:
        """Return the remote's status response for this job, if it has one."""
        # A submission that failed may still have created the job. Two tasks may have
        # submitted it at once, and the remote refused only the second container.
        try:
            return self._get_status(job_type, self.str_job_id)
        except PfconRequestException:
            return None  # no such job, or no answer

    @abc.abstractmethod
    def delete(self):
        """Delete the job from the remote compute, connecting to its service."""
        ...

    @abc.abstractmethod
    def handle_finished_successfully_status(self):
        """Handle the 'finishedSuccessfully' status returned by the remote compute."""
        ...

    @abc.abstractmethod
    def handle_finished_with_error_status(self):
        """Handle the 'finishedWithError' status returned by the remote compute."""
        ...

    @abc.abstractmethod
    def handle_undefined_status(self):
        """Handle the 'undefined' status returned by the remote compute."""
        ...

    def get_job_status_summary(
        self,
        d_resp: dict | None = None,
        push_path_status: bool | None = None,
        pull_path_status: bool | None = None,
    ) -> dict:
        """Get a job status JSON summary from pfcon response."""
        d_jobStatusSummary: dict = self.c_plugin_inst.summary

        if push_path_status is not None:
            d_jobStatusSummary["pushPath"]["status"] = push_path_status

        if pull_path_status is not None:
            d_jobStatusSummary["pullPath"]["status"] = pull_path_status

        if d_resp is not None:
            d_c = d_resp["compute"]

            if d_c["status"] in (
                "undefined",
                "finishedSuccessfully",
                "finishedWithError",
            ):
                d_jobStatusSummary["compute"]["return"]["status"] = True

            d_jobStatusSummary["compute"]["return"]["job_status"] = d_c["status"]
            logs = d_jobStatusSummary["compute"]["return"]["job_logs"] = d_c["logs"]

            # truncate logs, assuming worst case where every character needs
            # to be escaped
            if len(logs) > 1800:
                d_jobStatusSummary["compute"]["return"]["job_logs"] = logs[-1800:]
        return d_jobStatusSummary

    def schedule_remote_cleanup(self, rearm=False):
        """Schedule the remote cleanup, and return whether this call scheduled it."""
        # Only for a terminal status whose cleanup has not started or, with rearm, has
        # ended. A caller rearms when it may have left something after the cleanup ran,
        # such as a new job. The cleanup deletes storeBase data and all containers.
        if not self.c_plugin_inst.arm_remote_cleanup(rearm=rearm):
            return False

        self._submit_remote_cleanup()  # the first PluginInstanceDeleteJob
        return True

    def _submit_remote_cleanup(self):
        logger.info(f"Scheduling remote cleanup for job {self.str_job_id}")
        self.enqueue_run("PluginInstanceDeleteJob")

    def delete_all_remote_containers(self) -> Optional[bool]:
        """Delete all the remote containers of this plugin instance's job.

        They are its copy, plugin, upload and delete containers in the remote compute
        environment. Returns True if all deletions succeeded and False if any failed. It
        returns None at the first one the remote does not answer, without trying the
        others.
        """
        job_id = self.str_job_id
        cr = self.c_plugin_inst.compute_resource
        all_succeeded = True
        job_types = []

        if cr.compute_requires_copy_job:
            job_types.append(JobType.COPY)

        job_types.append(JobType.PLUGIN)

        if cr.compute_requires_upload_job:
            job_types.append(JobType.UPLOAD)

        job_types.append(JobType.DELETE)

        for job_type in job_types:
            try:
                self._delete(job_type, job_id)
            except PfconRequestException as e:
                logger.error(
                    f"[CODE12,{job_id}]: Error deleting {job_type} container "
                    f"from pfcon at url -->{self.pfcon_client.url}<--"
                )
                if e.code is None:  # nor would the remote answer the next deletions
                    return None
                all_succeeded = False
        return all_succeeded

    #: What pfcon answers once it accepted a request's token: no such job, or one that
    #: waits for another of the instance. A bad token gets 401 before any job endpoint
    #: (PfconRequestInvalidTokenException). A new token changes neither answer.
    ANSWERS_AFTER_AUTH = (404, 409)

    def _refresh_compute_resource_auth_token(self):
        """Get a new auth token from a remote pfcon service and update the DB."""
        cr = self.c_plugin_inst.compute_resource
        token = pfcon.Client.get_auth_token(
            cr.compute_auth_url, cr.compute_user, cr.compute_password
        )
        self.pfcon_client.set_auth_token(token)
        cr.compute_auth_token = token
        cr.save(update_fields=["compute_auth_token"])

    def _submit(
        self,
        job_type: JobType,
        job_id: str,
        job_descriptors: dict,
        dfile: io.BytesIO | None = None,
        timeout: int = 200,
    ) -> dict:
        """Submit a job to a remote pfcon service.

        The job's description and pfcon's response are logged at DEBUG.

        FIXME HACK: under some conditions, the requests library produces a "Connection
        Aborted" error instead of a 401 response. This happens when pfcon responds
        eagerly to an invalid token and closes the connection. The temporary workaround,
        in the legacy branch, is to catch a wider range of exceptions. Ideally it would
        try again only when the token is known to be invalid
        (PfconRequestInvalidTokenException). But that exception is not raised in all the
        situations where it should be.
        """
        logger.debug(
            "Description of %s job %s: %s",
            job_type.value,
            job_id,
            LogJson(job_descriptors),
        )
        d_resp: dict
        try:
            d_resp = self.pfcon_client.submit_job(
                job_type, job_id, job_descriptors, dfile, timeout
            )
        except PfconRequestInvalidTokenException:
            logger.info(
                f"Auth token has expired while submitting {job_type} job "
                f"{job_id} to pfcon url -->{self.pfcon_client.url}<--"
            )
            self._refresh_compute_resource_auth_token()
            d_resp = self.pfcon_client.submit_job(
                job_type, job_id, job_descriptors, dfile, timeout
            )
        except PfconRequestException as e:
            if self.pfcon_client.requires_copy_job or e.code in self.ANSWERS_AFTER_AUTH:
                raise
            else:  # legacy behavior
                # FIXME HACK: a wider catch than an invalid token (see the docstring)
                logger.exception(
                    f"Error while submitting {job_type} job {job_id} to pfcon "
                    f"url -->{self.pfcon_client.url}<--, auth token might have "
                    f"expired, will try refreshing token and resubmitting job"
                )
                self._refresh_compute_resource_auth_token()
                d_resp = self.pfcon_client.submit_job(
                    job_type, job_id, job_descriptors, dfile, timeout
                )
        logger.debug(
            "pfcon response to %s job %s: %s", job_type.value, job_id, LogJson(d_resp)
        )
        return d_resp

    def _get_status(self, job_type: JobType, job_id: str, timeout: int = 100) -> dict:
        """Get a job's status from a remote pfcon service.

        pfcon's response is logged at DEBUG.
        """
        d_resp: dict
        try:
            d_resp = self.pfcon_client.get_job_status(job_type, job_id, timeout)
        except PfconRequestInvalidTokenException:
            logger.info(
                f"Auth token has expired while getting status for {job_type} job "
                f"{job_id} from pfcon url -->{self.pfcon_client.url}<--"
            )
            self._refresh_compute_resource_auth_token()
            d_resp = self.pfcon_client.get_job_status(job_type, job_id, timeout)
        except PfconRequestException as e:
            if self.pfcon_client.requires_copy_job or e.code in self.ANSWERS_AFTER_AUTH:
                raise
            else:  # legacy behavior
                # FIXME HACK
                # Same as in above method.
                #
                logger.exception(
                    f"Error while getting status for {job_type} job {job_id} "
                    f"from pfcon url -->{self.pfcon_client.url}<--, auth token "
                    f"might have expired, will try refreshing token and "
                    f"resubmitting job status request"
                )
                self._refresh_compute_resource_auth_token()
                d_resp = self.pfcon_client.get_job_status(job_type, job_id, timeout)
        logger.debug(
            "pfcon status response for %s job %s: %s",
            job_type.value,
            job_id,
            LogJson(d_resp),
        )
        return d_resp

    def _delete(self, job_type: JobType, job_id: str, timeout: int = 200) -> None:
        """Delete a job from a remote pfcon service."""
        try:
            self.pfcon_client.delete_job(job_type, job_id, timeout)
        except PfconRequestInvalidTokenException:
            logger.info(
                f"Auth token has expired while requesting to delete {job_type} "
                f"job {job_id} from pfcon url -->{self.pfcon_client.url}<--"
            )
            self._refresh_compute_resource_auth_token()
            self.pfcon_client.delete_job(job_type, job_id, timeout)
        except PfconRequestException as e:
            if self.pfcon_client.requires_copy_job or e.code in self.ANSWERS_AFTER_AUTH:
                raise
            else:  # legacy behavior
                # FIXME HACK (for legacy storage)
                # Same as in above method.
                #
                logger.exception(
                    f"Error while requesting to delete {job_type} job {job_id} "
                    f"from pfcon url -->{self.pfcon_client.url}<--, auth token "
                    f"might have expired, will try refreshing token and "
                    f"resubmitting job delete request"
                )
                self._refresh_compute_resource_auth_token()
                self.pfcon_client.delete_job(job_type, job_id, timeout)

    def _job_has_timeout(self) -> bool:
        """Check whether the job has timed out.

        It has when its execution time exceeds the maximum set for the remote compute
        environment.
        """
        max_job_exec_sec = self.c_plugin_inst.compute_resource.max_job_exec_seconds

        if max_job_exec_sec >= 0:
            delta_exec_time = timezone.now() - self.c_plugin_inst.start_date
            delta_seconds = delta_exec_time.total_seconds()

            if delta_seconds > max_job_exec_sec:
                return True
        return False
