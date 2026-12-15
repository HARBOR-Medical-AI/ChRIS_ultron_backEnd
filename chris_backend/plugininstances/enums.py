from django.db.models import Q


STATUS_CHOICES = [
    ("created", "Default initial"),
    ("waiting", "Waiting to be scheduled"),
    ("copying", "Copying files to compute env"),  # when supported
    ("scheduled", "Scheduled on worker"),
    ("started", "Started on compute env"),
    ("uploading", "Uploading files from compute env"),  # when supported
    ("registeringFiles", "Registering output files"),
    ("finishedSuccessfully", "Finished successfully"),
    ("finishedWithError", "Finished with error"),
    ("cancelled", "Cancelled"),
]

STATUSES = frozenset(status for status, _ in STATUS_CHOICES)

ACTIVE_STATUSES = [
    "created",
    "waiting",
    "copying",
    "scheduled",
    "started",
    "uploading",
    "registeringFiles",
]

INACTIVE_STATUSES = ["finishedSuccessfully", "finishedWithError", "cancelled"]

# the statuses in which an instance may have a job of its own in the remote compute,
# submitted or being submitted. Cancelling it then needs a remote cleanup.
REMOTE_JOB_STATUSES = [
    "copying",
    "scheduled",
    "started",
    "uploading",
    "registeringFiles",
]

REMOTE_CLEANUP_STATUS_CHOICES = [
    ("notStarted", "Not started"),
    ("deletingData", "Deleting remote data"),
    ("deletingContainers", "Deleting remote containers"),
    ("complete", "Cleanup complete"),
    ("failed", "Cleanup failed"),
]

REMOTE_CLEANUP_STATUSES = frozenset(
    status for status, _ in REMOTE_CLEANUP_STATUS_CHOICES
)

# what a transition to a terminal status writes beside it: the remote cleanup armed. It
# goes in the same UPDATE, so no crash between the two leaves it unscheduled. The
# periodic task handle_remote_cleanup drives every instance in 'deletingData'.
ARM_REMOTE_CLEANUP = {
    "remote_cleanup_status": "deletingData",
    "remote_cleanup_retry_count": 0,
}

# the statuses of a remote cleanup that has not ended: it ends from either
REMOTE_CLEANUP_RUNNING = ["deletingData", "deletingContainers"]

# the remote cleanup statuses of a cancelled instance whose remote job may still be
# running: those of a cleanup that has not ended (see may_write_output)
RUNNING_JOB_CLEANUP_STATUSES = REMOTE_CLEANUP_RUNNING


def may_write_output(prefix: str = "") -> Q:
    """Return a ``Q`` for the plugin instances whose output may still be written.

    Their plugin may still write into their output folder. They are those in an active
    status, and the cancelled ones whose remote job may still be running
    (``RUNNING_JOB_CLEANUP_STATUSES``). While it runs, a plugin can put a symbolic link
    in place of any folder of its output. So nothing may be stored there or read from
    there. ``prefix`` is the lookup path from the filtered model to the plugin instance,
    such as 'plugin_inst__' for ``ChrisFolder``.

    A cancelled instance's remote job may still be running while its cleanup has not
    ended. A cancel does not stop the job. pfcon refuses the cleanup's data delete while
    the job runs. On 'filesystem' storage it does not, and the cleanup may already be
    deleting containers.

    'failed' is not one of those cleanup statuses. Past MAX_REMOTE_CLEANUP_RETRIES
    failures, a cancelled instance's cleanup fails once the remote says that the job has
    ended or does not know it. While the remote says neither, it fails only after
    MAX_REMOTE_CLEANUP_WAIT_RETRIES more failures
    (``PluginInstanceDeleteJob._give_up``). A job that pfcon starts once the cleanup has
    ended is counted again only when the cleanup is armed again
    (``PluginInstanceJob.submitted``).
    """
    active = Q(**{f"{prefix}status__in": ACTIVE_STATUSES})
    cancelled = Q(
        **{
            f"{prefix}status": "cancelled",
            f"{prefix}remote_cleanup_status__in": RUNNING_JOB_CLEANUP_STATUSES,
        }
    )
    return active | cancelled
