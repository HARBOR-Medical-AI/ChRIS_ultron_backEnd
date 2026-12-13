import logging
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone
from django.conf import settings

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import task_failure

from core.celery import CLEANUP, REGISTER_FAST_MAX_FILES, REGISTER_LARGE, time_limits
from core.models import ChrisInstance
from core.tasks import DedupedTask, single_instance

from .models import PluginInstance
from .services.pluginjobs import PluginInstanceAppJob
from .services.copyjobs import PluginInstanceCopyJob
from .services.uploadjobs import PluginInstanceUploadJob
from .services.deletejobs import PluginInstanceDeleteJob


logger = logging.getLogger(__name__)


# the remote cleanup's delete job has tasks of its own (run_plugin_instance_cleanup_job)
JOB_CLASSES: dict[
    str,
    type[PluginInstanceAppJob | PluginInstanceCopyJob | PluginInstanceUploadJob],
] = {
    "PluginInstanceAppJob": PluginInstanceAppJob,
    "PluginInstanceCopyJob": PluginInstanceCopyJob,
    "PluginInstanceUploadJob": PluginInstanceUploadJob,
}


# the job class whose status check a plugin instance's status calls for
CHECKED_JOB_CLASSES = {
    "copying": "PluginInstanceCopyJob",
    "started": "PluginInstanceAppJob",
    "uploading": "PluginInstanceUploadJob",
}

# how many times a registration that reached its soft time limit runs again
REGISTRATION_RETRIES = 2

#: the longest a deletion of an instance's remote containers holds the instance's
#: lock. It is the hard time limit of the cleanup's tasks, which ends a run sooner.
CONTAINER_DELETION_LOCK_TTL = time_limits(CLEANUP)[1]


class PublishError(Exception):
    """Signal that a task that had to go out could not be published.

    The broker does not answer, so the work the task was for was given up.
    """


def publish_or_cancel(plg_inst, status, publish, *args, job_id=None, **kwargs):
    """Publish a task for ``plg_inst``, or cancel the instance when that fails.

    Call ``publish`` with ``args`` and ``kwargs``: it is the task's ``delay`` or
    ``apply_async``. The caller has just moved the instance to ``status``, where only
    that task moves it on.

    When the task cannot be published, nothing ever would move the instance on. Either
    the broker refused it through Celery's publish retries, or the soft time limit cut a
    publish to a broker that hangs. Then the instance is cancelled from ``status`` with
    CODE01 and PublishError is raised. The same UPDATE arms its remote cleanup for the
    periodic task to submit.

    A task the broker stored after all finds the instance cancelled and does nothing. A
    task that ran first has moved the instance on, so the cancel loses. The publish then
    counts as made: a WARNING is logged and None returned.

    ``job_id`` names its jobs in the log. It is read from the ``ChrisInstance`` when not
    given.
    """
    try:
        return publish(*args, **kwargs)
    except Exception as e:
        job_id = job_id or ChrisInstance.load().job_id_prefix + str(plg_inst.id)
        cancelled = plg_inst.cancel(status, job_id=job_id, error_code="CODE01")

        if not cancelled and cancelled.status not in (None, "cancelled"):
            logger.warning(
                f"Publishing the task that moves the plugin instance of job "
                f"{job_id} on from {status} failed ({e!r}), but the task went "
                f"out: the instance is {cancelled.status} already"
            )
            return None

        logger.error(
            f"[CODE01,{job_id}]: Error publishing the task that moves the plugin "
            f"instance on from {status}, detail: {e!r}"
        )
        raise PublishError(
            f"plugin instance {plg_inst.id} was cancelled: the task that "
            f"moves it on from {status} was not published"
        ) from e


@shared_task(bind=True, autoretry_for=(Exception,), retry_kwargs={"max_retries": 3})
def delete_plugin_instance(self, plugin_inst_id):
    try:
        plugin_inst = PluginInstance.objects.get(id=plugin_inst_id)

        if not plugin_inst.is_pending_deletion():
            return  # idempotent safety

        plugin_inst.delete()
    except PluginInstance.DoesNotExist:
        pass
    except Exception as e:
        PluginInstance.objects.filter(id=plugin_inst_id).update(  # atomic update
            deletion_status=PluginInstance.DeletionStatus.FAILED, deletion_error=str(e)
        )
        raise


@shared_task
def run_plugin_instance_job(plg_inst_id, job_class_name):
    """Run a job for this plugin instance."""
    try:
        plugin_inst = PluginInstance.objects.get(pk=plg_inst_id)
    except PluginInstance.DoesNotExist:
        logger.error(
            f"Plugin instance with id {plg_inst_id} not found when running "
            f"run_plugin_instance_job task."
        )
    else:
        job_class = JOB_CLASSES[job_class_name]
        plg_inst_job = job_class(plugin_inst)
        plg_inst_job.run()


@shared_task(base=DedupedTask, dedupe_args=1)
def check_plugin_instance_job_exec_status(plg_inst_id, job_class_name):
    """Check the execution status of a job for this plugin instance."""
    try:
        plugin_inst = PluginInstance.objects.get(pk=plg_inst_id)
    except PluginInstance.DoesNotExist:
        logger.error(
            f"Plugin instance with id {plg_inst_id} not found when running "
            f"check_plugin_instance_job_exec_status task."
        )
    else:
        job_class = JOB_CLASSES[job_class_name]
        plg_inst_job = job_class(plugin_inst)
        plg_inst_job.check_exec_status()


#: how many times a cancel that failed tries again (the database or the storage gone,
#: say). Each try first waits at random up to one second, then two, then four
#: (Celery's jittered backoff).
CANCEL_RETRIES = 3


@shared_task(autoretry_for=(Exception,), max_retries=CANCEL_RETRIES, retry_backoff=True)
def cancel_plugin_instance_job(
    plg_inst_id, job_class_name=None, error_code="", source=None
):
    """Cancel a plugin instance's job and make sure its remote cleanup is scheduled.

    It cancels from the statuses ``source``, any active one by default. It sets
    ``error_code`` when given. Without ``job_class_name``, the job class comes from the
    instance's status and its compute resource.

    A failure is tried again CANCEL_RETRIES times, with a growing wait, and then left.
    The sweeps cancel an instance still stuck in 'scheduled' or 'registeringFiles'
    later. One in another status stays as it is (HARBOR-planning #158).
    """
    try:
        plugin_inst = PluginInstance.objects.get(pk=plg_inst_id)
    except PluginInstance.DoesNotExist:
        logger.error(
            f"Plugin instance with id {plg_inst_id} not found when running "
            f"cancel_plugin_instance task."
        )
    else:
        if job_class_name is None:
            job_class_name = _detect_job_class_name(plugin_inst)
        job_class = JOB_CLASSES[job_class_name]
        plg_inst_job = job_class(plugin_inst)
        plg_inst_job.cancel_exec(error_code, source)


def _detect_job_class_name(plugin_inst):
    """Auto-detect the appropriate job class name of a plugin instance.

    It depends on the instance's current status and its compute resource configuration.
    """
    cr = plugin_inst.compute_resource
    status = plugin_inst.status

    if status == "copying" and cr.compute_requires_copy_job:
        return "PluginInstanceCopyJob"

    if status == "uploading" and cr.compute_requires_upload_job:
        return "PluginInstanceUploadJob"
    return "PluginInstanceAppJob"


@shared_task
def register_plugin_instance_output(plg_inst_id):
    """Register the output files of a plugin instance in 'registeringFiles'.

    A status check moved the instance to that status when its job ended. This task
    registers the files and ends the instance (see
    PluginInstanceAppJob.register_output), when there are REGISTER_FAST_MAX_FILES files
    at most.

    Any other registration goes on to register_large_plugin_instance_output, on a queue
    of its own. One that reaches this queue's short soft time limit goes there too, as
    its next attempt. Registrations of many files thus never hold every slot of this
    queue's worker.

    The messages of both are acknowledged once the task ends. A worker that dies leaves
    its message to run again. A delivery that a newer one has overtaken writes nothing.
    On the soft time limit of register_large_plugin_instance_output, a registration
    leaves the instance in 'registeringFiles' and runs again. Once it has had
    REGISTRATION_RETRIES + 1 attempts in all, it cancels the instance with CODE13.
    """
    job = _registration_job(plg_inst_id)
    if job is None:
        return

    reason = _reason_to_send_on(job)
    if reason:
        publish_or_cancel(
            job.c_plugin_inst,
            "registeringFiles",
            register_large_plugin_instance_output.delay,
            plg_inst_id,
            job_id=job.str_job_id,
        )
        logger.info(
            f"Sent the registration of the output files of job {job.str_job_id} "
            f"on to the {REGISTER_LARGE} queue: {reason}"
        )
        return
    _register_output(
        register_plugin_instance_output,
        job,
        again=register_large_plugin_instance_output,
    )


@shared_task
def register_large_plugin_instance_output(plg_inst_id):
    """Run a registration that register_plugin_instance_output sends on."""
    job = _registration_job(plg_inst_id)
    if job is not None:
        _register_output(register_large_plugin_instance_output, job)


def _registration_job(plg_inst_id):
    """Return the app job of the plugin instance with id ``plg_inst_id``.

    Return None when the instance is gone or no longer registering files.
    """
    try:
        plugin_inst = PluginInstance.objects.get(pk=plg_inst_id)
    except PluginInstance.DoesNotExist:
        # deleted (with its feed, say) while the task waited: nothing to register
        logger.info(
            f"Plugin instance with id {plg_inst_id} not found when registering "
            f"its output files"
        )
        return None

    if plugin_inst.status != "registeringFiles":
        return None  # registered and ended already, or cancelled
    return PluginInstanceAppJob(plugin_inst)


def _reason_to_send_on(job):
    """Return why ``job``'s registration is not one for the register queue.

    Return None when it is: it registers REGISTER_FAST_MAX_FILES files at most
    (PluginInstanceAppJob.registers_at_most). A count that fails, even by the soft time
    limit, sends it on. The registration that the other queue runs then reports what
    fails.
    """
    try:
        if job.registers_at_most(REGISTER_FAST_MAX_FILES):
            return None
    except Exception:  # SoftTimeLimitExceeded included
        logger.warning(
            f"Could not count the output files of job {job.str_job_id}", exc_info=True
        )
        return "its files could not be counted"

    if not job.pfcon_client.pfcon_innetwork:
        return "the remote sends its output as a zip"
    return (
        f"more than {REGISTER_FAST_MAX_FILES} files, or a link file among the objects "
        f"of an input of a ts plugin"
    )


def _register_output(task, job, again=None):
    """Run ``job``'s registration in ``task``, then schedule what it made ready.

    When the run ends the instance 'finishedSuccessfully', schedule the ready waiting
    instances of its feed (_schedule_followers).

    On its soft time limit, run it again at once. It runs as a message of ``again``
    when given, else of ``task`` itself. ``again`` is another task, which takes the run
    as its next attempt. Once it has had REGISTRATION_RETRIES + 1 attempts, cancel the
    instance with CODE13 instead. A run that a newer one or a cancel has overtaken does
    neither.

    The next attempt is a message of its own rather than Task.retry. Task.retry turns a
    publish that fails into a Reject that no failure handler sees. The message also goes
    out at once. A message with a countdown waits in its worker's memory, outside the
    reserved tasks that --disable-prefetch counts. That worker would take another task
    meanwhile, and the next attempt would wait behind it.
    """
    try:
        job.register_output()
    except SoftTimeLimitExceeded:
        attempt = task.request.retries
        logger.error(
            f"Registration of the output files of plugin instance "
            f"{job.c_plugin_inst.id} reached its time limit "
            f"(attempt {attempt + 1})"
        )

        if job.registration_overtaken():
            return  # a newer run, or a cancel, has it: this one tries nothing again
        if attempt >= REGISTRATION_RETRIES:
            job.give_up_registration("CODE13")
        else:
            # not Task.retry, and no countdown: see the docstring
            next_task = again if again is not None else task
            publish_or_cancel(
                job.c_plugin_inst,
                "registeringFiles",
                next_task.apply_async,
                (job.c_plugin_inst.id,),
                job_id=job.str_job_id,
                retries=attempt + 1,
            )
    else:
        # the object's status is the final one only when this run's final write won
        if job.c_plugin_inst.status == "finishedSuccessfully":
            _schedule_followers(job.c_plugin_inst)


def _schedule_followers(plugin_inst):
    """Schedule at once the ready waiting instances of the feed of ``plugin_inst``.

    ``plugin_inst`` just finished successfully. Its followers are scheduled now rather
    than at the next pass of the beat's schedule_waiting_plugin_instances. A failure
    here leaves them waiting for that pass.
    """
    try:
        schedule_ready_plugin_instances(feed_id=plugin_inst.feed_id)
    except Exception:  # SoftTimeLimitExceeded included
        logger.exception(
            f"Could not schedule the ready plugin instances of the feed of "
            f"plugin instance {plugin_inst.id}: the beat schedules those "
            f"still waiting"
        )


@shared_task
def run_plugin_instance_cleanup_job(plg_inst_id):
    """Submit the data delete job of a plugin instance's remote cleanup."""
    plugin_inst = _cleanup_instance(plg_inst_id)
    if plugin_inst is not None:
        PluginInstanceDeleteJob(plugin_inst).run()


@shared_task(base=DedupedTask)
def check_plugin_instance_cleanup_job(plg_inst_id):
    """Check a remote cleanup's data delete job, and submit it again if missing."""
    plugin_inst = _cleanup_instance(plg_inst_id)
    if plugin_inst is not None:
        PluginInstanceDeleteJob(plugin_inst).check_exec_status()


def _cleanup_instance(plg_inst_id):
    try:
        return PluginInstance.objects.get(pk=plg_inst_id)
    except PluginInstance.DoesNotExist:
        # deleted (with its feed, say) while the task waited: nothing to clean up
        logger.info(
            f"Plugin instance with id {plg_inst_id} not found when running its "
            f"remote cleanup."
        )
        return None


@shared_task(base=DedupedTask)
@single_instance(CONTAINER_DELETION_LOCK_TTL, key_args=1)
def delete_plugin_instance_containers_from_remote(plg_inst_id):
    """Delete all remote containers of a plugin instance's job.

    They are deleted from the remote compute environment, and the cleanup status is
    updated accordingly. One run per instance goes at a time. A run can outlast the
    pending marker that keeps the periodic task from publishing another one. Two runs
    would count each failure twice.
    """
    try:
        plugin_inst = PluginInstance.objects.get(pk=plg_inst_id)
    except PluginInstance.DoesNotExist:
        logger.info(
            f"Plugin instance with id {plg_inst_id} not found when running "
            f"delete_plugin_instance_containers_from_remote task."
        )
        return

    if plugin_inst.remote_cleanup_status != "deletingContainers":
        return  # another task has moved it on

    job = PluginInstanceDeleteJob(plugin_inst)
    deleted = job.delete_all_remote_containers()
    if deleted:
        job.complete("complete")
    else:  # with no answer the plugin job may still be running, as the remote can't say
        job.count_failure(job_active=True if deleted is None else None)


@shared_task
@single_instance(60)
def schedule_waiting_plugin_instances():
    """Schedule every waiting instance whose parents all finished successfully."""
    # those that a registration which ended did not schedule already
    schedule_ready_plugin_instances()


def schedule_ready_plugin_instances(feed_id=None):
    """Schedule the jobs of the plugin instances in 'waiting' DB status that are ready.

    With ``feed_id``, only the instances of that feed are scheduled. An instance is
    ready when its previous plugin instance is in 'finishedSuccessfully' DB status. A
    plugin instance of type 'ts' also needs its ancestors in that status. Those are the
    instances with an id in the list of its plugininstances parameter.

    Each moves from 'waiting' once, whoever else schedules it meanwhile
    (schedule_plugin_instance). One that cannot be scheduled (its compute resource
    deleted, say) is logged and stops no other. A run task that cannot be published
    ends the pass (PublishError). That leaves the others waiting for the next pass.
    """
    instances = PluginInstance.objects.filter(
        status="waiting", previous__status="finishedSuccessfully"
    )
    if feed_id is not None:
        instances = instances.filter(feed_id=feed_id)

    for plg_inst in instances.select_related("plugin__meta", "compute_resource"):
        try:
            if _ts_parents_finished(plg_inst):
                schedule_plugin_instance(plg_inst, "waiting")
        except (SoftTimeLimitExceeded, PublishError):
            raise  # with the broker gone the next ones would end the same: the pass ends
        except Exception:
            logger.exception(f"Could not schedule plugin instance {plg_inst.id}")


def _ts_parents_finished(plg_inst):
    """Check whether every parent of a 'ts' instance finished successfully.

    The parents are the instances of the 'plugininstances' parameter of ``plg_inst``.
    Return true for any other instance, and for one without that parameter.
    """
    if plg_inst.plugin.meta.type != "ts":
        return True

    param = plg_inst.string_param.filter(plugin_param__name="plugininstances").first()
    if not (param and param.value):
        return True

    parent_ids = [int(parent_id) for parent_id in param.value.split(",")]
    parents = PluginInstance.objects.filter(pk__in=parent_ids)
    return all(parent.status == "finishedSuccessfully" for parent in parents)


def schedule_plugin_instance(plg_inst, source):
    """Start the run of a plugin instance that is in the status ``source``.

    The instance moves to the first status of its run on its compute resource. That is
    'copying' when the resource needs a copy job, 'scheduled' otherwise. Its job's
    timeout counts from then. When this call moved it, a task submits that job. Return
    the ``StatusWrite``.

    When that task cannot be published nothing would ever submit the job. So the
    instance is cancelled with CODE01 and PublishError raised (publish_or_cancel).
    """
    if plg_inst.compute_resource.compute_requires_copy_job:
        to, job_class_name = "copying", "PluginInstanceCopyJob"
    else:
        to, job_class_name = "scheduled", "PluginInstanceAppJob"

    now = timezone.now()  # the scheduling date
    moved = plg_inst.transition(to, source, start_date=now, end_date=now)

    if moved:
        publish_or_cancel(
            plg_inst, to, run_plugin_instance_job.delay, plg_inst.id, job_class_name
        )
    return moved


@shared_task
def check_running_plugin_instances_exec_status():
    """Check the execution status of all the running jobs."""
    lookup = Q(status="started")

    if settings.STORAGE_ENV not in ("filesystem", "zipfile"):
        lookup = Q(status="copying") | lookup

    if settings.STORAGE_ENV not in ("filesystem", "zipfile", "fslink"):
        lookup = lookup | Q(status="uploading")

    # one pending check per instance at most. In random order, so that workers who
    # fall behind do not always reach the same instances.
    instances = (
        PluginInstance.objects.filter(lookup).order_by("?").values_list("id", "status")
    )
    for plg_inst_id, status in instances:
        check_plugin_instance_job_exec_status.enqueue_once(
            plg_inst_id, CHECKED_JOB_CLASSES[status]
        )


@shared_task
def handle_remote_cleanup():
    """Enqueue the next step of every remote cleanup that has not ended.

    A cleanup in 'deletingData' gets a check of its data delete job. One in
    'deletingContainers' gets a deletion of its containers. Neither goes out while the
    same task is pending (enqueue_once).
    """
    # instances needing data deletion status check
    deleting_data = PluginInstance.objects.filter(
        remote_cleanup_status="deletingData"
    ).values_list("id", flat=True)
    for plg_inst_id in deleting_data:
        check_plugin_instance_cleanup_job.enqueue_once(plg_inst_id)

    # instances needing container deletion
    deleting_containers = PluginInstance.objects.filter(
        remote_cleanup_status="deletingContainers"
    ).values_list("id", flat=True)
    for plg_inst_id in deleting_containers:
        delete_plugin_instance_containers_from_remote.enqueue_once(plg_inst_id)


@shared_task
def cancel_waiting_plugin_instances():
    """Cancel the plugin instances in 'waiting' DB status whose parent did not succeed.

    Their previous plugin instance is in either 'finishedWithError' or 'cancelled' DB
    status. Plugin instances of type 'ts' are cancelled if at least one of their
    ancestors is in any of those DB statuses.
    """
    lookup = Q(previous__status="finishedWithError") | Q(previous__status="cancelled")
    waiting = PluginInstance.objects.filter(status="waiting")
    stopped = {plg_inst.id: plg_inst for plg_inst in waiting.filter(lookup)}

    for plg_inst in waiting.filter(plugin__meta__type="ts"):
        param = plg_inst.string_param.filter(
            plugin_param__name="plugininstances"
        ).first()

        if param and param.value:
            parent_ids = [int(parent_id) for parent_id in param.value.split(",")]
            parents = PluginInstance.objects.filter(pk__in=parent_ids)

            if any(
                parent.status in ("finishedWithError", "cancelled")
                for parent in parents
            ):
                stopped.setdefault(plg_inst.id, plg_inst)

    if stopped:
        # one by one, from 'waiting' still: each cancel that wins logs the final status
        prefix = ChrisInstance.load().job_id_prefix
        for plg_inst in stopped.values():
            plg_inst.cancel("waiting", job_id=f"{prefix}{plg_inst.id}")


@shared_task
def delete_plugin_instances_jobs_from_remote():
    """Schedule a new remote delete for recent app jobs that failed to be deleted."""
    # jobs that ended in the last two days and are still on the remote environment
    cutoff = timezone.now() - timedelta(days=2)  # hardcoded cutoff delta

    instances = PluginInstance.objects.filter(error_code="CODE12", end_date__gt=cutoff)
    for plg_inst in instances:
        delete_plugin_instance_containers_from_remote.delay(plg_inst.id)


@shared_task
def cancel_plugin_instances_stuck_in_lock():
    """Schedule a cancel for each plugin instance stuck registering its output files.

    These instances have been registering files for longer than the cutoff. Their
    registration task was lost with its worker, say, or queued behind long deletions.
    Each cancel takes effect only while the instance is still registering files.
    """
    cutoff = timezone.now() - timedelta(minutes=240)  # hardcoded cutoff delta

    # the transition to 'registeringFiles' stamps end_date, whether or not a task has
    # started the registration since
    instances = PluginInstance.objects.filter(
        status="registeringFiles", end_date__lt=cutoff
    )
    for plg_inst in instances:
        logger.error(
            f"Plugin instance with id {plg_inst.id} stuck registering its "
            f"files. Sending cancelling task for it. "
        )
        cancel_plugin_instance_job.delay(
            plg_inst.id, error_code="CODE18", source="registeringFiles"
        )


@shared_task
def cancel_plugin_instances_stuck_in_scheduled_status():
    """Cancel all plugin instances stuck in 'scheduled' status.

    A periodic or normal worker crash, say, leaves them there. A job may have been
    submitted to pfcon before the crash. So a proper cancel task is scheduled to handle
    remote cleanup.
    """
    cutoff = timezone.now() - timedelta(minutes=240)  # hardcoded cutoff delta

    instances = PluginInstance.objects.filter(status="scheduled", start_date__lt=cutoff)

    for plg_inst in instances:
        logger.error(
            f"Plugin instance with id {plg_inst.id} stuck in scheduled status. "
            f"Sending cancelling task for it. "
        )
        # from 'scheduled' only: its job may have been submitted since this read it
        cancel_plugin_instance_job.delay(
            plg_inst.id, error_code="CODE18", source="scheduled"
        )


@task_failure.connect
def cancel_plugin_inst_on_task_failure(
    sender=None,
    task_id=None,
    exception=None,
    args=None,
    kwargs=None,
    traceback=None,
    einfo=None,
    **other_kwargs,
):
    """Cancel a plugin instance when one of its async tasks crashes.

    The task may crash on an uncaught exception or a time limit, say. This handler runs
    in the worker's main process for a task its pool lost. So it only sends a task. The
    cancel task cancels the instance with CODE19 if it is still active. It also
    schedules the remote cleanup if nothing did.

    A crashed remote cleanup is left to the periodic task that drives cleanups. A
    crashed cancel is left to its own retries. Sending another at once would loop as
    fast as the workers take it. A task that failed to publish the next one
    (PublishError) has cancelled its instance itself. The broker that refused that
    message would refuse this one too.
    """
    # list of task names we want to handle
    handled_tasks = {
        "plugininstances.tasks.run_plugin_instance_job",
        "plugininstances.tasks.register_plugin_instance_output",
        "plugininstances.tasks.register_large_plugin_instance_output",
    }
    if sender.name not in handled_tasks or isinstance(exception, PublishError):
        return  # ignore other tasks, and the instances cancelled already

    if not args:
        logger.warning(f"No args found for failed task {sender.name}")
        return

    plg_inst_id = args[0]
    logger.info(
        f"Sending cancelling task for plugin instance with id {plg_inst_id} "
        f"after crash in task {sender.name}"
    )
    cancel_plugin_instance_job.delay(plg_inst_id, error_code="CODE19")


@shared_task  # toy task for testing celery stuff
def add(x, y):
    return x + y
