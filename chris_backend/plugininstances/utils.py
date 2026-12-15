from core.models import ChrisInstance

from .tasks import schedule_plugin_instance
from .enums import ACTIVE_STATUSES
from .models import PluginInstance
from .enums import STATUSES


def run_if_ready(plg_inst, previous):
    """Run, delay or cancel the new instance ``plg_inst`` from its parents' statuses.

    It waits while a parent is active, and is cancelled when one ended without success.
    Its parent is ``previous``. A 'ts' instance's parents are those its
    'plugininstances' parameter lists, when it lists any.
    """
    parent_ids = []
    if plg_inst.plugin.meta.type == "ts":
        param = plg_inst.string_param.filter(
            plugin_param__name="plugininstances"
        ).first()
        if param and param.value:
            parent_ids = [int(parent_id) for parent_id in param.value.split(",")]

    if parent_ids:
        parents = PluginInstance.objects.filter(pk__in=parent_ids)
        all_parents_finished = True

        for parent in parents:
            if parent.status in ACTIVE_STATUSES:
                plg_inst.transition("waiting", "created")
                all_parents_finished = False
                break
            if parent.status in ("finishedWithError", "cancelled"):
                plg_inst.cancel("created")
                all_parents_finished = False
                break

        if all_parents_finished:
            schedule_plugin_instance(plg_inst, "created")

    elif previous is None or previous.status == "finishedSuccessfully":
        schedule_plugin_instance(plg_inst, "created")

    elif previous.status in ACTIVE_STATUSES:
        plg_inst.transition("waiting", "created")

    elif previous.status in ("finishedWithError", "cancelled"):
        plg_inst.cancel("created")


def cancel_plugin_instances(plg_insts, source=None):
    """Cancel these plugin instances and return how many it moved to 'cancelled'."""
    # from the statuses given, by default whatever their status but 'cancelled'
    source = source or STATUSES - {"cancelled"}
    prefix = ChrisInstance.load().job_id_prefix  # once, for every final status logged
    # each cancel arms the remote cleanup in the same UPDATE when the instance may have
    # a job in the remote compute (PluginInstance.cancel)
    return sum(
        bool(inst.cancel(source, job_id=f"{prefix}{inst.id}")) for inst in plg_insts
    )


def cancel_plugin_instance_tree(plg_inst):
    """Cancel an active plugin instance and then every descendant, whatever its status.

    The descendants are cancelled once the instance is cancelled, by this call or
    before. Their input can no longer be trusted. Return the instance's ``StatusWrite``.
    When the instance ended otherwise meanwhile, the write lost and carries that status,
    and nothing changes.
    """
    cancelled = plg_inst.cancel()

    if not cancelled and cancelled.status != "cancelled":
        return cancelled

    if not cancelled:  # cancelled before: what the response shows
        plg_inst.refresh_from_db(fields=["status"])

    cancel_plugin_instances(
        [inst for inst in plg_inst.get_descendant_instances() if inst.id != plg_inst.id]
    )
    return cancelled
