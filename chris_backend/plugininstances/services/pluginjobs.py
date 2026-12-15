"""Manage the plugin jobs that run in a remote compute environment.

This is the interface between ChRIS and pfcon for plugin jobs. It submits them, checks
their execution status and deletes them once they are finished.
"""

import logging
import os
import io
import secrets
import time
import zipfile
from typing import List, Optional, override

from celery.exceptions import SoftTimeLimitExceeded

from pfconclient.client import JobType
from pfconclient.exceptions import (
    PfconRequestException,
    PfconRequestInvalidTokenException,
)

from django.utils import timezone
from django.conf import settings
from django.db import transaction
from rest_framework.authtoken.models import Token

from core.utils import json_zip2str
from core.models import ChrisLinkFile
from core.registration import (
    FileRegistrar,
    FolderIndex,
    LinkFileRegistrar,
    Stopped,
    parent_path,
    registered_path,
)
from core.storage import IrregularFile, sanitized_path, tree_relative
from plugininstances.models import PluginInstance, PluginInstanceLock
from userfiles.models import UserFile
from plugininstances.enums import ARM_REMOTE_CLEANUP

from .abstractjobs import PluginInstanceJob
from .assembly import InputWalker, LinkTargets, OutputAssembly, TopologicalMerge


logger = logging.getLogger(__name__)


class PluginInstanceAppJob(PluginInstanceJob):
    """Implement ``PluginInstanceJob`` for the remote app job of a plugin instance."""

    status = "scheduled"

    def __init__(self, plugin_instance):
        super().__init__(plugin_instance)
        self.l_plugin_inst_param_instances = (
            self.c_plugin_inst.get_parameter_instances()
        )
        # The registration this object runs: its token and whether it resumes an earlier
        # run's. The output files it expects, by sanitized path in the output folder.
        # How many output files and link files it registered.
        self._registration_token = None
        self._resume = False
        self._expected = set()
        self._files_registered = 0
        self._links_registered = 0

    @override
    def run(self):
        """Run the plugin instance app job via a call to a remote pfcon service."""
        if not self.is_runnable():
            return

        job_id = self.str_job_id
        plugin = self.c_plugin_inst.plugin
        plugin_type = plugin.meta.type
        inputdirs: list[str] = []

        d_unextpath_params, d_path_params = self.get_plugin_instance_path_parameters()
        for path_param_value in [param_value for param_value in d_path_params.values()]:
            # the value of each parameter of type 'path' is a string
            # representing a comma-separated list of paths in obj storage
            inputdirs = inputdirs + path_param_value.split(",")

        try:
            if plugin_type == "ds":
                # checked by the copy job when there was one
                inputdirs.append(
                    self.previous_output_path(
                        check=not self.pfcon_client.requires_copy_job
                    )
                )
            elif not inputdirs and not self.pfcon_client.requires_copy_job:
                inputdirs.append(self.manage_empty_inputdir())
        except Exception as e:
            logger.error(
                f"[CODE01,{job_id}]: Error creating plugin job, detail: {str(e)}"
            )
            self.end("cancelled", "scheduled", "CODE01")  # giving up
            return

        # create job description dictionary
        job_descriptors = {
            "entrypoint": self._assemble_exec(
                plugin.selfpath, plugin.selfexec, plugin.execshell
            ),
            "args": self.get_cmd_args(),
            "args_path_flags": [*d_unextpath_params.keys(), *d_path_params.keys()],
            "auid": self.c_plugin_inst.owner.username,
            "number_of_workers": self.c_plugin_inst.number_of_workers,
            "cpu_limit": self.c_plugin_inst.cpu_limit,
            "memory_limit": self.c_plugin_inst.memory_limit,
            "gpu_limit": self.c_plugin_inst.gpu_limit,
            "image": plugin.dock_image,
            "type": plugin_type,
            "env": self._compute_env_vars(),
        }

        job_zip_file_content = None
        job_timeout = 200

        if self.pfcon_client.pfcon_innetwork:
            output_dir = self.c_plugin_inst.get_output_path()

            job_descriptors["input_dirs"] = inputdirs
            job_descriptors["output_dir"] = output_dir

            if self.storage_env in ("filesystem", "fslink"):
                # remote pfcon requires both the input and output dirs to exist
                os.makedirs(
                    os.path.join(settings.MEDIA_ROOT, output_dir), exist_ok=True
                )
        else:
            # create zip file to transmit
            try:
                job_zip_file = self.create_zip_file(inputdirs)
            except Exception:
                self.end("cancelled", "scheduled", "CODE01")  # giving up
                return
            job_zip_file_content = job_zip_file.getvalue()
            job_timeout = 9000

        pfcon_url = self.pfcon_client.url
        logger.info(f"Submitting plugin job {job_id} to pfcon url -->{pfcon_url}<--")
        d_resp: dict | None
        try:
            d_resp = self._submit(
                JobType.PLUGIN,
                job_id,
                job_descriptors,
                job_zip_file_content,
                job_timeout,
            )
        except PfconRequestException as e:
            d_resp = self.submitted_elsewhere(JobType.PLUGIN, "plugin", e)

            if d_resp is None:
                self.end("cancelled", "scheduled", "CODE01")  # giving up
                return
        else:
            logger.info(
                f"Successfully submitted plugin job {job_id} to pfcon url "
                f"-->{pfcon_url}<--"
            )

        # update the job status and summary
        # https://github.com/HARBOR-Medical-AI/ChRIS_ultron_backEnd/issues/408
        now = timezone.now()
        fields = {"raw": json_zip2str(d_resp), "start_date": now, "end_date": now}

        if not self.pfcon_client.requires_copy_job:
            # initial status
            fields["summary"] = self.get_job_status_summary(
                d_resp=d_resp, push_path_status=True
            )
        self.submitted("started", **fields)

    @staticmethod
    def _assemble_exec(
        selfpath: Optional[str], selfexec: str, execshell: Optional[str]
    ) -> List[str]:
        entrypoint_path = selfexec
        if selfpath:
            entrypoint_path = os.path.join(selfpath, selfexec)
        if not execshell:
            return [entrypoint_path]
        return [execshell, entrypoint_path]

    def _compute_env_vars(self):
        """Return the environment variables to inject into the remote app container."""
        job_id = self.str_job_id
        plugin_inst = self.c_plugin_inst
        plugin = plugin_inst.plugin
        plugin_type = plugin.meta.type
        username = plugin_inst.owner.username
        email = plugin_inst.owner.email

        token, _ = Token.objects.get_or_create(user=plugin_inst.owner)

        env = [
            f"CHRIS_JID={job_id}",
            f"CHRIS_PLG_INST_ID={plugin_inst.id}",
            f"CHRIS_USER_USERNAME={username}",
            f"CHRIS_USER_EMAIL={email}",
            f"CHRIS_USER_TOKEN={token.key}",
        ]

        if plugin_type != "fs":
            prev_id = plugin_inst.previous.id
            env.append(f"CHRIS_PREV_PLG_INST_ID={prev_id}")
            env.append(f"CHRIS_PREV_JID={self.str_job_id_prefix + str(prev_id)}")

        if plugin_inst.workflow:
            workflow_instances_info = ""
            for inst in plugin_inst.workflow.plugin_instances.all():
                workflow_instances_info += f"{inst.title}:{inst.id},"
            env.append(f"CHRIS_WORKFLOW_ID={plugin_inst.workflow.id}")
            env.append(f"CHRIS_PIPELINE_ID={plugin_inst.workflow.pipeline.id}")
            env.append(f"CHRIS_WORKFLOW_PLG_INSTANCES={workflow_instances_info[:-1]}")
        return env

    @override
    def check_exec_status(self):
        """Check the execution status of the plugin instance's app job.

        A job that has timed out is cancelled. Otherwise the remote gives the job's
        status. Once the job has ended, with or without errors, the instance moves on to
        an upload job or to the registration of its output.
        """
        if self.c_plugin_inst.status == "started":
            job_id = self.str_job_id

            if self._job_has_timeout():
                logger.error(
                    f"[CODE13,{job_id}]: Error, plugin job exceeded maximum "
                    f"execution time"
                )
                return self.cancel_exec("CODE13", "started").status

            pfcon_url = self.pfcon_client.url
            logger.info(
                f"Sending job status request to pfcon url -->{pfcon_url}<-- for "
                f"plugin job {job_id}"
            )
            try:
                d_resp = self._get_status(JobType.PLUGIN, job_id)
            except PfconRequestException as e:
                logger.error(
                    f"[CODE02,{job_id}]: Error getting plugin job status at "
                    f"pfcon url -->{pfcon_url}<--, detail: {str(e)}"
                )
                # the periodic task will retry later
                return self.c_plugin_inst.status

            status = d_resp["compute"]["status"]
            logger.info(
                "Current plugin job %s remote status = %s %s",
                job_id,
                status,
                d_resp["compute"].get("message") or "",
            )
            logger.info(
                f"Current plugin job {job_id} plugin instance DB status = "
                f"{self.c_plugin_inst.status}"
            )

            # only while started: another task may have moved it on meanwhile
            written = self.c_plugin_inst.update_if_status(
                "started",
                summary=self.get_job_status_summary(d_resp),
                raw=json_zip2str(d_resp),
            )
            if not written:
                return written.status

            if status == "finishedSuccessfully":
                self.handle_finished_successfully_status()
            elif status == "finishedWithError":
                self.handle_finished_with_error_status()
            elif status == "undefined":
                self.handle_undefined_status()
        return self.c_plugin_inst.status

    @override
    def delete(self):
        """Delete the plugin instance's app job through the remote compute's service."""
        pfcon_url = self.pfcon_client.url
        job_id = self.str_job_id
        logger.info(f"Deleting job {job_id} from pfcon at url -->{pfcon_url}<--")
        try:
            self._delete(JobType.PLUGIN, job_id)
        except PfconRequestException as e:
            logger.error(
                f"[CODE12,{job_id}]: Error deleting job from "
                f"pfcon at url -->{pfcon_url}<--, detail: {str(e)}"
            )
            self.c_plugin_inst.error_code = "CODE12"
        else:
            logger.info(
                f"Successfully deleted job {job_id} from pfcon at url -->{pfcon_url}<--"
            )
            if self.c_plugin_inst.error_code == "CODE12":
                self.c_plugin_inst.error_code = ""

    def get_cmd_args(self) -> List[str]:
        app_args = []

        # append the parameters to app's argument list
        for param_inst in self.l_plugin_inst_param_instances:
            param = param_inst.plugin_param
            value = param_inst.value

            if param.action == "store":
                app_args.append(param.flag)
                app_args.append(str(value))  # convert all argument values to string
            elif param.action == "store_true" and value:
                app_args.append(param.flag)
            elif param.action == "store_false" and not value:
                app_args.append(param.flag)
        return app_args

    def get_plugin_instance_path_parameters(self):
        """Return the 'unextpath' and 'path' parameters as a tuple of two dictionaries.

        Each dictionary maps a parameter's flag to its value.
        """
        path_parameters_dict = {}
        unextpath_parameters_dict = {}

        for param_inst in self.l_plugin_inst_param_instances:
            param = param_inst.plugin_param
            value = param_inst.value

            if param.type == "unextpath":
                unextpath_parameters_dict[param.flag] = value

            if param.type == "path":
                path_parameters_dict[param.flag] = value
        return unextpath_parameters_dict, path_parameters_dict

    def get_ts_plugin_instance_parameters(self):
        """Return the special parameters of a 'ts' plugin as a tuple.

        The tuple holds the ids of its input plugin instances and the regular
        expressions that filter their objects. Its last item is the 'groupByInstance'
        flag. Another plugin gets no ids, no expressions and False.
        """
        plg_inst_ids: list[str] = []
        regexs: list[str] = []
        group_by_instance = False

        if self.c_plugin_inst.plugin.meta.type == "ts":
            for param_inst in self.l_plugin_inst_param_instances:
                if param_inst.plugin_param.name == "plugininstances":
                    # string param that represents a comma-separated list of ids
                    plg_inst_ids = (
                        param_inst.value.split(",") if param_inst.value else []
                    )
                elif param_inst.plugin_param.name == "filter":
                    # a string param: a comma-separated list of regular expressions
                    regexs = param_inst.value.split(",") if param_inst.value else []
                elif param_inst.plugin_param.name == "groupByInstance":
                    group_by_instance = param_inst.value
        return plg_inst_ids, regexs, group_by_instance

    def manage_empty_inputdir(self):
        """Return the 'inputdir' of an FS or TS plugin, a dummy one in storage.

        FS and TS plugins have no inputdir spec: only DS plugins require one. The remote
        services still need some non-zero inputdir spec to operate correctly.

        The hack is to store data in storage and use it as a "pseudo" inputdir. It is a
        "dummy" inputdir with a small dummy text file. It goes to the compute
        environment as the 'inputdir', and the plugin can ignore it completely.
        """
        job_id = self.str_job_id
        data_dir = os.path.join(os.path.expanduser("~"), "data")

        str_inputdir = os.path.join(data_dir, "squashEmptyDir").lstrip("/")
        str_squashFile = os.path.join(str_inputdir, "squashEmptyDir.txt")
        str_squashMsg = "Empty input dir."

        try:
            if not self.storage_manager.obj_exists(str_squashFile):
                with io.StringIO(str_squashMsg) as f:
                    self.storage_manager.upload_obj(
                        str_squashFile, f.read(), content_type="text/plain"
                    )
        except Exception as e:
            logger.error(
                f"[CODE07,{job_id}]: Error while uploading file "
                f"{str_squashFile} to storage, detail: {str(e)}"
            )
            self.c_plugin_inst.error_code = "CODE07"
            raise
        return str_inputdir

    def create_zip_file(self, storage_paths):
        """Create the job zip file for the remote from a list of storage paths.

        The zip holds the objects of each path and of the paths its link files lead to
        (``InputWalker``), each once. An object under the path is at its path relative
        to it. The object the path names is at its name. An in-network pfcon on fslink
        storage puts them at the same places. One reached through a link file is at its
        whole path. Two objects at one name are both written. Extraction keeps the last
        one, as that pfcon's copies do.
        """
        memory_zip_file = io.BytesIO()
        walker = InputWalker(self.storage_manager, self._link_targets(), self.fail)
        zipped = set()

        with zipfile.ZipFile(
            memory_zip_file, "w", zipfile.ZIP_DEFLATED
        ) as job_data_zip:
            for storage_path in storage_paths:
                # as validate_paths stores it: white space and slashes stripped
                top = storage_path.strip().strip("/")

                for obj in walker.objects(top):
                    if obj.path in zipped:  # add a file to the zip only once
                        continue
                    relative = tree_relative(obj.path, top)

                    if relative is not None:
                        zip_path = relative
                    elif obj.path == top:
                        zip_path = os.path.basename(obj.path)
                    else:
                        zip_path = obj.path.lstrip("/")

                    job_data_zip.writestr(zip_path, walker.read(obj.path))
                    zipped.add(obj.path)

        memory_zip_file.seek(0)
        return memory_zip_file

    def unpack_zip_file(self, zip_file_content):
        """Unpack job zip file from the remote into storage."""
        job_id = self.str_job_id
        try:
            memory_zip_file = io.BytesIO(zip_file_content)
            with zipfile.ZipFile(memory_zip_file, "r", zipfile.ZIP_DEFLATED) as job_zip:
                filenames = job_zip.namelist()
                logger.info(f"{len(filenames)} files to decompress for job {job_id}")
                output_path = self.c_plugin_inst.get_output_path() + "/"

                for fname in filenames:
                    content = job_zip.read(fname)
                    storage_fname = output_path + fname.lstrip("/")
                    try:
                        self.storage_manager.upload_obj(storage_fname, content)
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception as e:
                        logger.error(
                            f"[CODE07,{job_id}]: Error while uploading file "
                            f"{storage_fname} to storage, detail: {str(e)}"
                        )
                        self.c_plugin_inst.error_code = "CODE07"
                        raise ValueError(str(e))
                    self._expect(fname.lstrip("/"))
        except (ValueError, SoftTimeLimitExceeded):
            raise
        except Exception as e:
            logger.error(
                f"[CODE04,{job_id}]: Received bad zip file from remote, "
                f"detail: {str(e)}"
            )
            self.c_plugin_inst.error_code = "CODE04"
            raise

    def expect_json_files(self, json_file_content):
        """Have the registration register the files the remote's job JSON file lists.

        The files are in the output folder, where the registration finds them in
        storage. The JSON must first be about this instance's output folder (CODE16).
        """
        job_id = self.str_job_id
        plg_inst_output_path = self.c_plugin_inst.get_output_path()
        job_output_path = json_file_content["job_output_path"]

        if job_output_path != plg_inst_output_path:
            err_msg = (
                f"Received {job_output_path} != {plg_inst_output_path} output path"
            )
            logger.error(
                f"[CODE16,{job_id}]: Inconsistency between received "
                f"JSON file and storage, detail: {err_msg}"
            )
            self.c_plugin_inst.error_code = "CODE16"
            raise ValueError(err_msg)

        for path in json_file_content["rel_file_paths"]:
            self._expect(path)

    def _expect(self, path):
        """Have the registration register a file of the output folder."""
        # under the path sanitize_obj_names gives it, unless the file gets no row
        path = registered_path(path)
        if path:
            self._expected.add(path)

    def _link_targets(self):
        """Return the ``LinkTargets`` of this job.

        They check the paths its link files lead to and the paths it copies. The checks
        are against its owner's access, the instance's output folder and the outputs of
        plugin instances whose job may still be running. A refusal at the submission
        (``create_zip_file``) logs CODE17. But ``run`` then cancels the instance with
        CODE01, as for any failure of the zip.
        """
        return LinkTargets(
            self.storage_manager,
            self.c_plugin_inst.get_output_path(),
            self.c_plugin_inst.owner,
            self.fail,
        )

    def fail(self, code, message):
        """Log an error of this job under its code, and set the code on the instance."""
        logger.error(f"[{code},{self.str_job_id}]: {message}")
        # the instance ends with it unless a later step sets another
        self.c_plugin_inst.error_code = code

    @override
    def handle_finished_successfully_status(self):
        """Handle the 'finishedSuccessfully' status returned by the remote compute."""
        self._job_ended()

    @override
    def handle_finished_with_error_status(self):
        """Handle the 'finishedWithError' status returned by the remote compute."""
        self._job_ended()

    def _job_ended(self):
        """Move the instance on from 'started' once the remote job has ended.

        The job may have ended either way. The task whose transition wins has the output
        uploaded or registered. An upload job goes on the queue of submissions. The
        registration asks the remote how the job ended.
        """
        now = timezone.now()

        if self.pfcon_client.requires_upload_job:
            # the upload job fetches the files into CUBE storage. Its status check then
            # has them registered (enqueue_registration).
            if self.c_plugin_inst.transition("uploading", "started", end_date=now):
                self.enqueue_run("PluginInstanceUploadJob", moved_to="uploading")
            return

        # the task that moves it on has a task of its own register the files, on the
        # queue of registrations
        if self.c_plugin_inst.transition("registeringFiles", "started", end_date=now):
            self.enqueue_registration()

    #: how many times the registration asks the remote how the job ended, a few seconds
    #: apart, before it gives up
    REMOTE_STATUS_TRIES = 3

    def copies_unextpath_objects(self):
        """Tell whether the output gets copies of the 'unextpath' objects, not links."""
        # copies of every object under the paths: an in-network remote with 'filesystem'
        # storage; otherwise a link file per path
        return self.pfcon_client.pfcon_innetwork and self.storage_env == "filesystem"

    def registers_at_most(self, max_files):
        """Tell whether registering the output registers ``max_files`` files at most.

        It answers from what storage shows before the registration fetches anything. It
        counts the files the plugin wrote: an in-network remote's are in storage
        already. It adds those the registration adds to them (see ``_assemble``):

        - for each path of the 'unextpath' parameters, a copy of every object under it
          or one link file (``copies_unextpath_objects``);
        - for a 'ts' plugin, a copy of every object of its input instances' outputs (its
          filters can only leave some out).

        It counts objects, not bytes. Each listing asks for one object more than the
        count has room for, so the answer costs a few requests whatever the output's
        size. It is False when the remote sends the output as a zip, not in storage yet.
        It is also False when a 'ts' input holds a link file, whose target the
        registration copies too.
        """
        if not self.pfcon_client.pfcon_innetwork:
            return False

        unextpaths = self._unextpaths()
        plg_inst_ids, _, _ = self.get_ts_plugin_instance_parameters()
        inputs = PluginInstance.objects.filter(
            pk__in=[int(inst_id) for inst_id in plg_inst_ids]
        ).select_related("output_folder")

        count = 0
        # an output is a folder: its path with a slash names nothing else
        prefixes = [(self.c_plugin_inst.get_output_path() + "/", False)]
        if self.copies_unextpath_objects():
            prefixes += [(path, False) for path in unextpaths]
        else:
            count += len(unextpaths)
        prefixes += [(inst.get_output_path() + "/", True) for inst in inputs]

        for prefix, is_input in prefixes:
            if count > max_files:
                break
            objs = self.storage_manager.ls(prefix, limit=max_files - count + 1)
            if is_input and any(obj.endswith(".chrislink") for obj in objs):
                return False
            count += len(objs)
        return count <= max_files

    def register_output(self):
        """Register the output files of the plugin instance, and end it.

        The instance is in 'registeringFiles': a status check moved it there when its
        remote job ended. It ends 'finishedSuccessfully' or 'finishedWithError' as the
        remote says the job ended. A job that ended with an error ends the instance
        'finishedWithError', however far registering its files got. It ends 'cancelled'
        when the registration of a successful job fails, or when the remote does not say
        how the job ended. It ends only while still registering files: a cancel
        meanwhile wins. The end arms its remote cleanup.

        It may run more than once. Runs follow one another when a task is redelivered
        after its worker died, or for the next attempt after a soft time limit. They
        overlap when a task is redelivered while it still runs. Each run claims the
        registration with a token of its own, and the newest wins. Only the run that
        owns it writes the final status. An older run stops before its next batch of
        files. Several runs leave the same rows as one: a run that follows another
        resumes it, inserting only the files without a row. Link files are written
        again.
        """
        token = self._registration_token = self._claim_registration()
        started = time.monotonic()
        # the total of what this run registers: a run again counts every file again
        self.c_plugin_inst.size = 0
        self._expected = set()
        self._files_registered = self._links_registered = 0
        remote_status = self._remote_job_status()

        if self.registration_overtaken():
            # no fetch either (on fslink the remote's listing removes the link files of
            # the output folder, which the other run writes)
            final = "cancelled"
        elif remote_status == "finishedSuccessfully":
            final = self.register_output_files_on_success()
        elif remote_status == "finishedWithError":
            final = self.register_output_files_on_error()
        else:
            if remote_status is not None:
                logger.error(
                    f"[CODE10,{self.str_job_id}]: Got {remote_status} status "
                    f"from remote while registering files"
                )
                self.c_plugin_inst.error_code = "CODE10"
            final = "cancelled"

        ended = self._end_registration(final, token)

        if ended is None:
            outcome = "a newer run owns it"
        else:
            outcome = (
                f"it ends {final}"
                if ended
                else f"it is {ended.status} already, which stays"
            )
        logger.info(
            "Registered %d output files and %d link files (%d bytes) of job %s in "
            "%.1f s: %s",
            self._files_registered,
            self._links_registered,
            self.c_plugin_inst.size,
            self.str_job_id,
            time.monotonic() - started,
            outcome,
        )

    def give_up_registration(self, error_code):
        """Cancel the instance, still registering files, with ``error_code``.

        Its registration cannot finish. A run that a newer one has taken over leaves the
        instance to that one. Returns the ``StatusWrite``, or None when it left it.
        """
        token = self._registration_token
        if (
            token is not None
            and not PluginInstanceLock.objects.filter(
                plugin_inst_id=self.c_plugin_inst.pk, owner_token=token
            ).exists()
        ):
            logger.info(
                f"A newer run of the registration of job {self.str_job_id} owns "
                f"it: this one cancels nothing"
            )
            return None
        return self.cancel_exec(error_code, "registeringFiles")

    def _claim_registration(self):
        """Make this run the owner of the instance's registration, and return its token.

        The registration's record keeps when the first run started. A record there
        already says that an earlier run started it, which this one resumes
        (``_resume``).
        """
        token = secrets.token_hex(16)
        (_, created) = PluginInstanceLock.objects.update_or_create(
            plugin_inst_id=self.c_plugin_inst.pk, defaults={"owner_token": token}
        )
        self._resume = not created
        return token

    def _remote_job_status(self):
        """Return how the remote says the plugin job ended.

        Return None, with CODE02, when the remote does not answer after
        REMOTE_STATUS_TRIES tries.
        """
        job_id = self.str_job_id

        for attempt in range(self.REMOTE_STATUS_TRIES):
            try:
                return self._get_status(JobType.PLUGIN, job_id)["compute"]["status"]
            except PfconRequestException as e:
                logger.error(
                    f"[CODE02,{job_id}]: Error getting plugin job status at "
                    f"pfcon url -->{self.pfcon_client.url}<-- while registering "
                    f"files (try {attempt + 1}), detail: {str(e)}"
                )
                if attempt + 1 < self.REMOTE_STATUS_TRIES:
                    time.sleep(5)

        self.c_plugin_inst.error_code = "CODE02"
        return None

    def registration_overtaken(self):
        """Tell whether a newer run or a cancel took over this run's registration.

        It looks at what happened since the run's claim, and logs a true answer. An
        overtaken run then writes nothing more: no files, folders, links or copies. It
        makes no attempt of its own again either. The answer is always false for a
        registration that claimed nothing (not through register_output).
        """
        if (
            self._registration_token is None
            or PluginInstance.objects.filter(
                pk=self.c_plugin_inst.pk,
                status="registeringFiles",
                lock__owner_token=self._registration_token,
            ).exists()
        ):
            return False

        logger.info(
            f"The registration of job {self.str_job_id} was cancelled or taken "
            f"over: this run writes nothing more"
        )
        return True

    def _end_registration(self, final, token):
        """End the instance with ``final``, if this run still owns the registration.

        It does so only while the instance is still registering files. The end writes
        its size and error code and arms its remote cleanup. The final status is then
        logged and the remote cleanup's first job goes out. When a cancel won, its
        cleanup is armed again: it may have deleted the output folder before this run
        inserted its files. Returns the ``StatusWrite``, or None when a newer run owns
        the registration.
        """
        fields = {"size": self.c_plugin_inst.size, **ARM_REMOTE_CLEANUP}
        if self.c_plugin_inst.error_code:
            fields["error_code"] = self.c_plugin_inst.error_code

        # the claim of a newer run waits for this lock, and this for its claim
        with transaction.atomic():
            owner = (
                PluginInstanceLock.objects.select_for_update()
                .filter(plugin_inst_id=self.c_plugin_inst.pk, owner_token=token)
                .first()
            )
            ended = (
                self.c_plugin_inst.transition(final, "registeringFiles", **fields)
                if owner
                else None
            )

        if owner is None:
            logger.info(
                f"A newer run of the registration of job {self.str_job_id} owns "
                f"it: this one writes nothing"
            )
        elif ended:
            self.log_final_status()
            self._submit_remote_cleanup()
        elif ended is not None and ended.status == "cancelled":
            self.schedule_remote_cleanup(rearm=True)
        return ended

    def register_output_files_on_success(self):
        """Fetch the output data from pfcon and register all output files in the DB.

        It fetches the data or metadata, verifies or unpacks the files in storage and
        handles the special path parameters. Returns the instance's final status.
        """
        pfcon_url = self.pfcon_client.url
        job_id = self.str_job_id
        logger.info(
            f"Sending job data file request to pfcon url -->{pfcon_url}<-- "
            f"for job {job_id}"
        )
        try:
            if self.pfcon_client.pfcon_innetwork:
                job_output_path = self.c_plugin_inst.get_output_path()
                job_file_content = self._get_job_json_data(job_id, job_output_path)
            else:
                job_file_content = self._get_job_zip_data(job_id)
        except PfconRequestException as e:
            logger.error(
                f"[CODE03,{job_id}]: Error fetching data file from pfcon "
                f"url -->{pfcon_url}<--, detail: {str(e)}"
            )
            self.c_plugin_inst.error_code = "CODE03"
            return "cancelled"  # giving up

        try:
            self._receive_output(job_file_content)
            job_file_content = None  # what it lists is expected: not held twice

            if self.registration_overtaken():
                return "cancelled"  # what follows writes links and copies

            # register output files in the DB, with what the parameters add to them
            self._register_output_files(self._assemble if self._assembles() else None)
        except Stopped:
            return "cancelled"  # overtaken: the final status is another's to write
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            self._log_unreported_failure()
            return "cancelled"  # giving up
        return "finishedSuccessfully"

    def _receive_output(self, job_file_content):
        """Record that the output data came back, and take what the remote sent.

        An in-network remote sends the job JSON file, which lists the files it wrote in
        storage. Another remote sends a zip file, whose files are uploaded to storage.
        Either way the registration expects those files.
        """
        self._data_fetched()

        if self.pfcon_client.pfcon_innetwork:
            self.expect_json_files(job_file_content)
        else:
            logger.info(
                "Uploading remote output files for job %s to file storage",
                self.str_job_id,
            )
            self.unpack_zip_file(job_file_content)

    def _log_unreported_failure(self):
        """Log the exception that stopped the registration, with its traceback."""
        # unless the step that failed logged it with an error code of its own
        if not self.c_plugin_inst.error_code:
            logger.exception(
                f"Error while registering the output files of job {self.str_job_id}"
            )

    def _data_fetched(self):
        """Record in the instance's summary that its output data came back."""
        summary = self.c_plugin_inst.summary
        summary["pullPath"]["status"] = True
        # as long as it is still registering files
        self.c_plugin_inst.update_if_status("registeringFiles", summary=summary)

    def _get_job_json_data(self, job_id, job_output_path, timeout=500):
        """Get job json data from a remote in-network pfcon service."""
        try:
            json_content = self.pfcon_client.get_plugin_job_json_data(
                job_id, job_output_path, timeout
            )
        except PfconRequestInvalidTokenException:
            logger.info(
                f"Auth token has expired while getting json data for plugin job"
                f" {job_id} from pfcon url -->{self.pfcon_client.url}<--"
            )
            self._refresh_compute_resource_auth_token()
            json_content = self.pfcon_client.get_plugin_job_json_data(
                job_id, job_output_path, timeout
            )
        return json_content

    def _get_job_zip_data(self, job_id, timeout=9000):
        """Get job zip data from a remote pfcon service."""
        try:
            zip_content = self.pfcon_client.get_plugin_job_zip_data(job_id, timeout)
        except PfconRequestInvalidTokenException:
            logger.info(
                f"Auth token has expired while getting zip data for plugin job "
                f"{job_id} from pfcon url -->{self.pfcon_client.url}<--"
            )
            self._refresh_compute_resource_auth_token()
            zip_content = self.pfcon_client.get_plugin_job_zip_data(job_id, timeout)
        return zip_content

    def register_output_files_on_error(self):
        """Fetch the output data from pfcon and register the output files in the DB.

        It fetches the data or metadata and verifies or unpacks the files in storage. It
        registers all output files, as far as it goes. Returns the instance's final
        status, 'finishedWithError'.
        """
        pfcon_url = self.pfcon_client.url
        job_id = self.str_job_id
        logger.info(
            f"Sending job data file request to pfcon url -->{pfcon_url}<-- "
            f"for job {job_id}"
        )
        try:
            if self.pfcon_client.pfcon_innetwork:
                job_output_path = self.c_plugin_inst.get_output_path()
                job_file_content = self._get_job_json_data(job_id, job_output_path)
            else:
                job_file_content = self._get_job_zip_data(job_id)
        except PfconRequestException as e:
            logger.error(
                f"[CODE03,{job_id}]: Error fetching data file from pfcon "
                f"url -->{pfcon_url}<--, detail: {str(e)}"
            )
            self.c_plugin_inst.error_code = "CODE03"
        else:
            try:
                self._receive_output(job_file_content)
                job_file_content = None  # what it lists is expected: not held twice
                self._register_output_files()  # register output files in the DB
            except Stopped:
                pass  # overtaken: the final status is another's to write
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                self._log_unreported_failure()  # giving up
        return "finishedWithError"

    @override
    def handle_undefined_status(self):
        """Handle the 'undefined' status returned by the remote compute."""
        job_id = self.str_job_id
        logger.error(f"[CODE10,{job_id}]: Got undefined status from remote")
        # from the status the status check checked
        self.cancel_exec("CODE10", self.c_plugin_inst.status)

    def _register_output_files(self, assemble=None):
        """Register the output files the registration expects, with their sizes.

        Those are the files the remote wrote or sent. They go in batches of rows
        (core.registration), as one walk of the output folder in storage finds them:

        - CUBE's own link files, which have rows already, are left as they are.
        - Any other link file is refused and deleted (CODE07 when that fails). A plugin
          may not write one, which a later job would follow. A link file that an earlier
          run wrote without inserting its row is refused too. This run writes it again.
          A run that has lost the registration to a newer run stops instead: the link
          file may be the newer run's.
        - On filesystem storage, anything that is neither a regular file nor a folder is
          refused and deleted the same way: a symbolic link, a FIFO... A link can point
          anywhere, another user's files included. A file expected at its path, or under
          it, is skipped: it is not missing.
        - Objects the registration does not expect are not registered.

        When files are missing and the walk met names with commas, the objects are
        renamed (sanitize_obj_names). They are walked again at once, which finds them
        under their new names. Files still missing are looked for again by walks a few
        seconds apart (listing_tries). A listing of object storage, or of a network
        filesystem, may lag the writes. The walks go on for a minute after the first.
        Files missing after the last walk fail the registration, with CODE14. A listing
        that fails ends it with CODE15.

        Only once every file expected is found does ``assemble``, when given, add what
        it takes from elsewhere in storage (``_assemble_output``). Its copies are
        registered in the same batches as the plugin's files. Its link files go in
        batches of their own. A run that resumes an earlier one inserts only the files
        without a row. The size of the files registered is added to the instance's.
        """
        job_id = self.str_job_id
        logger.info("Registering output files with job %s", job_id)

        if self.registration_overtaken():  # no renames, folders or rows of its own
            return

        output = self.c_plugin_inst.get_output_path()
        owner = self.c_plugin_inst.owner
        registrar = FileRegistrar(
            UserFile,
            owner,
            FolderIndex(output, owner),
            resume=self._resume,
            should_stop=self.registration_overtaken,
        )
        # where the plugin wrote files, which no copy replaces
        plugin_files = (
            frozenset(self._expected) if assemble is not None else frozenset()
        )
        try:
            self._find_expected_files(output, registrar)
            if assemble is not None and not self._expected:
                self._assemble_output(assemble, registrar, plugin_files)
            registrar.close()
        finally:
            self._files_registered = registrar.files
            self.c_plugin_inst.size += registrar.bytes

        if self._expected:
            err_msg = f"Missing {len(self._expected)} files in storage"
            logger.error(
                f"[CODE14,{job_id}]: Inconsistency between received "
                f"output and storage, detail: {err_msg}"
            )
            self.c_plugin_inst.error_code = "CODE14"
            raise ValueError(err_msg)

    def _assemble_output(self, assemble, registrar, plugin_files):
        """Run ``assemble`` with an ``OutputAssembly`` that adds to the output.

        What it adds comes from elsewhere in storage, never in place of a file the
        plugin wrote (``plugin_files``). ``registrar`` registers its copies. A
        ``LinkFileRegistrar`` on the registrar's folders registers its link files. Their
        bytes are added to the instance's size.
        """
        output = self.c_plugin_inst.get_output_path()
        owner = self.c_plugin_inst.owner
        links = LinkFileRegistrar(
            owner,
            registrar.folders,
            self.storage_manager,
            should_stop=self.registration_overtaken,
        )
        assembly = OutputAssembly(
            self.storage_manager,
            output,
            registrar,
            links,
            self._link_targets(),
            plugin_files,
            self.registration_overtaken,
            self.fail,
        )
        started = time.monotonic()
        try:
            assemble(assembly)
            assembly.close()
        finally:
            self._links_registered = links.files
            self.c_plugin_inst.size += links.bytes

        logger.info(
            "Assembled the output of job %s from %d copies and %d link files in %.1f s",
            self.str_job_id,
            assembly.copies,
            links.files,
            time.monotonic() - started,
        )

    def _assembles(self):
        """Tell whether the output gets what is elsewhere in storage too."""
        # what _assemble adds: for 'unextpath' parameters or for a 'ts' plugin
        return bool(self._unextpaths()) or self.c_plugin_inst.plugin.meta.type == "ts"

    def _assemble(self, assembly):
        """Add to the output what is elsewhere in storage.

        Each path of the 'unextpath' parameters gets a link file in the output folder,
        or a copy of each of its objects (``copies_unextpath_objects``,
        ``OutputAssembly.copy_tree``). A 'ts' plugin gets the objects of its input
        instances' outputs (``TopologicalMerge``).
        """
        unextpaths = self._unextpaths()

        if unextpaths:
            logger.info(
                "Copying local output files for job %s in file storage", self.str_job_id
            )
        for path in unextpaths:
            if self.copies_unextpath_objects():
                assembly.copy_tree(path)
            else:
                assembly.link(path, assembly.output)

        if self.c_plugin_inst.plugin.meta.type == "ts":
            ids, regexes, group_by_instance = self.get_ts_plugin_instance_parameters()
            TopologicalMerge.of(
                ids, regexes, group_by_instance, assembly, self.fail
            ).run()

    def _unextpaths(self):
        """Return the paths of the plugin's 'unextpath' parameters."""
        unextpath_parameters_dict, _ = self.get_plugin_instance_path_parameters()
        return [
            path
            for value in unextpath_parameters_dict.values()
            for path in value.split(",")
        ]

    def _find_expected_files(self, output, registrar):
        """Walk the output folder until it has found every file expected.

        It also stops when listing_tries has no try left, or when another run has taken
        the registration over. ``_register_output_files`` says what a walk does, and
        when the objects are renamed and walked again. That happens on each try that met
        names to rename, since a later listing may show more of them.
        """
        links = set(
            ChrisLinkFile.objects.filter(fname__startswith=output + "/")
            .order_by()
            .values_list("fname", flat=True)
        )

        for attempt, _ in enumerate(self.listing_tries()):
            if attempt and self.registration_overtaken():
                raise Stopped()  # no more walks of an output another run registers
            unsanitized = self._walk_output(output, registrar, links)

            if unsanitized and self._expected:
                if self.registration_overtaken():
                    raise Stopped()
                self.storage_manager.sanitize_obj_names(output)
                self._walk_output(output, registrar, links)
            if not self._expected:
                return

    def _walk_output(self, output, registrar, links):
        """Walk the output folder once, and tell whether it met names to rename.

        Each expected file it finds goes to ``registrar`` and out of the files expected.
        A link file that is not CUBE's (``links``) is refused, and so is what is neither
        a regular file nor a folder. The files expected at or under such a path are no
        longer expected (``_skip_refused``). The exception is a name that renaming gives
        a file the walk met. A run that a newer run or a cancel took over refuses no
        link file. It stops instead (``Stopped``), as the link file may be the newer
        run's.
        """
        start, refused, renamed = len(output) + 1, set(), set()

        for obj in self._listed(output):
            path = obj.path[start:]

            if isinstance(obj, IrregularFile):
                self._refuse(obj.path, "symbolic link or special file")
                refused.add(sanitized_path(path))
            elif obj.path in links:
                continue
            elif path.endswith(".chrislink"):
                if self.registration_overtaken():  # it may be a newer run's
                    raise Stopped()
                self._refuse(obj.path, "link file")
            elif sanitized_path(path) != path:
                renamed.add(sanitized_path(path))
            elif path in self._expected:
                self._expected.remove(path)
                registrar.add(obj.path, obj.size)

        if refused - renamed:
            self._skip_refused(refused - renamed)
        return bool(renamed)

    def _skip_refused(self, refused):
        """Take out of the files expected those at a path in ``refused`` or under it.

        A symbolic link to a folder hides what a file list names under it. It costs one
        set lookup per expected file and per folder above it.
        """

        def under(path):
            while path:
                if path in refused:
                    return True
                path = parent_path(path)
            return False

        self._expected = {path for path in self._expected if not under(path)}

    def _listed(self, folder):
        """Yield the objects a walk of ``folder`` lists.

        It also yields what it meets that is neither a regular file nor a folder
        (``IrregularFile``, on filesystem storage only). A listing that fails is logged
        and raised, with CODE15. An error in the caller's handling of an object is the
        caller's: it never reaches this generator.
        """
        try:
            yield from self.storage_manager.walk(folder, irregular=True)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            logger.error(
                f"[CODE15,{self.str_job_id}]: Error while listing storage "
                f"files in {folder}, detail: {str(e)}"
            )
            self.c_plugin_inst.error_code = "CODE15"
            raise

    def _refuse(self, path, what):
        """Delete what the plugin wrote at ``path`` but may not write.

        The path is in the output folder, and a later job would read or follow what is
        there. ``what`` names it in the logs: a link file, a symbolic link... Deleting a
        symbolic link deletes the link, never what it points to. One that cannot be
        deleted is a security relevant state: the registration fails, with CODE07. One
        that another run of the registration deleted is no failure (``delete_obj``).
        """
        job_id = self.str_job_id
        logger.warning(
            f"Refusing to register {what} -->{path}<-- produced by job "
            f"{job_id}; deleting it from storage"
        )
        try:
            self.storage_manager.delete_obj(path)
        except SoftTimeLimitExceeded:
            raise
        except Exception as e:
            logger.error(
                f"[CODE07,{job_id}]: Error while deleting unauthorized {what} "
                f"{path} from storage, detail: {str(e)}"
            )
            self.c_plugin_inst.error_code = "CODE07"
            raise
